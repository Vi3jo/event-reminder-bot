"""Организатор вместо ADMIN_IDS: регистрация по коду, владелец событий, первый запуск."""

import bot
import config
import db
from conftest import ORGANIZER_ID, make_event


class _FakeUser:
    def __init__(self, user_id: int) -> None:
        self.id = user_id


class _FakeBot:
    async def send_message(self, user_id: int, text: str, **kwargs) -> None:
        pass


class _FakeMessage:
    def __init__(self, text: str = "", user_id: int = ORGANIZER_ID) -> None:
        self.text = text
        self.from_user = _FakeUser(user_id)
        self.bot = _FakeBot()
        self.calls: list[dict] = []

    async def answer(self, text, **kwargs) -> None:
        self.calls.append({"text": text, **kwargs})

    @property
    def last_text(self) -> str:
        return self.calls[-1]["text"]


class _FakeCallback:
    def __init__(self, data: str, user_id: int = ORGANIZER_ID) -> None:
        self.data = data
        self.from_user = _FakeUser(user_id)
        self.message = _FakeMessage()
        self.answers: list[dict] = []

    async def answer(self, *args, **kwargs) -> None:
        self.answers.append({"args": args, **kwargs})


async def _init_db(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "events.db")
    await db.init_db()


# ---------- БД: организаторы и владельцы ----------

async def test_get_organizer_id_none_before_registration(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    assert await db.get_organizer_id() is None


async def test_add_organizer_only_first_wins(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    assert await db.add_organizer(ORGANIZER_ID) is True
    assert await db.get_organizer_id() == ORGANIZER_ID
    # Второй организатор отклоняется: бот закрепляется за первым.
    assert await db.add_organizer(555444333) is False
    assert await db.get_organizer_id() == ORGANIZER_ID


async def test_claim_unowned_events_assigns_first_organizer(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    await db.create_event(make_event(id="Old1", owner_id=None))
    await db.create_event(make_event(id="Old2", owner_id=None))
    await db.create_event(make_event(id="Mine", owner_id=555444333))
    claimed = await db.claim_unowned_events(ORGANIZER_ID)
    assert claimed == 2
    events = {e["id"]: e for e in await db.list_future_events(db.utcnow_str())}
    assert events["Old1"]["owner_id"] == ORGANIZER_ID
    assert events["Old2"]["owner_id"] == ORGANIZER_ID
    assert events["Mine"]["owner_id"] == 555444333


async def test_list_events_filtered_by_owner(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    await db.create_event(make_event(id="Mine1"))
    await db.create_event(make_event(id="Other", owner_id=555444333))
    mine = await db.list_upcoming_events_with_counts(db.utcnow_str(), ORGANIZER_ID)
    assert [e["id"] for e in mine] == ["Mine1"]
    all_events = await db.list_upcoming_events_with_counts(db.utcnow_str())
    assert {e["id"] for e in all_events} == {"Mine1", "Other"}


async def test_init_db_migrates_old_schema(tmp_path, monkeypatch):
    """Стара БД без organizer-колонок: init_db добавляет owner_id и таблицу организаторов."""
    path = tmp_path / "old.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    import aiosqlite

    async with aiosqlite.connect(path) as conn:
        await conn.execute(
            "CREATE TABLE events ("
            " id TEXT PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL,"
            " location TEXT NOT NULL, starts_at_utc TEXT NOT NULL,"
            " ends_at_utc TEXT NOT NULL, tz TEXT NOT NULL DEFAULT '')"
        )
        await conn.execute(
            "INSERT INTO events VALUES ('Legacy', 'Старое', '', '',"
            " '2027-01-15 18:00:00', '2027-01-15 19:30:00', '')"
        )
        await conn.commit()

    await db.init_db()
    assert await db.get_organizer_id() is None
    events = {e["id"]: e for e in await db.list_future_events(db.utcnow_str())}
    assert events["Legacy"]["owner_id"] is None
    assert await db.claim_unowned_events(ORGANIZER_ID) == 1


# ---------- /register ----------

async def test_register_wrong_code_rejected(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "ORGANIZER_CODE", "secret-code")
    bot._organizers.clear()
    message = _FakeMessage("/register подставили-не-тот", user_id=777)
    await bot.cmd_register(message)
    assert "Неверный код" in message.last_text
    assert await db.get_organizer_id() is None
    assert 777 not in bot._organizers


async def test_register_without_code_shows_usage(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "ORGANIZER_CODE", "secret-code")
    bot._organizers.clear()
    message = _FakeMessage("/register", user_id=777)
    await bot.cmd_register(message)
    assert "Неверный код" in message.last_text
    assert await db.get_organizer_id() is None


async def test_register_correct_code(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "ORGANIZER_CODE", "secret-code")
    bot._organizers.clear()
    # Событие без владельца из «старой» жизни должно достаться новому организатору.
    await db.create_event(make_event(id="Old1", owner_id=None))
    message = _FakeMessage("/register secret-code", user_id=777)
    await bot.cmd_register(message)
    assert "зарегистрированы как организатор" in message.last_text
    assert "Старые события" in message.last_text
    assert 777 in bot._organizers
    assert await db.get_organizer_id() == 777
    events = {e["id"]: e for e in await db.list_future_events(db.utcnow_str())}
    assert events["Old1"]["owner_id"] == 777


async def test_register_closed_when_organizer_exists(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "ORGANIZER_CODE", "secret-code")
    bot._organizers.clear()
    await db.add_organizer(ORGANIZER_ID)
    message = _FakeMessage("/register secret-code", user_id=777)
    await bot.cmd_register(message)
    assert "регистрация закрыта" in message.last_text
    assert 777 not in bot._organizers


async def test_register_already_organizer(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "ORGANIZER_CODE", "secret-code")
    bot._organizers.add(ORGANIZER_ID)
    message = _FakeMessage("/register secret-code", user_id=ORGANIZER_ID)
    await bot.cmd_register(message)
    assert "уже зарегистрированы" in message.last_text


async def test_register_fails_closed_without_env_code(tmp_path, monkeypatch):
    """ORGANIZER_CODE пуст — регистрация закрыта, бот работает только на подписку."""
    await _init_db(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "ORGANIZER_CODE", "")
    bot._organizers.clear()
    message = _FakeMessage("/register что угодно", user_id=777)
    await bot.cmd_register(message)
    assert "ORGANIZER_CODE" in message.last_text
    assert await db.get_organizer_id() is None
    assert 777 not in bot._organizers


# ---------- первый запуск: /start и /help ----------

async def test_start_without_organizer_shows_registration(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    bot._organizers.clear()
    message = _FakeMessage("/start", user_id=777)
    await bot.cmd_start(message)
    assert "/register" in message.last_text
    assert "ORGANIZER_CODE" in message.last_text


async def test_help_without_organizer_mentions_register(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    bot._organizers.clear()
    message = _FakeMessage("/help", user_id=777)
    await bot.cmd_help(message)
    assert "/register" in message.last_text


# ---------- создание события проставляет владельца ----------

async def test_created_event_gets_owner(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    bot._organizers.add(ORGANIZER_ID)
    message = _FakeMessage("2027-06-01 19:00 | 60 | Тест владельца", user_id=ORGANIZER_ID)
    await bot.handle_admin_text(message)
    events = await db.list_future_events(db.utcnow_str())
    assert len(events) == 1
    assert events[0]["owner_id"] == ORGANIZER_ID


# ---------- чужие события не редактируются и не отменяются ----------

async def test_edit_prompt_rejects_foreign_event(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    bot._organizers.add(ORGANIZER_ID)
    await db.create_event(make_event(id="Foreign", owner_id=555444333))
    callback = _FakeCallback("edit:Foreign", user_id=ORGANIZER_ID)
    await bot.cb_edit_prompt(callback)
    assert ORGANIZER_ID not in bot._EDIT_STATE
    assert callback.answers[0].get("show_alert") is True


async def test_cancel_prompt_rejects_foreign_event(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    bot._organizers.add(ORGANIZER_ID)
    await db.create_event(make_event(id="Foreign", owner_id=555444333))
    callback = _FakeCallback("cancel:Foreign", user_id=ORGANIZER_ID)
    await bot.cb_cancel_prompt(callback)
    assert callback.answers[0].get("show_alert") is True
    # Событие чужого организатора осталось на месте.
    assert await db.get_event("Foreign") is not None


async def test_cancel_actions_reject_foreign_event(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    bot._organizers.add(ORGANIZER_ID)
    await db.create_event(make_event(id="Foreign", owner_id=555444333))
    callback = _FakeCallback("cancel_silent:Foreign", user_id=ORGANIZER_ID)
    await bot._cancel_event(callback, "Foreign", notify=False)
    assert await db.get_event("Foreign") is not None