"""Конфигурация бота: загрузка .env и константы."""

import os
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN: str = os.getenv("BOT_TOKEN", "").strip()

# Учредительный код регистрации: первый, кто пришлёт /register с этим кодом,
# становится первым организатором. Дальнейших организаторов добавляет уже
# зарегистрированный командой /invite (одноразовые коды-приглашения).
# Пустой код означает «первичная регистрация закрыта» — бот работает только
# на подписку, создавать события нельзя.
ORGANIZER_CODE: str = os.getenv("ORGANIZER_CODE", "").strip()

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

# Прокси для выхода в Telegram API (опционально).
# Формат: схема://[логин:пароль@]хост:порт — например
#   http://127.0.0.1:8080  или  socks5://127.0.0.1:1080
_PROXY_SCHEMES = ("http://", "https://", "socks4://", "socks4a://", "socks5://", "socks5h://")


def normalize_proxy(raw: str) -> str | None:
    """Валидирует URL прокси из .env; пустая строка означает «без прокси»."""
    value = (raw or "").strip()
    if not value:
        return None
    if not value.startswith(_PROXY_SCHEMES):
        raise ValueError(
            f"неподдерживаемая схема прокси: {value!r}. "
            f"Допустимые схемы: {', '.join(s.rstrip(':') for s in _PROXY_SCHEMES)}"
        )
    return value


try:
    TELEGRAM_PROXY: str | None = normalize_proxy(os.getenv("TELEGRAM_PROXY", ""))
except ValueError as exc:
    raise SystemExit(f"TELEGRAM_PROXY некорректен: {exc}")


def parse_bool(raw: str) -> bool:
    """Разбирает логическое значение из .env: пусто/0/false/no/off — выключено."""
    value = (raw or "").strip().lower()
    if value in ("", "0", "false", "no", "off"):
        return False
    if value in ("1", "true", "yes", "on"):
        return True
    raise ValueError(f"не удалось распознать значение: {raw!r}")


# Уведомлять админов о каждой новой подписке (по умолчанию выключено).
try:
    NOTIFY_ADMINS_ON_SUB: bool = parse_bool(os.getenv("NOTIFY_ADMINS_ON_SUB", ""))
except ValueError as exc:
    raise SystemExit(f"NOTIFY_ADMINS_ON_SUB некорректен: {exc}. Используйте true или false.")

DB_PATH: Path = Path(os.getenv("DB_PATH", "data/events.db"))

# За сколько минут до начала события слать напоминания.
REMINDER_OFFSETS_MIN: tuple[int, ...] = (60, 15)