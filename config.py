"""Конфигурация бота: загрузка .env и константы."""

import os
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN: str = os.getenv("BOT_TOKEN", "").strip()

ADMIN_IDS: frozenset[int] = frozenset(
    int(part)
    for part in os.getenv("ADMIN_IDS", "").replace(";", ",").split(",")
    if part.strip()
)

DEFAULT_TZ = ZoneInfo(os.getenv("DEFAULT_TZ", "Europe/Moscow").strip() or "Europe/Moscow")

DB_PATH: Path = Path(os.getenv("DB_PATH", "data/events.db"))

# За сколько минут до начала события слать напоминания.
REMINDER_OFFSETS_MIN: tuple[int, ...] = (60, 15)