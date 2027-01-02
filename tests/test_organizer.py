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
        self.edits: list[dict] = []

    async def answer(self, text, **kwargs) -> None:
        self.calls.append({"text": text, **kwargs})

    async def edit_text(self, text, **kwargs) -> None:
        self.edits.append({"text": text, **kwargs})

    @property
    def last_text(self) -> str:
        return self.calls[-1]["text"]


class _FakeCallback:
    def __init__(self, data: str, user_id: int = ORGANIZER_ID) -> None:
        self.data = data
        self.from_user = _FakeUser(user_id)
        self.message = _FakeMessage()
        self.bot = _FakeBot()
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


async def test_add_multiple_organizers(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    assert await db.add_organizer(ORGANIZER_ID) is True
    assert await db.add_organizer(555444333) is True
    assert await db.list_organizers() == [ORGANIZER_ID, 555444333]
    # Повторная регистрация того же id отклоняется.
    assert await db.add_organizer(ORGANIZER_ID) is False
    assert await db.list_organizers() == [ORGANIZER_ID, 555444333]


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


async def test_founding_code_rejected_once_organizer_exists(tmp_path, monkeypatch):
    """Учредительный код из .env работает только пока организаторов нет."""
    await _init_db(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "ORGANIZER_CODE", "secret-code")
    bot._organizers.clear()
    await db.add_organizer(ORGANIZER_ID)
    message = _FakeMessage("/register secret-code", user_id=777)
    await bot.cmd_register(message)
    assert "Неверный или использованный код" in message.last_text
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


# ---------- события общие: любой организатор правит и отменяет ----------

async def test_second_organizer_can_edit_foreign_event(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    bot._organizers.update({ORGANIZER_ID, 555444333})
    await db.create_event(make_event(id="Theirs", owner_id=555444333))
    callback = _FakeCallback("edit:Theirs", user_id=ORGANIZER_ID)
    await bot.cb_edit_prompt(callback)
    assert bot._EDIT_STATE.get(ORGANIZER_ID) == "Theirs"
    assert callback.answers[-1].get("show_alert") is None


async def test_second_organizer_can_cancel_foreign_event(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    bot._organizers.update({ORGANIZER_ID, 555444333})
    await db.create_event(make_event(id="Theirs", owner_id=555444333))
    callback = _FakeCallback("cancel_silent:Theirs", user_id=ORGANIZER_ID)
    await bot._cancel_event(callback, "Theirs", notify=False)
    assert await db.get_event("Theirs") is None


async def test_non_organizer_cannot_edit_or_cancel(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    bot._organizers.add(ORGANIZER_ID)
    await db.create_event(make_event(id="Any", owner_id=ORGANIZER_ID))
    callback = _FakeCallback("edit:Any", user_id=777)  # 777 — не организатор
    await bot.cb_edit_prompt(callback)
    assert callback.answers[0].get("show_alert") is True
    assert 777 not in bot._EDIT_STATE


# ---------- приглашения: /invite, /register по коду, /revoke ----------

async def test_invite_then_register_second_organizer(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone

    await _init_db(tmp_path, monkeypatch)
    bot._organizers.add(ORGANIZER_ID)
    invite_message = _FakeMessage("/invite", user_id=ORGANIZER_ID)
    await bot.cmd_invite(invite_message)
    code = invite_message.last_text.split("<code>")[1].split("</code>")[0]

    expires_at = db.to_utc_str(datetime.now(timezone.utc) + timedelta(hours=24))
    invites = await db.list_invites()
    assert len(invites) == 1
    assert invites[0]["code"] == code
    assert invites[0]["expires_at"] == expires_at or invites[0]["expires_at"] >= db.utcnow_str()

    new_message = _FakeMessage(f"/register {code}", user_id=555444333)
    await bot.cmd_register(new_message)
    assert "зарегистрированы как организатор" in new_message.last_text
    assert 555444333 in bot._organizers
    # Код одноразовый: повторная регистрация по нему не проходит.
    repeat = _FakeMessage(f"/register {code}", user_id=888999)
    await bot.cmd_register(repeat)
    assert 888999 not in bot._organizers
    assert await db.list_invites() == []


async def test_register_with_expired_invite_rejected(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    bot._organizers.add(ORGANIZER_ID)
    await db.create_invite("expired-code", ORGANIZER_ID, "2020-01-01 00:00:00")
    message = _FakeMessage("/register expired-code", user_id=777)
    await bot.cmd_register(message)
    assert "истёк" in message.last_text
    assert 777 not in bot._organizers
    # Истёкший код убран из таблицы.
    assert await db.list_invites() == []


async def test_revoke_invite(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    bot._organizers.add(ORGANIZER_ID)
    await db.create_invite("doomed", ORGANIZER_ID, "2999-01-01 00:00:00")
    message = _FakeMessage("/revoke doomed", user_id=ORGANIZER_ID)
    await bot.cmd_revoke(message)
    assert "отозвано" in message.last_text
    assert await db.list_invites() == []
    after = _FakeMessage("/register doomed", user_id=777)
    await bot.cmd_register(after)
    assert 777 not in bot._organizers


async def test_invite_commands_reject_non_organizer(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    bot._organizers.add(ORGANIZER_ID)
    for cmd in (bot.cmd_invite, bot.cmd_invites, bot.cmd_revoke):
        message = _FakeMessage("/invite", user_id=777)
        await cmd(message)
        assert "только организаторам" in message.last_text


# ---------- владелец убирает приглашённых организаторов ----------

async def test_remove_organizer_db_refuses_owner(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    await db.add_organizer(ORGANIZER_ID)
    await db.add_organizer(555444333)
    # Владелец (первый зарегистрированный) удалению не подлежит.
    assert await db.remove_organizer(ORGANIZER_ID) is False
    assert await db.list_organizers() == [ORGANIZER_ID, 555444333]
    # Приглашённого удалить можно.
    assert await db.remove_organizer(555444333) is True
    assert await db.list_organizers() == [ORGANIZER_ID]
    # Повторное удаление — False.
    assert await db.remove_organizer(555444333) is False


async def test_organizers_command_rejects_non_owner(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    bot._organizers.update({ORGANIZER_ID, 555444333})
    message = _FakeMessage("/organizers", user_id=555444333)  # организатор, но не владелец
    await bot.cmd_organizers(message)
    assert "владельцу" in message.last_text
    assert 555444333 in bot._organizers  # ничего не убрали


async def test_owner_lists_and_removes_invited_organizer(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    await db.add_organizer(ORGANIZER_ID)  # владелец — первый в БД
    bot._organizers.update({ORGANIZER_ID, 555444333})
    await db.add_organizer(555444333)  # приглашённый тоже есть в БД

    listing = _FakeMessage("/organizers", user_id=ORGANIZER_ID)
    await bot.cmd_organizers(listing)
    assert "Организаторы" in listing.last_text
    assert "владелец" in listing.last_text
    # Кнопка удаления есть только у не-владельца.
    buttons = listing.calls[-1]["reply_markup"].inline_keyboard
    assert len(buttons) == 1
    assert buttons[0][0].callback_data == "orgdel:555444333"

    # Шаг 1: подтверждение.
    prompt = _FakeCallback("orgdel:555444333", user_id=ORGANIZER_ID)
    await bot.cb_org_delete_prompt(prompt)
    assert "Убрать организатора" in prompt.message.edits[-1]["text"]

    # Шаг 2: подтверждающее нажатие — организатор удалён.
    confirm = _FakeCallback("orgdel_yes:555444333", user_id=ORGANIZER_ID)
    await bot.cb_org_delete_yes(confirm)
    assert 555444333 not in bot._organizers
    assert await db.list_organizers() == [ORGANIZER_ID]
    assert "Организатор убран" in confirm.answers[-1].get("args", ("",))[0]

    # Отмена возвращает список без изменений.
    bot._organizers.add(666777)
    await db.add_organizer(666777)
    cancel = _FakeCallback("orgdel_no", user_id=ORGANIZER_ID)
    await bot.cb_org_delete_no(cancel)
    assert 666777 in bot._organizers


async def test_owner_cannot_remove_self_via_callback(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    bot._organizers.add(ORGANIZER_ID)
    await db.add_organizer(ORGANIZER_ID)
    callback = _FakeCallback("orgdel_yes:111222333", user_id=ORGANIZER_ID)
    await bot.cb_org_delete_yes(callback)
    assert ORGANIZER_ID in bot._organizers
    assert await db.list_organizers() == [ORGANIZER_ID]


async def test_non_owner_cannot_remove_via_callback(tmp_path, monkeypatch):
    await _init_db(tmp_path, monkeypatch)
    await db.add_organizer(ORGANIZER_ID)  # владелец — первый в БД
    await db.add_organizer(555444333)
    bot._organizers.update({ORGANIZER_ID, 555444333})
    callback = _FakeCallback("orgdel_yes:555444333", user_id=ORGANIZER_ID)
    # Владелец жмёт удалить другого — можно; а не-владелец — нет:
    await bot.cb_org_delete_yes(callback)
    assert 555444333 not in bot._organizers

    bot._organizers.add(555444333)
    await db.add_organizer(555444333)
    rogue = _FakeCallback("orgdel_yes:111222333", user_id=555444333)
    await bot.cb_org_delete_yes(rogue)
    assert rogue.answers[-1].get("show_alert") is True
    assert ORGANIZER_ID in bot._organizers