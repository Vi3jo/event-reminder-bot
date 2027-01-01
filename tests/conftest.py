"""Общие настройки тестов.

ВАЖНО: DB_PATH и прочие переменные выставляются ДО импорта config/db —
config читает окружение при импорте модуля.
"""

import os
import tempfile
from pathlib import Path

_TMP_DIR = Path(tempfile.mkdtemp(prefix="tgr_test_"))
os.environ["DB_PATH"] = str(_TMP_DIR / "events.db")
os.environ["ADMIN_IDS"] = "111222333"
os.environ["DEFAULT_TZ"] = "Europe/Moscow"

from typing import Any  # noqa: E402


def make_event(**overrides: Any) -> dict[str, Any]:
    """Готовая запись события для тестов (перекрывается аргументами)."""
    event: dict[str, Any] = {
        "id": "TestID_1",
        "title": "Встреча команды",
        "description": "Обсудим планы и риски",
        "location": "Онлайн",
        "starts_at_utc": "2027-01-15 18:00:00",
        "ends_at_utc": "2027-01-15 19:30:00",
        "tz": "",
    }
    event.update(overrides)
    return event