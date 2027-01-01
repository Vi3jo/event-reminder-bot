"""Мастер создания события: обязательные поля первыми, кнопки, валидация, отмена."""

from datetime import timedelta as _timedelta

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
        self.edited_markup: object = None

    async def answer(self, text, **kwargs) -> None:
        self.calls.append({"text": text, **kwargs})

    async def edit_reply_markup(self, reply_markup=None) -> None:
        self.edited_markup = reply_markup


class _FakeCallback:
    """Замена CallbackQuery для wiz:-колбэков."""

    from_user = _FakeUser()

    def __init__(self, data: str, message: _FakeMessage | None = None) -> None:
        self.data = data
        self.message = message if message is not None else _FakeMessage()
        self.answers: list[dict] = []

    async def answer(self, *args, **kwargs) -> None:
        self.answers.append({"args": args, **kwargs})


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


async def _answer_date_then_title() -> None:
    """Оба обязательных шага заполнены — дальше идут необязательные вопросы."""
    await bot.handle_admin_text(_FakeMessage("2099-01-15 19:00"))
    await bot.handle_admin_text(_FakeMessage("Тест"))


def _button_texts(markup) -> list[str]:
    return [button.text for row in markup.inline_keyboard for button in row]


async def test_wizard_button_opens_first_question(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)

    message = await _start_wizard()

    assert "шаг 1/6" in message.calls[-1]["text"]
    assert _FakeUser.id in bot._WIZARD_STATE
    # На обязательных шагах только отмена — сохранять пока нечего.
    assert _button_texts(message.calls[-1]["reply_markup"]) == ["❌ Отменить"]


async def test_wizard_optional_questions_have_save_and_skip(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    await _start_wizard()

    # После даты — обязательный вопрос о названии, без кнопок сохранения.
    m_date = _FakeMessage("2099-01-15 19:00")
    await bot.handle_admin_text(m_date)
    assert "Шаг 2/6" in m_date.calls[-1]["text"]
    assert _button_texts(m_date.calls[-1]["reply_markup"]) == ["❌ Отменить"]

    # После названия — первый необязательный вопрос с кнопками и показом дефолтов.
    m_title = _FakeMessage("Тест")
    await bot.handle_admin_text(m_title)
    texts = _button_texts(m_title.calls[-1]["reply_markup"])
    assert texts == ["💾 Сохранить", "⏭ Пропустить вопрос", "❌ Отменить"]
    assert "60 мин" in m_title.calls[-1]["text"]


async def test_wizard_full_flow_with_defaults(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    await _start_wizard()

    message = _FakeMessage()
    for answer in ["2099-01-15 19:00", "Тест", "-", "-", "-", "-"]:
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

    for answer in ["2099-01-15 19:00", "Разбор", "90", "Архитектура", "Онлайн", "Europe/Berlin"]:
        await bot.handle_admin_text(_FakeMessage(answer))

    events = await db.list_upcoming_events_with_counts(db.utcnow_str())
    assert len(events) == 1
    event = events[0]
    assert event["tz"] == "Europe/Berlin"
    assert event["description"] == "Архитектура"
    assert event["location"] == "Онлайн"
    # 19:00 в Berlin в январе — это 18:00 UTC.
    assert event["starts_at_utc"].startswith("2099-01-15 18:00")


async def test_wizard_save_button_creates_event_with_defaults(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    await _start_wizard()
    await _answer_date_then_title()

    callback = _FakeCallback("wiz:save")
    await bot.cb_wizard_save(callback)

    assert _FakeUser.id not in bot._WIZARD_STATE
    events = await db.list_upcoming_events_with_counts(db.utcnow_str())
    assert len(events) == 1
    event = events[0]
    assert event["title"] == "Тест"
    assert event["description"] == ""
    assert event["location"] == ""
    assert event["tz"] == ""
    assert "Событие создано" in callback.message.calls[-1]["text"]


async def test_wizard_save_button_keeps_filled_values(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    await _start_wizard()
    await bot.handle_admin_text(_FakeMessage("2099-01-15 19:00"))
    await bot.handle_admin_text(_FakeMessage("Разбор"))
    await bot.handle_admin_text(_FakeMessage("90"))  # длительность введена

    callback = _FakeCallback("wiz:save")
    await bot.cb_wizard_save(callback)

    events = await db.list_upcoming_events_with_counts(db.utcnow_str())
    assert len(events) == 1
    event = events[0]
    assert event["description"] == ""  # остальное — дефолты
    starts = db.from_utc_str(event["starts_at_utc"])
    ends = db.from_utc_str(event["ends_at_utc"])
    assert ends - starts == _timedelta(minutes=90), "введённая длительность сохранена"


async def test_wizard_skip_button_matches_dash(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    await _start_wizard()
    await _answer_date_then_title()

    # Пропускаем все четыре необязательных вопроса кнопками.
    for _ in range(4):
        callback = _FakeCallback("wiz:skip")
        await bot.cb_wizard_skip(callback)

    assert _FakeUser.id not in bot._WIZARD_STATE
    events = await db.list_upcoming_events_with_counts(db.utcnow_str())
    assert len(events) == 1
    assert events[0]["title"] == "Тест"
    assert events[0]["tz"] == ""
    assert "Событие создано" in callback.message.calls[-1]["text"]


async def test_wizard_cancel_button(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    await _start_wizard()

    callback = _FakeCallback("wiz:cancel")
    await bot.cb_wizard_cancel(callback)

    assert _FakeUser.id not in bot._WIZARD_STATE
    assert "отменён" in callback.message.calls[-1]["text"]
    events = await db.list_upcoming_events_with_counts(db.utcnow_str())
    assert events == []


async def test_wizard_save_button_requires_required_fields(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    await _start_wizard()

    # Кнопка могла остаться на старом сообщении: без обязательных полей событие не создаём.
    callback = _FakeCallback("wiz:save")
    await bot.cb_wizard_save(callback)

    assert _FakeUser.id in bot._WIZARD_STATE, "мастер не должен завершаться без данных"
    events = await db.list_upcoming_events_with_counts(db.utcnow_str())
    assert events == []


async def test_wizard_buttons_after_finish_are_inert(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    await _start_wizard()
    await _answer_date_then_title()
    callback = _FakeCallback("wiz:save")
    await bot.cb_wizard_save(callback)

    # Повторное нажатие на уже завершённом мастере не создаёт второе событие.
    late = _FakeCallback("wiz:save")
    await bot.cb_wizard_save(late)
    assert any("завершён" in str(answer) for answer in late.answers)
    events = await db.list_upcoming_events_with_counts(db.utcnow_str())
    assert len(events) == 1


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
    await bot.handle_admin_text(_FakeMessage("Тест"))
    message = _FakeMessage("полтора часа")
    await bot.handle_admin_text(message)

    assert "целое число минут" in message.calls[-1]["text"]
    assert bot._WIZARD_STATE[_FakeUser.id]["step"] == 2


async def test_wizard_requires_title(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    await _start_wizard()

    await bot.handle_admin_text(_FakeMessage("2099-01-15 19:00"))
    message = _FakeMessage("-")
    await bot.handle_admin_text(message)

    assert "Название обязательно" in message.calls[-1]["text"]
    assert bot._WIZARD_STATE[_FakeUser.id]["step"] == 1


async def test_wizard_bad_tz_repeats_question(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    await _start_wizard()

    for answer in ["2099-01-15 19:00", "Тест", "60", "-", "-", "Mars/Olympus"]:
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