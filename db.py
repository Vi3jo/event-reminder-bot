"""SQLite-хранилище: события и подписки (aiosqlite)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

import aiosqlite

from config import DB_PATH

_SCHEME = "%Y-%m-%d %H:%M:%S"

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS events (
    id              TEXT PRIMARY KEY,
    title           TEXT NOT NULL,
    description     TEXT NOT NULL,
    location        TEXT NOT NULL,
    starts_at_utc   TEXT NOT NULL,
    ends_at_utc     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS subscriptions (
    event_id    TEXT NOT NULL,
    user_id     INTEGER NOT NULL,
    PRIMARY KEY (event_id, user_id),
    FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE
);
"""


# ---------- преобразование времени ----------

def utcnow_str() -> str:
    """Текущее время в UTC строкой, совместимой со строками в БД."""
    return datetime.now(timezone.utc).strftime(_SCHEME)


def to_utc_str(dt: datetime) -> str:
    """Локальное/UTC-datetime -> строка UTC для БД (лексикографически сравнима)."""
    return dt.astimezone(timezone.utc).strftime(_SCHEME)


def from_utc_str(value: str) -> datetime:
    """Строка из БД -> aware datetime в UTC."""
    return datetime.strptime(value, _SCHEME).replace(tzinfo=timezone.utc)


# ---------- подключение ----------

@asynccontextmanager
async def _connect():
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA foreign_keys = ON")
        yield conn


async def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    async with _connect() as conn:
        await conn.executescript(SCHEMA)
        await conn.commit()


# ---------- события ----------

async def create_event(event: dict[str, Any]) -> None:
    async with _connect() as conn:
        await conn.execute(
            "INSERT INTO events (id, title, description, location, starts_at_utc, ends_at_utc)"
            " VALUES (:id, :title, :description, :location, :starts_at_utc, :ends_at_utc)",
            event,
        )
        await conn.commit()


async def get_event(event_id: str) -> dict[str, Any] | None:
    async with _connect() as conn:
        cur = await conn.execute("SELECT * FROM events WHERE id = ?", (event_id,))
        row = await cur.fetchone()
        return dict(row) if row else None


async def event_id_exists(event_id: str) -> bool:
    async with _connect() as conn:
        cur = await conn.execute("SELECT 1 FROM events WHERE id = ?", (event_id,))
        return await cur.fetchone() is not None


async def list_future_events(now_str: str) -> list[dict[str, Any]]:
    async with _connect() as conn:
        cur = await conn.execute(
            "SELECT * FROM events WHERE starts_at_utc > ? ORDER BY starts_at_utc",
            (now_str,),
        )
        return [dict(row) for row in await cur.fetchall()]


async def list_upcoming_events_with_counts(now_str: str) -> list[dict[str, Any]]:
    """Будущие события с числом подписавшихся (поле fields e.* + subscribers)."""
    async with _connect() as conn:
        cur = await conn.execute(
            "SELECT e.*, COUNT(s.user_id) AS subscribers"
            " FROM events e"
            " LEFT JOIN subscriptions s ON s.event_id = e.id"
            " WHERE e.starts_at_utc > ?"
            " GROUP BY e.id"
            " ORDER BY e.starts_at_utc",
            (now_str,),
        )
        return [dict(row) for row in await cur.fetchall()]


async def delete_expired_events(now_str: str) -> list[str]:
    """Удаляет все просроченные события; возвращает их id."""
    async with _connect() as conn:
        cur = await conn.execute(
            "SELECT id FROM events WHERE starts_at_utc <= ? OR ends_at_utc <= ?",
            (now_str, now_str),
        )
        expired_ids = [row[0] for row in await cur.fetchall()]
        if expired_ids:
            await conn.executemany(
                "DELETE FROM events WHERE id = ?", [(eid,) for eid in expired_ids]
            )
        await conn.commit()
        return expired_ids


async def delete_event(event_id: str) -> None:
    async with _connect() as conn:
        await conn.execute("DELETE FROM events WHERE id = ?", (event_id,))
        await conn.commit()


# ---------- подписки ----------

async def subscribe(event_id: str, user_id: int) -> bool:
    """Идемпотентная подписка. True — если это новая запись."""
    async with _connect() as conn:
        cur = await conn.execute(
            "INSERT OR IGNORE INTO subscriptions (event_id, user_id) VALUES (?, ?)",
            (event_id, user_id),
        )
        await conn.commit()
        return cur.rowcount > 0


async def unsubscribe(event_id: str, user_id: int) -> bool:
    """True — если запись существовала и была удалена."""
    async with _connect() as conn:
        cur = await conn.execute(
            "DELETE FROM subscriptions WHERE event_id = ? AND user_id = ?",
            (event_id, user_id),
        )
        await conn.commit()
        return cur.rowcount > 0


async def get_user_subscriptions(user_id: int) -> list[dict[str, Any]]:
    """Будущие события, на которые пользователь подписан (от ближайших к далёким)."""
    async with _connect() as conn:
        cur = await conn.execute(
            "SELECT e.* FROM events e"
            " JOIN subscriptions s ON s.event_id = e.id"
            " WHERE s.user_id = ?"
            " ORDER BY e.starts_at_utc",
            (user_id,),
        )
        return [dict(row) for row in await cur.fetchall()]


async def get_subscribers(event_id: str) -> list[int]:
    async with _connect() as conn:
        cur = await conn.execute(
            "SELECT user_id FROM subscriptions WHERE event_id = ?", (event_id,)
        )
        return [row[0] for row in await cur.fetchall()]