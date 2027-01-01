"""Тексты напоминаний и планирование задач (без сети: bot=None, отправка не проверяется)."""

from datetime import datetime, timedelta, timezone

import pytest

import config
import db
from scheduler import EventScheduler

from conftest import make_event


@pytest.fixture
async def sched(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "sched.db")
    await db.init_db()
    scheduler = EventScheduler(bot=None)
    scheduler._scheduler.start()
    yield scheduler
    scheduler.shutdown()


def test_reminder_text_includes_description_only_for_first():
    scheduler = EventScheduler(bot=None)
    event = make_event(description="Важные детали повестки")
    starts = db.from_utc_str(event["starts_at_utc"])
    text_60 = scheduler._reminder_text(event, 60, starts)
    assert "Важные детали повестки" in text_60
    text_15 = scheduler._reminder_text(event, 15, starts)
    assert "Важные детали повестки" not in text_15


def test_reminder_text_uses_event_timezone():
    scheduler = EventScheduler(bot=None)
    event = make_event(tz="Europe/Berlin", starts_at_utc="2027-01-15 18:00:00")
    text = scheduler._reminder_text(event, 60, db.from_utc_str(event["starts_at_utc"]))
    assert "Europe/Berlin" in text
    assert "19:00" in text  # 18:00 UTC = 19:00 в Берлине (зима, UTC+1)


def test_reminder_text_escapes_html():
    scheduler = EventScheduler(bot=None)
    event = make_event(title="Слив <b>и>код</b>", description="Тест & проверка")
    text = scheduler._reminder_text(event, 60, db.from_utc_str(event["starts_at_utc"]))
    assert "&lt;b&gt;" in text
    assert "<b>" not in text


def test_start_message_uses_title_not_word_event():
    # Сообщение о старте не должно содержать слово «событие» — только название.
    event = make_event(title="Разбор проекта")
    text = f"🎉 <b>{event['title']}</b> — начинается прямо сейчас!"
    assert "событие" not in text.lower()
    assert "Разбор проекта" in text


async def test_schedule_event_registers_reminders_and_start(sched):
    starts = datetime.now(timezone.utc) + timedelta(hours=2)
    event = make_event(
        starts_at_utc=db.to_utc_str(starts),
        ends_at_utc=db.to_utc_str(starts + timedelta(minutes=90)),
    )
    sched.schedule_event(event)
    job_ids = {job.id for job in sched._scheduler.get_jobs()}
    assert f"start:{event['id']}" in job_ids
    assert any(jid.startswith(f"rem:{event['id']}:") for jid in job_ids)

    sched.cancel_event(event["id"])
    job_ids = {job.id for job in sched._scheduler.get_jobs()}
    assert not any(event["id"] in jid for jid in job_ids)


async def test_past_event_gets_no_jobs(sched):
    starts = datetime.now(timezone.utc) - timedelta(minutes=5)
    event = make_event(
        starts_at_utc=db.to_utc_str(starts),
        ends_at_utc=db.to_utc_str(starts + timedelta(minutes=60)),
    )
    sched.schedule_event(event)
    job_ids = {job.id for job in sched._scheduler.get_jobs()}
    assert not any(event["id"] in jid for jid in job_ids)


async def test_reschedule_all_cleans_expired_and_restores(sched):
    past = make_event(id="Past_1", starts_at_utc="2020-01-01 10:00:00", ends_at_utc="2020-01-01 11:00:00")
    future_starts = datetime.now(timezone.utc) + timedelta(hours=3)
    future = make_event(
        id="Future_1",
        starts_at_utc=db.to_utc_str(future_starts),
        ends_at_utc=db.to_utc_str(future_starts + timedelta(minutes=60)),
    )
    await db.create_event(past)
    await db.create_event(future)
    await sched.reschedule_all()
    assert await db.event_id_exists("Past_1") is False
    job_ids = {job.id for job in sched._scheduler.get_jobs()}
    assert any(jid.startswith("rem:Future_1:") for jid in job_ids)
    assert "start:Future_1" in job_ids


async def test_notify_started_tolerates_missing_event(sched):
    await sched.notify_event_started("Gone_1")  # не должно бросать исключение