import argparse
import json
import logging
import os
import signal
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import tinytuya

TIMEZONE_NAME = os.getenv("TZ", "Europe/Kyiv")
TZ = ZoneInfo(TIMEZONE_NAME)


class _TZFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        dt = datetime.fromtimestamp(record.created, TZ)
        return dt.strftime(datefmt or "%Y-%m-%d %H:%M:%S")


_handler = logging.StreamHandler(sys.stdout)
_handler.setFormatter(_TZFormatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    handlers=[_handler],
)
log = logging.getLogger("tuya-svitlo")

# Primary source: ZTE real-time power status
ZTE_STATUS_FILE = os.getenv("ZTE_STATUS_FILE", "/svitlo-bot/light-status.json").strip()
ZTE_STATUS_URL = os.getenv("ZTE_STATUS_URL", "").strip()
ZTE_STALE_MINUTES = int(os.getenv("ZTE_STALE_MINUTES", "30"))
ZTE_RECOVERY_CHECK_MINUTES = int(os.getenv("ZTE_RECOVERY_CHECK_MINUTES", "15"))

# Fallback source: 30-min power outage schedule
SCHEDULE_FILE = os.getenv("SCHEDULE_FILE", "/svitlo-bot/khm_3_2.json").strip()
SCHEDULE_URL = os.getenv("SCHEDULE_URL", "").strip()
QUEUE = os.getenv("SVITLO_QUEUE", "3.2")

ACTIVE_START = os.getenv("ACTIVE_START", "12:00")
ACTIVE_END = os.getenv("ACTIVE_END", "21:25")
NIGHT_OFF_TIME = os.getenv("NIGHT_OFF_TIME", "21:30")
CHECK_INTERVAL_MINUTES = int(os.getenv("CHECK_INTERVAL_MINUTES", "5"))
LEAD_MINUTES = int(os.getenv("LEAD_MINUTES", "10"))
RETRY_INTERVAL_SECONDS = int(os.getenv("RETRY_INTERVAL_SECONDS", "20"))

TUYA_REGION = os.getenv("TUYA_REGION", "eu")
TUYA_API_KEY = os.getenv("TUYA_API_KEY", "").strip()
TUYA_API_SECRET = os.getenv("TUYA_API_SECRET", "").strip()
TUYA_DEVICE_ID = os.getenv("TUYA_DEVICE_ID", "").strip()
TUYA_DEVICE_NAME = os.getenv("TUYA_DEVICE_NAME", "Розетка(зал)").strip()
SWITCH_CODE = os.getenv("TUYA_SWITCH_CODE", "switch_1").strip()

_stop_requested = False


@dataclass
class SourceState:
    mode: str = "zte"  # "zte" (primary) or "schedule" (fallback)
    last_zte_probe_mono: float = 0.0


def _handle_signal(signum, _frame):
    global _stop_requested
    log.info("Received signal %s, shutting down gracefully...", signum)
    _stop_requested = True


def parse_hhmm(value: str) -> int:
    h, m = value.split(":")
    return int(h) * 60 + int(m)


ACTIVE_START_MIN = parse_hhmm(ACTIVE_START)
ACTIVE_END_MIN = parse_hhmm(ACTIVE_END)
NIGHT_OFF_MIN = parse_hhmm(NIGHT_OFF_TIME)


def is_in_active_window(now: datetime) -> bool:
    current_min = now.hour * 60 + now.minute
    return ACTIVE_START_MIN <= current_min <= ACTIVE_END_MIN


def is_night_off_period(now: datetime) -> bool:
    current_min = now.hour * 60 + now.minute
    return current_min >= NIGHT_OFF_MIN


def slot_key(dt: datetime) -> tuple[str, str]:
    minute = 0 if dt.minute < 30 else 30
    return dt.strftime("%Y-%m-%d"), f"{dt.hour:02d}:{minute:02d}"


def _load_json(file_path: str, url: str) -> tuple[dict | None, str]:
    if file_path:
        path = Path(file_path)
        if path.is_file():
            try:
                return json.loads(path.read_text(encoding="utf-8")), f"file:{path}"
            except Exception as exc:
                log.warning("Failed to read %s (%s).", path, exc)
    if url:
        try:
            resp = requests.get(url, timeout=15)
            resp.raise_for_status()
            return resp.json(), f"url:{url}"
        except Exception as exc:
            log.warning("Failed to fetch %s (%s).", url, exc)
    return None, "unavailable"


def read_zte_status(now: datetime) -> tuple[bool | None, str]:
    """Read primary ZTE status. Returns (is_on, detail) if fresh (< ZTE_STALE_MINUTES), else (None, reason)."""
    data, source = _load_json(ZTE_STATUS_FILE, ZTE_STATUS_URL)
    if not isinstance(data, dict):
        return None, f"ZTE status not found ({ZTE_STATUS_FILE or ZTE_STATUS_URL})"

    is_on = data.get("is_on")
    if not isinstance(is_on, bool):
        return None, f"ZTE status missing boolean 'is_on' ({source})"

    updated_ts = data.get("updated_ts")
    if isinstance(updated_ts, (int, float)):
        age_sec = max(0.0, now.timestamp() - float(updated_ts))
    else:
        updated_at = data.get("updated_at")
        if not isinstance(updated_at, str):
            return None, f"ZTE status missing updated_ts/updated_at ({source})"
        try:
            dt = datetime.fromisoformat(updated_at)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=TZ)
            age_sec = max(0.0, (now - dt).total_seconds())
        except Exception as exc:
            return None, f"ZTE status invalid updated_at ({exc})"

    age_min = age_sec / 60.0
    if age_sec >= ZTE_STALE_MINUTES * 60:
        return None, f"ZTE stale ({age_min:.1f}m >= {ZTE_STALE_MINUTES}m, {source})"

    battery = data.get("battery_pct")
    bat_str = f", bat={battery}%" if battery is not None else ""
    return is_on, f"source=zte ({source}, is_on={is_on}, age={age_min:.1f}m{bat_str})"


def get_schedule_target_state(now: datetime) -> tuple[bool | None, str]:
    """Fallback: read 30-min outage schedule JSON and compute target state for QUEUE."""
    data, source = _load_json(SCHEDULE_FILE, SCHEDULE_URL)
    if not isinstance(data, dict):
        return None, f"schedule unavailable ({SCHEDULE_FILE or SCHEDULE_URL})"

    regions = data.get("regions") or []
    if not regions:
        return None, f"empty regions ({source})"

    schedule = regions[0].get("schedule", {}).get(QUEUE, {})
    cur_date, cur_slot = slot_key(now)
    next_date, next_slot = slot_key(now + timedelta(minutes=LEAD_MINUTES))

    cur_val = schedule.get(cur_date, {}).get(cur_slot)
    next_val = schedule.get(next_date, {}).get(next_slot)

    reason = f"source=schedule ({source}, slot {cur_slot}={cur_val}, +{LEAD_MINUTES}m ({next_slot})={next_val})"

    if cur_val is None and next_val is None:
        return None, f"no schedule data ({reason})"
    if cur_val == 2 or next_val == 2:
        return False, reason
    if cur_val == 1:
        return True, reason
    return None, f"unhandled value ({reason})"


def resolve_target_state(now: datetime, state: SourceState) -> tuple[bool | None, str]:
    """Use ZTE as primary source; fall back to schedule if ZTE is stale >= 30m, probing ZTE every 15m."""
    mono_now = time.monotonic()

    if state.mode == "zte":
        zte_target, zte_info = read_zte_status(now)
        if zte_target is not None:
            return zte_target, zte_info

        log.warning(
            "Primary ZTE source unavailable (%s). Switching to schedule fallback; will re-check ZTE every %dm.",
            zte_info,
            ZTE_RECOVERY_CHECK_MINUTES,
        )
        state.mode = "schedule"
        state.last_zte_probe_mono = mono_now
        return get_schedule_target_state(now)

    # Fallback mode: check if ZTE recovered every ZTE_RECOVERY_CHECK_MINUTES
    if (mono_now - state.last_zte_probe_mono) >= ZTE_RECOVERY_CHECK_MINUTES * 60:
        state.last_zte_probe_mono = mono_now
        zte_target, zte_info = read_zte_status(now)
        if zte_target is not None:
            log.info("Primary ZTE source recovered (%s). Switching back from schedule fallback.", zte_info)
            state.mode = "zte"
            return zte_target, zte_info
        log.info("ZTE recovery probe: still unavailable (%s). Staying on schedule fallback.", zte_info)

    return get_schedule_target_state(now)


def create_tuya_cloud() -> tinytuya.Cloud:
    if not TUYA_API_KEY or not TUYA_API_SECRET:
        raise RuntimeError("TUYA_API_KEY and TUYA_API_SECRET must be set")
    return tinytuya.Cloud(
        apiRegion=TUYA_REGION,
        apiKey=TUYA_API_KEY,
        apiSecret=TUYA_API_SECRET,
    )


def resolve_device_id(cloud: tinytuya.Cloud) -> str:
    if TUYA_DEVICE_ID:
        return TUYA_DEVICE_ID

    devices = cloud.getdevices()
    if isinstance(devices, list):
        for dev in devices:
            if dev.get("name") == TUYA_DEVICE_NAME:
                dev_id = dev.get("id")
                log.info("Resolved device '%s' -> %s", TUYA_DEVICE_NAME, dev_id)
                return dev_id
    raise RuntimeError(
        f"Device '{TUYA_DEVICE_NAME}' not found in Tuya Cloud. Set TUYA_DEVICE_ID explicitly."
    )


def try_apply_state(cloud: tinytuya.Cloud, device_id: str, target: bool) -> bool:
    """Attempt to ensure socket is in target state. Returns True on confirmed success."""
    try:
        online = cloud.getconnectstatus(device_id)
        if online is False:
            log.warning("Device %s is OFFLINE; will retry.", device_id)
            return False

        status = cloud.getstatus(device_id)
        if not isinstance(status, dict) or not status.get("success"):
            log.warning("Failed to read device status: %s", status)
            return False

        dps = {item["code"]: item["value"] for item in status.get("result", [])}
        current_state = dps.get(SWITCH_CODE)
        if current_state is target:
            log.info("Socket already %s (%s=%s).", "ON" if target else "OFF", SWITCH_CODE, current_state)
            return True

        resp = cloud.sendcommand(
            device_id,
            {"commands": [{"code": SWITCH_CODE, "value": target}]},
        )
        if isinstance(resp, dict) and resp.get("success"):
            log.info("Command succeeded: %s=%s", SWITCH_CODE, target)
            return True

        log.warning("Command failed (device may be unavailable): %s", resp)
        return False
    except Exception as exc:
        log.warning("Tuya API error: %s", exc)
        return False


def seconds_until_next_tick(now: datetime) -> float:
    """Seconds until the next aligned CHECK_INTERVAL_MINUTES boundary."""
    step = CHECK_INTERVAL_MINUTES * 60
    epoch = int(now.timestamp())
    next_epoch = ((epoch // step) + 1) * step
    return max(1.0, next_epoch - now.timestamp())


def sleep_interruptible(seconds: float) -> None:
    end = time.monotonic() + seconds
    while not _stop_requested:
        remaining = end - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(1.0, remaining))


def apply_with_retries(
    cloud: tinytuya.Cloud,
    device_id: str,
    target: bool,
    max_retry_seconds: float,
) -> bool:
    deadline = time.monotonic() + max(0.0, max_retry_seconds)
    while not _stop_requested:
        if try_apply_state(cloud, device_id, target):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            log.warning("Retry window ended before success; will continue on next check.")
            return False
        wait = min(RETRY_INTERVAL_SECONDS, remaining)
        log.info("Retrying in %.0fs...", wait)
        sleep_interruptible(wait)
    return False


def run_cycle(
    cloud: tinytuya.Cloud,
    device_id: str,
    max_retry_seconds: float,
    night_off_done_date: str | None,
    source_state: SourceState,
) -> str | None:
    now = datetime.now(TZ)
    today_str = now.strftime("%Y-%m-%d")

    # 1. Night auto-off at 21:30 (retry until it succeeds once for today)
    if is_night_off_period(now):
        if night_off_done_date == today_str:
            log.debug("Night auto-off already completed for %s.", today_str)
            return night_off_done_date
        log.info("Night auto-off (%s): turning socket OFF.", NIGHT_OFF_TIME)
        if apply_with_retries(cloud, device_id, False, max_retry_seconds):
            log.info("Night auto-off confirmed for %s.", today_str)
            return today_str
        return night_off_done_date

    # 2. Active window 12:00-21:25 (primary: ZTE status; fallback: schedule JSON)
    if not is_in_active_window(now):
        log.debug("Outside active window (%s-%s %s).", ACTIVE_START, ACTIVE_END, TIMEZONE_NAME)
        return night_off_done_date

    try:
        target, reason = resolve_target_state(now, source_state)
    except Exception as exc:
        log.error("Failed to determine target state: %s", exc)
        return night_off_done_date

    if target is None:
        log.warning("Skipping action: %s", reason)
        return night_off_done_date

    log.info("Target=%s (%s)", "ON" if target else "OFF", reason)
    apply_with_retries(cloud, device_id, target, max_retry_seconds)
    return night_off_done_date


def main() -> int:
    parser = argparse.ArgumentParser(description="Tuya Smart Life power schedule controller")
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single check/apply cycle and exit.",
    )
    args = parser.parse_args()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    cloud = create_tuya_cloud()
    device_id = resolve_device_id(cloud)
    source_state = SourceState()
    log.info(
        "Started scheduler: device=%s queue=%s window=%s-%s night_off=%s (%s) "
        "interval=%dm lead=%dm zte_file=%s stale=%dm recovery=%dm schedule_file=%s",
        device_id,
        QUEUE,
        ACTIVE_START,
        ACTIVE_END,
        NIGHT_OFF_TIME,
        TIMEZONE_NAME,
        CHECK_INTERVAL_MINUTES,
        LEAD_MINUTES,
        ZTE_STATUS_FILE or "(none)",
        ZTE_STALE_MINUTES,
        ZTE_RECOVERY_CHECK_MINUTES,
        SCHEDULE_FILE or "(none)",
    )

    night_off_done_date: str | None = None

    if args.once:
        run_cycle(
            cloud,
            device_id,
            max_retry_seconds=max(30, CHECK_INTERVAL_MINUTES * 60 - 20),
            night_off_done_date=night_off_done_date,
            source_state=source_state,
        )
        return 0

    while not _stop_requested:
        now = datetime.now(TZ)
        next_tick_in = seconds_until_next_tick(now)
        night_off_done_date = run_cycle(
            cloud,
            device_id,
            max_retry_seconds=max(0.0, next_tick_in - 15),
            night_off_done_date=night_off_done_date,
            source_state=source_state,
        )
        if _stop_requested:
            break
        sleep_interruptible(seconds_until_next_tick(datetime.now(TZ)))

    log.info("Stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
