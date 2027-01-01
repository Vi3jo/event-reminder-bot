"""Генерация event_id, .ics (фолдинг, экранирование, мультифайл) и Google Calendar URL."""

import re
import urllib.parse

import db
import links

from conftest import make_event


async def test_new_event_id_charset():
    await db.init_db()
    event_id = await links.new_event_id()
    assert re.fullmatch(r"[A-Za-z0-9_-]{10}", event_id)


def test_ics_escape():
    assert links._ics_escape("a,b;c\\d\ne") == "a\\,b\\;c\\\\d\\ne"
    assert links._ics_escape("a\r\nb") == "a\\nb"


def test_ics_lines_folded_to_75_octets():
    ics = links.build_ics(make_event(title="Очень длинное название события " * 15)).decode("utf-8")
    for line in ics.split("\r\n"):
        assert len(line.encode("utf-8")) <= 75, f"строка длиннее 75 октетов: {line!r}"


def test_ics_folding_is_reversible():
    title = "Обсудим: планы, риски; детали \\ и переносы строк в заголовке"
    ics = links.build_ics(make_event(title=title)).decode("utf-8")
    unfolded = ics.replace("\r\n ", "")  # склеиваем фолд
    summary_line = next(
        line for line in unfolded.split("\r\n") if line.startswith("SUMMARY:")
    )
    value = summary_line[len("SUMMARY:") :]
    value = (
        value.replace("\\n", "\n")
        .replace("\\;", ";")
        .replace("\\,", ",")
        .replace("\\\\", "\\")
    )
    assert value == title


def test_ics_structure():
    ics = links.build_ics(make_event()).decode("utf-8")
    assert ics.startswith("BEGIN:VCALENDAR\r\n")
    assert ics.endswith("END:VCALENDAR\r\n")
    assert "VERSION:2.0" in ics
    assert "BEGIN:VEVENT" in ics and "END:VEVENT" in ics
    assert "TRIGGER:-PT30M" in ics
    assert "UID:TestID_1@event-reminder-bot" in ics
    assert "DTSTART:20270115T180000Z" in ics
    assert "DTEND:20270115T193000Z" in ics


def test_ics_multi_contains_all_events():
    events = [make_event(id="First_1"), make_event(id="Second_2", title="Вторая")]
    ics = links.build_ics_multi(events).decode("utf-8")
    assert ics.count("BEGIN:VEVENT") == 2
    assert "UID:First_1@event-reminder-bot" in ics
    assert "UID:Second_2@event-reminder-bot" in ics
    for line in ics.split("\r\n"):
        assert len(line.encode("utf-8")) <= 75


def test_ics_multi_empty():
    ics = links.build_ics_multi([]).decode("utf-8")
    assert "BEGIN:VCALENDAR" in ics
    assert "BEGIN:VEVENT" not in ics


def test_google_calendar_url():
    url = links.google_calendar_url(make_event())
    assert url.startswith("https://calendar.google.com/calendar/render?")
    params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    assert params["action"] == ["TEMPLATE"]
    assert params["text"] == ["Встреча команды"]
    assert params["dates"] == ["20270115T180000Z/20270115T193000Z"]
    assert params["location"] == ["Онлайн"]