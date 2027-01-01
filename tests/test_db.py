"""CRUD событий и подписок, валидаторы, каскады, таймзона события."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import aiosqlite
import pytest

import config
import db

from conftest import make_event


@pytest.fixture
async def fresh_db(tmp_path, monkeypatch):
    """Изолированная база на каждый тест."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "events.db")
    await db.init_db()


def test_event_tz_prefers_event_then_default():
    assert db.event_tz({"tz": "Europe/Berlin"}) == ZoneInfo("Europe/Berlin")
    assert db.event_tz({"tz": ""}) is config.DEFAULT_TZ
    assert db.event_tz({}) is config.DEFAULT_TZ
    # Неизвестная таймзона в БД не должна ронять показ — фолбэк на дефолт.
    assert db.event_tz({"tz": "Mars/Olympus"}) is config.DEFAULT_TZ


async def test_create_get_roundtrip(fresh_db):
    event = make_event()
    await db.create_event(event)
    loaded = await db.get_event(event["id"])
    assert loaded is not None
    assert loaded["title"] == event["title"]
    assert loaded["tz"] == ""
    assert await db.event_id_exists(event["id"])


async def test_create_with_timezone(fresh_db):
    await db.create_event(make_event(tz="Europe/Berlin"))
    loaded = await db.get_event("TestID_1")
    assert loaded["tz"] == "Europe/Berlin"


async def test_update_event(fresh_db):
    await db.create_event(make_event())
    # Некорректная пара start/end отклоняется CHECK-ограничением схемы.
    with pytest.raises(aiosqlite.IntegrityError):
        await db.update_event(
            "TestID_1",
            make_event(title="Сломанное", starts_at_utc="2027-02-01 10:00:00"),  # end раньше start
        )
    await db.update_event(
        "TestID_1",
        make_event(
            title="Новое название",
            starts_at_utc="2027-02-01 10:00:00",
            ends_at_utc="2027-02-01 11:30:00",
            tz="UTC",
        ),
    )
    loaded = await db.get_event("TestID_1")
    assert loaded["title"] == "Новое название"
    assert loaded["starts_at_utc"] == "2027-02-01 10:00:00"
    assert loaded["tz"] == "UTC"
    # Подписки переживают правку.
    await db.subscribe("TestID_1", 42)
    await db.update_event("TestID_1", make_event(title="Ещё раз"))
    assert await db.get_subscribers("TestID_1") == [42]


async def test_invalid_ids_rejected_before_db(fresh_db):
    with pytest.raises(ValueError):
        await db.create_event(make_event(id="bad id!"))
    with pytest.raises(ValueError):
        await db.create_event(make_event(id="a" * 17))
    with pytest.raises(ValueError):
        await db.subscribe("bad id!", 42)
    with pytest.raises(ValueError):
        await db.unsubscribe("TestID_1", 0)
    with pytest.raises(ValueError):
        await db.subscribe("TestID_1", True)  # bool — не user_id


async def test_duplicate_id_rejected(fresh_db):
    await db.create_event(make_event())
    with pytest.raises(aiosqlite.IntegrityError):
        await db.create_event(make_event(title="Другое"))


async def test_check_constraint_rejects_bad_id(fresh_db):
    # Валидатор Python пропускает такой id, а CHECK в схеме — нет.
    with pytest.raises(aiosqlite.IntegrityError):
        async with db._connect() as conn:
            await conn.execute(
                "INSERT INTO events (id, title, description, location,"
                " starts_at_utc, ends_at_utc, tz) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("bad;id", "t", "", "", "2027-01-15 18:00:00", "2027-01-15 19:00:00", ""),
            )


async def test_subscribe_idempotent_and_counts(fresh_db):
    await db.create_event(make_event())
    assert await db.subscribe("TestID_1", 100) is True
    assert await db.subscribe("TestID_1", 100) is False  # повтор — без дубля
    assert await db.subscribe("TestID_1", 200) is True
    assert sorted(await db.get_subscribers("TestID_1")) == [100, 200]
    assert await db.unsubscribe("TestID_1", 100) is True
    assert await db.unsubscribe("TestID_1", 100) is False


async def test_delete_cascades_subscriptions(fresh_db):
    await db.create_event(make_event())
    await db.subscribe("TestID_1", 100)
    await db.delete_event("TestID_1")
    assert await db.get_subscribers("TestID_1") == []
    assert await db.get_user_subscriptions(100) == []


async def test_delete_expired_events(fresh_db):
    past = make_event(id="Past_1", starts_at_utc="2020-01-01 10:00:00", ends_at_utc="2020-01-01 11:00:00")
    future = make_event(id="Future_1")
    await db.create_event(past)
    await db.create_event(future)
    removed = await db.delete_expired_events(db.utcnow_str())
    assert removed == ["Past_1"]
    assert await db.event_id_exists("Past_1") is False
    assert await db.event_id_exists("Future_1") is True


async def test_list_future_events_sorted(fresh_db):
    later = make_event(
        id="Later_1",
        starts_at_utc="2027-06-01 10:00:00",
        ends_at_utc="2027-06-01 11:00:00",
    )
    sooner = make_event(
        id="Sooner_1",
        starts_at_utc="2027-02-01 10:00:00",
        ends_at_utc="2027-02-01 11:00:00",
    )
    await db.create_event(later)
    await db.create_event(sooner)
    events = await db.list_future_events("2027-01-01 00:00:00")
    assert [e["id"] for e in events] == ["Sooner_1", "Later_1"]


async def test_user_subscriptions_sorted(fresh_db):
    await db.create_event(make_event(id="B_1", starts_at_utc="2027-03-01 10:00:00", ends_at_utc="2027-03-01 11:00:00"))
    await db.create_event(make_event(id="A_1", starts_at_utc="2027-02-01 10:00:00", ends_at_utc="2027-02-01 11:00:00"))
    await db.subscribe("B_1", 7)
    await db.subscribe("A_1", 7)
    events = await db.get_user_subscriptions(7)
    assert [e["id"] for e in events] == ["A_1", "B_1"]


async def test_wal_mode_enabled(fresh_db):
    async with db._connect() as conn:
        cur = await conn.execute("PRAGMA journal_mode")
        row = await cur.fetchone()
    assert row[0].lower() == "wal"


def test_utc_roundtrip():
    dt = datetime(2027, 1, 15, 19, 0, tzinfo=timezone(timedelta(hours=3)))
    assert db.to_utc_str(dt) == "2027-01-15 16:00:00"
    assert db.from_utc_str("2027-01-15 16:00:00") == dt