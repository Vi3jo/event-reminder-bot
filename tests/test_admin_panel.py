"""Админ-панель: список событий обязан приходить с кнопками управления."""

import bot
import db

from conftest import make_event


class _FakeUser:
    id = 111222333


class _FakeMessage:
    """Замена Message: ловит вызовы answer() без настоящего aiogram-контекста."""

    from_user = _FakeUser()

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def answer(self, text, **kwargs) -> None:
        self.calls.append({"text": text, **kwargs})


async def test_admin_events_message_carries_keyboard(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "events.db")
    await db.init_db()
    await db.create_event(make_event())

    message = _FakeMessage()
    await bot.show_admin_events(message)

    assert len(message.calls) == 1
    markup = message.calls[0]["reply_markup"]
    assert markup is not None, "список событий должен приходить с inline-клавиатурой"
    callbacks = [b.callback_data for row in markup.inline_keyboard for b in row]
    assert callbacks == ["edit:TestID_1", "cancel:TestID_1"]


async def test_admin_events_empty_list_has_no_keyboard(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "events.db")
    await db.init_db()

    message = _FakeMessage()
    await bot.show_admin_events(message)

    assert "Будущих событий нет" in message.calls[0]["text"]
    assert message.calls[0]["reply_markup"] is None