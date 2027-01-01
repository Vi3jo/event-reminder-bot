"""Мастер создания события: вопросы по одному, валидация, отмена, таймзона."""

import pytest

import bot
import db


class _FakeUser:
    id = 111222333


class _FakeMessage:
    """Замена Message: ловит вызовы answer() без настоящего aiogram-контекста."""

    from_user = _FakeUser()

    def __init__(self, text: str = "") -> None:
        self.text = text
        self.calls: list[dict] = []

    async def answer(self, text, **kwargs) -> None:
        self.calls.append({"text": text, **kwargs})


@pytest.fixture(autouse=True)
def clean_wizard_state():
    bot._WIZARD_STATE.clear()
    yield
    bot._WIZARD_STATE.clear()


async def _init_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "events.db")
    await db.init_db()


async def _start_wizard() -> _FakeMessage:
    message = _FakeMessage(bot.WIZARD_MENU_TEXT)
    await bot.on_wizard_button(message)
    return message


async def test_wizard_button_opens_first_question(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)

    message = await _start_wizard()

    assert "шаг 1/6" in message.calls[-1]["text"]
    assert _FakeUser.id in bot._WIZARD_STATE


async def test_wizard_full_flow_with_defaults(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    await _start_wizard()

    message = _FakeMessage()
    for answer in ["2099-01-15 19:00", "-", "Тест", "-", "-", "-"]:
        message = _FakeMessage(answer)
        await bot.handle_admin_text(message)

    assert _FakeUser.id not in bot._WIZARD_STATE, "после создания мастер должен завершиться"
    assert "Событие создано" in message.calls[-1]["text"]
    events = await db.list_upcoming_events_with_counts(db.utcnow_str())
    assert len(events) == 1
    assert events[0]["title"] == "Тест"
    assert events[0]["tz"] == ""


async def test_wizard_full_flow_with_values_and_tz(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    await _start_wizard()

    for answer in ["2099-01-15 19:00", "90", "Разбор", "Архитектура", "Онлайн", "Europe/Berlin"]:
        await bot.handle_admin_text(_FakeMessage(answer))

    events = await db.list_upcoming_events_with_counts(db.utcnow_str())
    assert len(events) == 1
    event = events[0]
    assert event["tz"] == "Europe/Berlin"
    assert event["description"] == "Архитектура"
    assert event["location"] == "Онлайн"
    # 19:00 в Berlin в январе — это 18:00 UTC.
    assert event["starts_at_utc"].startswith("2099-01-15 18:00")


async def test_wizard_bad_date_repeats_question(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    await _start_wizard()

    message = _FakeMessage("завтра в пять")
    await bot.handle_admin_text(message)

    assert "Не смог распознать" in message.calls[-1]["text"]
    assert bot._WIZARD_STATE[_FakeUser.id]["step"] == 0, "шаг не должен сдвинуться"


async def test_wizard_bad_duration_repeats_question(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    await _start_wizard()

    await bot.handle_admin_text(_FakeMessage("2099-01-15 19:00"))
    message = _FakeMessage("полтора часа")
    await bot.handle_admin_text(message)

    assert "целое число минут" in message.calls[-1]["text"]
    assert bot._WIZARD_STATE[_FakeUser.id]["step"] == 1


async def test_wizard_requires_title(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    await _start_wizard()

    await bot.handle_admin_text(_FakeMessage("2099-01-15 19:00"))
    await bot.handle_admin_text(_FakeMessage("60"))
    message = _FakeMessage("-")
    await bot.handle_admin_text(message)

    assert "Название обязательно" in message.calls[-1]["text"]
    assert bot._WIZARD_STATE[_FakeUser.id]["step"] == 2


async def test_wizard_bad_tz_repeats_question(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    await _start_wizard()

    for answer in ["2099-01-15 19:00", "60", "Тест", "-", "-", "Mars/Olympus"]:
        message = _FakeMessage(answer)
        await bot.handle_admin_text(message)

    assert "Неизвестный часовой пояс" in message.calls[-1]["text"]
    assert bot._WIZARD_STATE[_FakeUser.id]["step"] == 5


async def test_wizard_cancel_by_word(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    await _start_wizard()

    message = _FakeMessage("отмена")
    await bot.handle_admin_text(message)

    assert _FakeUser.id not in bot._WIZARD_STATE
    assert "отменён" in message.calls[-1]["text"]
    events = await db.list_upcoming_events_with_counts(db.utcnow_str())
    assert events == []


async def test_wizard_cancel_by_command(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    await _start_wizard()

    message = _FakeMessage()
    await bot.cmd_cancel_wizard(message)

    assert _FakeUser.id not in bot._WIZARD_STATE
    assert "отменён" in message.calls[-1]["text"]