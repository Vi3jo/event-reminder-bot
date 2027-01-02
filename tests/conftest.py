"""Общие настройки тестов.

ВАЖНО: DB_PATH и прочие переменные выставляются ДО импорта config/db —
config читает окружение при импорте модуля.
"""

import os
import tempfile
from pathlib import Path

_TMP_DIR = Path(tempfile.mkdtemp(prefix="tgr_test_"))
os.environ["DB_PATH"] = str(_TMP_DIR / "events.db")
os.environ["ORGANIZER_CODE"] = "test-organizer-code"
os.environ["DEFAULT_TZ"] = "Europe/Moscow"

from typing import Any  # noqa: E402

import pytest  # noqa: E402

import bot  # noqa: E402

# Тестовый пользователь, который во всех тестах считается организатором.
ORGANIZER_ID = 111222333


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
        "owner_id": ORGANIZER_ID,
    }
    event.update(overrides)
    return event


@pytest.fixture(autouse=True)
def seeded_organizer():
    """Организатор есть в памяти бота (в БД тесты кладут события сами).

    Заодно чистим состояния диалогов: в памяти бота инстанс один, и «хвосты»
    от предыдущего теста не должны попадать в следующий.
    """
    bot._organizers.clear()
    bot._organizers.add(ORGANIZER_ID)
    bot._EDIT_STATE.clear()
    bot._EDIT_FIELD_STATE.clear()
    bot._WIZARD_STATE.clear()
    yield
    bot._organizers.clear()
    bot._EDIT_STATE.clear()
    bot._EDIT_FIELD_STATE.clear()
    bot._WIZARD_STATE.clear()