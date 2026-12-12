# Tuya Svitlo Scheduler

Автоматическое управление умной розеткой **Tuya / Smart Life** по графику отключений света из JSON (`https://mriamys.site/svitlo/khm-3.2.json`), упакованное в Docker.

## Что делает

- Работает в окне **12:00–21:25** по часовому поясу **Europe/Kyiv**.
- Каждые **5 минут** читает расписание для очереди **3.2**.
- При значении **2** выключает розетку за **5–10 минут** до начала отключения (`LEAD_MINUTES=10`).
- При значении **1** включает розетку.
- Если розетка недоступна (оффлайн / ошибка сети), повторяет команду каждые **20 секунд** до успешного выполнения.

## Быстрый старт (Docker)

1. Скопируйте `.env.example` в `.env` и заполните ключи Tuya Cloud:
   ```bash
   cp .env.example .env
   ```
2. Запустите контейнер:
   ```bash
   docker compose up -d --build
   ```
3. Посмотрите логи:
   ```bash
   docker compose logs -f
   ```

## Однократный тестовый запуск

```bash
docker compose run --rm tuya-svitlo python app.py --once
```

## Переменные окружения

| Переменная | По умолчанию | Описание |
| --- | --- | --- |
| `TUYA_REGION` | `eu` | Регион Tuya Cloud (`eu`, `us`, `we` и т.д.) |
| `TUYA_API_KEY` | — | Access ID из проекта Tuya IoT |
| `TUYA_API_SECRET` | — | Access Secret из проекта Tuya IoT |
| `TUYA_DEVICE_ID` | — | ID устройства (если не задан — ищется по `TUYA_DEVICE_NAME`) |
| `TUYA_DEVICE_NAME` | `Розетка(зал)` | Имя устройства в Smart Life |
| `TUYA_SWITCH_CODE` | `switch_1` | Код реле устройства |
| `SCHEDULE_URL` | `https://mriamys.site/svitlo/khm-3.2.json` | URL расписания |
| `SVITLO_QUEUE` | `3.2` | Очередь |
| `TZ` | `Europe/Kyiv` | Часовой пояс |
| `ACTIVE_START` | `12:00` | Начало активного окна |
| `ACTIVE_END` | `21:25` | Конец активного окна |
| `CHECK_INTERVAL_MINUTES` | `5` | Интервал проверки (минуты) |
| `LEAD_MINUTES` | `10` | За сколько минут до слота `2` выключать |
| `RETRY_INTERVAL_SECONDS` | `20` | Пауза между повторами при недоступности (сек) |
