"""Правка события: копируемая строка, поштучное редактирование полей, парсер."""

from datetime import datetime, timezone

import pytest

import bot
import config
import db
from conftest import make_event


class _FakeUser:
    id = 111222333


class _FakeBot:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, user_id: int, text: str, **kwargs) -> None:
        self.sent.append((user_id, text))


class _FakeMessage:
    from_user = _FakeUser()

    def __init__(self, text: str = "", bot_: _FakeBot | None = None) -> None:
        self.text = text
        self.bot = bot_ if bot_ is not None else _FakeBot()
        self.calls: list[dict] = []
        self.edited: list[dict] = []

    async def answer(self, text, **kwargs) -> None:
        self.calls.append({"text": text, **kwargs})

    async def edit_text(self, text, **kwargs) -> None:
        self.edited.append({"text": text, **kwargs})


class _FakeCallback:
    from_user = _FakeUser()

    def __init__(self, data: str, message: _FakeMessage | None = None) -> None:
        self.data = data
        self.message = message if message is not None else _FakeMessage()
        self.answers: list[dict] = []

    async def answer(self, *args, **kwargs) -> None:
        self.answers.append({"args": args, **kwargs})


@pytest.fixture(autouse=True)
def clean_edit_state():
    bot._EDIT_STATE.clear()
    bot._EDIT_FIELD_STATE.clear()
    yield
    bot._EDIT_STATE.clear()
    bot._EDIT_FIELD_STATE.clear()


async def _init_db(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "events.db")
    await db.init_db()


async def _insert(event: dict) -> None:
    await db.create_event(event)


def _button_texts(markup) -> list[str]:
    return [button.text for row in markup.inline_keyboard for button in row]


def _callback_data(markup) -> list[str]:
    return [button.callback_data for row in markup.inline_keyboard for button in row]


# ---------- парсер: пустые поля сохраняют позиции ----------

def test_parser_keeps_inner_empty_fields():
    parsed = bot.parse_event_text("2027-01-15 19:00 | 90 | Название |  | Онлайн")
    assert parsed.title == "Название"
    assert parsed.description == ""
    assert parsed.location == "Онлайн"


def test_parser_strips_trailing_empty_fields():
    parsed = bot.parse_event_text("2027-01-15 19:00 | 90 | Название | Описание |   ")
    assert parsed.location == ""


# ---------- копируемая строка события ----------

async def test_copy_line_roundtrips_through_parser(tmp_path, monkeypatch):
    event = make_event()
    line = bot._event_copy_line(event)
    assert line == "2027-01-15 21:00 | 90 | Встреча команды | Обсудим планы и риски | Онлайн"
    parsed = bot.parse_event_text(line)
    assert parsed.title == event["title"]
    assert parsed.description == event["description"]
    assert parsed.location == event["location"]
    assert parsed.duration_min == 90


async def test_copy_line_keeps_positions_with_empty_description(tmp_path, monkeypatch):
    event = make_event(description="", tz="Europe/Berlin")
    line = bot._event_copy_line(event)
    # Берлин в январе — UTC+1: 18:00 UTC = 19:00 местного.
    assert line == "2027-01-15 19:00 | 90 | Встреча команды |  | Онлайн | Europe/Berlin"
    parsed = bot.parse_event_text(line)
    assert parsed.description == ""
    assert parsed.location == "Онлайн"
    assert parsed.tz_name == "Europe/Berlin"


async def test_copy_line_drops_empty_tail(tmp_path, monkeypatch):
    event = make_event(description="", location="")
    line = bot._event_copy_line(event)
    assert line == "2027-01-15 21:00 | 90 | Встреча команды"


# ---------- экран правки ----------

async def test_edit_prompt_shows_copy_line_and_field_buttons(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    event = make_event()
    await _insert(event)

    callback = _FakeCallback(f"edit:{event['id']}")
    await bot.cb_edit_prompt(callback)

    assert bot._EDIT_STATE[_FakeUser.id] == event["id"]
    text = callback.message.edited[-1]["text"]
    assert bot._event_copy_line(event) in text
    assert "<code>" in text
    assert _callback_data(callback.message.edited[-1]["reply_markup"]) == [
        "edit_field:datetime",
        "edit_field:duration",
        "edit_field:title",
        "edit_field:description",
        "edit_field:location",
        "edit_field:tz",
        "edit_abort",
    ]


async def test_edit_field_button_asks_one_question(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    event = make_event()
    await _insert(event)
    bot._EDIT_STATE[_FakeUser.id] = event["id"]

    await bot.cb_edit_field(_FakeCallback("edit_field:bogus"))  # неизвестное поле
    assert _FakeUser.id not in bot._EDIT_FIELD_STATE

    msg = _FakeMessage()
    await bot.cb_edit_field(_FakeCallback("edit_field:description", msg))

    assert bot._EDIT_FIELD_STATE[_FakeUser.id] == "description"
    assert "Сейчас:" in msg.calls[-1]["text"]
    assert "Обсудим планы и риски" in msg.calls[-1]["text"]


# ---------- применение правки поля ----------

async def _start_field_edit(tmp_path, monkeypatch, field: str, event: dict | None = None):
    await _init_db(tmp_path, monkeypatch)
    event = event if event is not None else make_event()
    await _insert(event)
    bot._EDIT_STATE[_FakeUser.id] = event["id"]
    bot._EDIT_FIELD_STATE[_FakeUser.id] = field
    return event


async def test_field_edit_title_updates_and_notifies(tmp_path, monkeypatch):
    event = await _start_field_edit(tmp_path, monkeypatch, "title")
    await db.subscribe(event["id"], 555000111)
    message = _FakeMessage("Новое название")

    await bot._apply_field_edit(message, event["id"], "title")

    updated = await db.get_event(event["id"])
    assert updated["title"] == "Новое название"
    assert _FakeUser.id not in bot._EDIT_FIELD_STATE  # поле применено, меню открыто
    assert "Подписчиков уведомлено: 1" in message.calls[-2]["text"]
    assert message.calls[-1]["text"].count("Новое название") >= 1  # меню с новой строкой
    # Подписчик получил «было/стало»:
    assert any("Новое название" in text for _, text in message.bot.sent)


async def test_field_edit_duration_changes_end_time(tmp_path, monkeypatch):
    event = await _start_field_edit(tmp_path, monkeypatch, "duration")
    message = _FakeMessage("120")

    await bot._apply_field_edit(message, event["id"], "duration")

    updated = await db.get_event(event["id"])
    assert updated["ends_at_utc"] == "2027-01-15 20:00:00"  # 18:00 UTC + 120 мин


async def test_field_edit_duration_rejects_garbage(tmp_path, monkeypatch):
    event = await _start_field_edit(tmp_path, monkeypatch, "duration")
    message = _FakeMessage("полтора часа")

    await bot._apply_field_edit(message, event["id"], "duration")

    assert "целое число минут" in message.calls[-1]["text"]
    assert (await db.get_event(event["id"]))["ends_at_utc"] == event["ends_at_utc"]
    assert bot._EDIT_FIELD_STATE[_FakeUser.id] == "duration"  # состояние сохранено


async def test_field_edit_title_rejects_empty(tmp_path, monkeypatch):
    event = await _start_field_edit(tmp_path, monkeypatch, "title")
    message = _FakeMessage("-")

    await bot._apply_field_edit(message, event["id"], "title")

    assert "Название не может быть пустым" in message.calls[-1]["text"]


async def test_field_edit_description_dash_clears(tmp_path, monkeypatch):
    event = await _start_field_edit(tmp_path, monkeypatch, "description")
    message = _FakeMessage("-")

    await bot._apply_field_edit(message, event["id"], "description")

    assert (await db.get_event(event["id"]))["description"] == ""


async def test_field_edit_datetime_rejects_past(tmp_path, monkeypatch):
    event = await _start_field_edit(tmp_path, monkeypatch, "datetime")
    message = _FakeMessage("2020-01-01 10:00")

    await bot._apply_field_edit(message, event["id"], "datetime")

    assert "уже прошло" in message.calls[-1]["text"]
    assert (await db.get_event(event["id"]))["starts_at_utc"] == event["starts_at_utc"]


async def test_field_edit_datetime_shifts_start_keeps_duration(tmp_path, monkeypatch):
    event = await _start_field_edit(tmp_path, monkeypatch, "datetime")
    message = _FakeMessage("2099-03-01 10:00")

    await bot._apply_field_edit(message, event["id"], "datetime")

    updated = await db.get_event(event["id"])
    # 10:00 Europe/Moscow = 07:00 UTC; длительность 90 минут сохранена.
    assert updated["starts_at_utc"] == "2099-03-01 07:00:00"
    assert updated["ends_at_utc"] == "2099-03-01 08:30:00"


async def test_field_edit_tz_keeps_wall_time(tmp_path, monkeypatch):
    event = await _start_field_edit(tmp_path, monkeypatch, "tz")
    message = _FakeMessage("Europe/Berlin")

    await bot._apply_field_edit(message, event["id"], "tz")

    updated = await db.get_event(event["id"])
    # 21:00 по Москве = 20:00 по Берлину (январь, CET): настенное время то же.
    assert updated["tz"] == "Europe/Berlin"
    assert updated["starts_at_utc"] == "2027-01-15 20:00:00"
    assert updated["ends_at_utc"] == "2027-01-15 21:30:00"


async def test_field_edit_tz_rejects_unknown_zone(tmp_path, monkeypatch):
    event = await _start_field_edit(tmp_path, monkeypatch, "tz")
    message = _FakeMessage("Mars/Olympus")

    await bot._apply_field_edit(message, event["id"], "tz")

    assert "Неизвестный часовой пояс" in message.calls[-1]["text"]


async def test_field_edit_no_change_returns_to_menu(tmp_path, monkeypatch):
    event = await _start_field_edit(tmp_path, monkeypatch, "title")
    message = _FakeMessage(event["title"])

    await bot._apply_field_edit(message, event["id"], "title")

    assert "Ничего не изменилось" in message.calls[-2]["text"]
    assert "reply_markup" in message.calls[-1]  # меню правки показано заново
    assert (await db.get_event(event["id"]))["title"] == event["title"]


async def test_field_edit_missing_event_clears_state(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    bot._EDIT_STATE[_FakeUser.id] = "GoneID1"
    bot._EDIT_FIELD_STATE[_FakeUser.id] = "title"
    message = _FakeMessage("Текст")

    await bot._apply_field_edit(message, "GoneID1", "title")

    assert _FakeUser.id not in bot._EDIT_STATE
    assert _FakeUser.id not in bot._EDIT_FIELD_STATE
    assert "уже удалено" in message.calls[-1]["text"]


# ---------- отмена правки ----------

async def test_abort_clears_both_states(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    event = make_event()
    await _insert(event)
    bot._EDIT_STATE[_FakeUser.id] = event["id"]
    bot._EDIT_FIELD_STATE[_FakeUser.id] = "title"

    await bot.cb_edit_abort(_FakeCallback("edit_abort"))

    assert not bot._EDIT_STATE and not bot._EDIT_FIELD_STATE


async def test_cancel_edit_clears_both_states(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    event = make_event()
    await _insert(event)
    bot._EDIT_STATE[_FakeUser.id] = event["id"]
    bot._EDIT_FIELD_STATE[_FakeUser.id] = "title"

    await bot.cmd_cancel_edit(_FakeMessage("/cancel_edit"))

    assert not bot._EDIT_STATE and not bot._EDIT_FIELD_STATE


# ---------- мастер: копируемая сегодняшняя дата ----------

async def test_wizard_step_one_shows_today_date(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    message = _FakeMessage(bot.WIZARD_MENU_TEXT)
    await bot.on_wizard_button(message)

    today = datetime.now(config.DEFAULT_TZ).strftime("%Y-%m-%d")
    assert f"<code>{today}</code>" in message.calls[-1]["text"]