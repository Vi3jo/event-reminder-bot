"""Админ-панель: список событий обязан приходить с кнопками управления."""

import bot
import db

from conftest import make_event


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


async def test_admin_sending_code_subscribes_instead_of_event_parse(tmp_path, monkeypatch):
    """Код или ev_-ссылка от админа — подписка, а не «не смог распознать формат»."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "events.db")
    await db.init_db()
    subscribed: list[str] = []

    async def fake_ev_start(message, code):
        subscribed.append(code)

    monkeypatch.setattr(bot, "handle_ev_start", fake_ev_start)

    cases = [
        ("AbCd1234_-", "AbCd1234_-"),
        ("ev_Xy9Z-1", "Xy9Z-1"),
        ("https://t.me/event_bot?start=ev_Qq2_w8", "Qq2_w8"),
    ]
    for text, expected in cases:
        message = _FakeMessage(text)
        await bot.handle_admin_text(message)
        assert subscribed[-1] == expected
        assert message.calls == [], "админ не должен получать шаблон вместо подписки"


async def test_admin_garbage_still_gets_template_hint(tmp_path, monkeypatch):
    """Обычный нераспознанный текст по-прежнему просит формат события."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "events.db")
    await db.init_db()

    message = _FakeMessage("привет как дела")
    await bot.handle_admin_text(message)

    assert len(message.calls) == 1
    assert "Не смог распознать формат" in message.calls[0]["text"]
    assert "минимум" in message.calls[0]["text"]