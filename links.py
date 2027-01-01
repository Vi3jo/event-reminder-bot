"""Генерация event_id, deep links, Google Calendar URL и .ics."""

from __future__ import annotations

import secrets
import urllib.parse
from datetime import datetime, timezone
from typing import Any

import db

EVENT_ID_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
EVENT_ID_MAX_LEN = 16  # payload deep link укладывается в лимит 64 символа


async def new_event_id(length: int = 10) -> str:
    """Короткий уникальный id из [A-Za-z0-9_-] (не более 16 символов)."""
    length = min(length, EVENT_ID_MAX_LEN)
    while True:
        event_id = "".join(secrets.choice(EVENT_ID_ALPHABET) for _ in range(length))
        if not await db.event_id_exists(event_id):
            return event_id


def _fmt_utc(dt: datetime) -> str:
    """YYYYMMDDTHHMMSSZ."""
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def google_calendar_url(event: dict[str, Any]) -> str:
    """Прямая ссылка на Google Календарь (веб-форма TEMPLATE)."""
    starts = db.from_utc_str(event["starts_at_utc"])
    ends = db.from_utc_str(event["ends_at_utc"])
    params: dict[str, str] = {
        "action": "TEMPLATE",
        "text": event["title"],
        "dates": f"{_fmt_utc(starts)}/{_fmt_utc(ends)}",
    }
    if event.get("description"):
        params["details"] = event["description"]
    if event.get("location"):
        params["location"] = event["location"]
    return "https://calendar.google.com/calendar/render?" + urllib.parse.urlencode(params)


def _fold_line(line: str, limit: int = 75) -> str:
    """Фолдинг длинных строк по RFC 5545: продолжения начинаются с пробела.

    Режем по октетам UTF-8, не разрывая символы; первая строка — до 75 октетов,
    каждая следующая — пробел + до 74 октетов контента.
    """
    if len(line.encode("utf-8")) <= limit:
        return line
    chunks: list[bytes] = []
    current = bytearray()
    for char in line:
        chunk = char.encode("utf-8")
        capacity = limit if not chunks else limit - 1  # у продолжений — ведущий пробел
        if len(current) + len(chunk) > capacity:
            chunks.append(bytes(current))
            current = bytearray(b" ")
            current += chunk
        else:
            current += chunk
    chunks.append(bytes(current))
    return b"\r\n".join(chunks).decode("utf-8")


def _ics_escape(value: str) -> str:
    """Экранирование по RFC 5545: \\ ; , и переводы строк."""
    return (
        value.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\n", "\\n")
    )


def _vevent_lines(event: dict[str, Any]) -> list[str]:
    """Строки одного VEVENT (с VALARM за 30 минут) — без обёртки VCALENDAR."""
    starts = db.from_utc_str(event["starts_at_utc"])
    ends = db.from_utc_str(event["ends_at_utc"])
    now = datetime.now(timezone.utc)
    alarm_text = f"Напоминание: {event['title']}"
    return [
        "BEGIN:VEVENT",
        f"UID:{event['id']}@event-reminder-bot",
        f"DTSTAMP:{_fmt_utc(now)}",
        f"DTSTART:{_fmt_utc(starts)}",
        f"DTEND:{_fmt_utc(ends)}",
        f"SUMMARY:{_ics_escape(event['title'])}",
        f"DESCRIPTION:{_ics_escape(event['description'])}",
        f"LOCATION:{_ics_escape(event['location'])}",
        "BEGIN:VALARM",
        "ACTION:DISPLAY",
        "TRIGGER:-PT30M",
        f"DESCRIPTION:{_ics_escape(alarm_text)}",
        "END:VALARM",
        "END:VEVENT",
    ]


def _wrap_vcalendar(inner_lines: list[str]) -> bytes:
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//event-reminder-bot//aiogram//RU",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        *inner_lines,
        "END:VCALENDAR",
    ]
    folded = (_fold_line(line) for line in lines)
    return ("\r\n".join(folded) + "\r\n").encode("utf-8")


def build_ics(event: dict[str, Any]) -> bytes:
    """Валидный .ics (VCALENDAR/VEVENT + VALARM -PT30M), строки CRLF, UTF-8."""
    return _wrap_vcalendar(_vevent_lines(event))


def build_ics_multi(events: list[dict[str, Any]]) -> bytes:
    """Один .ics со всеми событиями пользователя (для «скачать всё»)."""
    inner: list[str] = []
    for event in events:
        inner.extend(_vevent_lines(event))
    return _wrap_vcalendar(inner)