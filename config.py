"""Конфигурация бота: загрузка .env и константы."""

import os
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN: str = os.getenv("BOT_TOKEN", "").strip()

try:
    ADMIN_IDS: frozenset[int] = frozenset(
        int(part)
        for part in os.getenv("ADMIN_IDS", "").replace(";", ",").split(",")
        if part.strip()
    )
except ValueError:
    raise SystemExit(
        "ADMIN_IDS содержит нечисловой ID. Проверьте .env: ID — это числа через запятую."
    )

try:
    DEFAULT_TZ = ZoneInfo(os.getenv("DEFAULT_TZ", "Europe/Moscow").strip() or "Europe/Moscow")
except (KeyError, ValueError):  # ZoneInfoNotFoundError — потомок KeyError
    raise SystemExit(
        "DEFAULT_TZ неизвестен или не установлен в системе. "
        "Укажите, например, Europe/Moscow (пакет tzdata помогает на slim-образах)."
    )

# Ссылка на репозиторий проекта — показывается не-администраторам в боте.
REPO_URL: str = (
    os.getenv("REPO_URL", "").strip()
    or "https://github.com/<username>/event-reminder-bot"
)

DB_PATH: Path = Path(os.getenv("DB_PATH", "data/events.db"))

# За сколько минут до начала события слать напоминания.
REMINDER_OFFSETS_MIN: tuple[int, ...] = (60, 15)