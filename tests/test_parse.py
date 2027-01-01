"""Разбор текста события и извлечение кода подписки."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import bot
import config


def test_full_format():
    parsed = bot.parse_event_text(
        "2027-01-15 19:00 | 90 | Разбор проекта | Обсуждаем архитектуру | Онлайн"
    )
    assert parsed.title == "Разбор проекта"
    assert parsed.description == "Обсуждаем архитектуру"
    assert parsed.location == "Онлайн"
    assert parsed.duration_min == 90
    assert parsed.tz_name == ""
    assert parsed.starts_local == datetime(2027, 1, 15, 19, 0, tzinfo=config.DEFAULT_TZ)
    assert parsed.starts_utc == parsed.starts_local.astimezone(timezone.utc)
    assert parsed.ends_utc - parsed.starts_utc == timedelta(minutes=90)


def test_defaults_and_optional_fields():
    parsed = bot.parse_event_text("2027-03-10 10:00 | Только название")
    assert parsed.duration_min == 60
    assert parsed.description == ""
    assert parsed.location == ""
    assert parsed.tz_name == ""


def test_timezone_field():
    parsed = bot.parse_event_text(
        "2027-01-15 19:00 | 60 | Митап | Короткий доклад | Berlin office | Europe/Berlin"
    )
    assert parsed.tz_name == "Europe/Berlin"
    expected = datetime(2027, 1, 15, 19, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    assert parsed.starts_local == expected
    assert parsed.starts_utc == expected.astimezone(timezone.utc)


def test_bad_timezone_rejected():
    with pytest.raises(ValueError):
        bot.parse_event_text("2027-01-15 19:00 | Митап | описание | место | Mars/Olympus")


def test_no_title_rejected():
    with pytest.raises(ValueError):
        bot.parse_event_text("2027-01-15 19:00")


def test_bad_date_rejected():
    with pytest.raises(ValueError):
        bot.parse_event_text("15.01.2027 19:00 | Митап")


def test_zero_duration_rejected():
    with pytest.raises(ValueError):
        bot.parse_event_text("2027-01-15 19:00 | 0 | Митап")


def test_too_long_fields_helper():
    long_title = "я" * (bot.TITLE_MAX_LEN + 1)
    assert bot._too_long_fields(long_title, "", "") == ["Название"]
    assert bot._too_long_fields("ок", "о" * (bot.DESCRIPTION_MAX_LEN + 1), "") == ["Описание"]
    assert bot._too_long_fields("ок", "", "л" * (bot.LOCATION_MAX_LEN + 1)) == ["Локация"]
    assert bot._too_long_fields("ок", "", "") == []


def test_extract_event_code():
    assert bot.extract_event_code("https://t.me/mybot?start=ev_AbCd1234_-") == "AbCd1234_-"
    assert bot.extract_event_code("ev_AbCd1234") == "AbCd1234"
    assert bot.extract_event_code("AbCd1234") == "AbCd1234"
    assert bot.extract_event_code("https://t.me/mybot?start=cal_AbCd1234") is None
    assert bot.extract_event_code("просто текст") is None
    assert bot.extract_event_code("") is None