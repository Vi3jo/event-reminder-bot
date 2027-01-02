"""SQLite-хранилище: события и подписки (aiosqlite).

Безопасность (hardening):
• все запросы — только со статическим текстом SQL и плейсхолдерами «?"/«:имя»
  (никакой конкатенации пользовательских строк в SQL — защита от SQL-инъекций);
• event_id и user_id дополнительно валидируются в Python до обращения к БД;
• схема содержит CHECK-ограничения (применяются к новым базам);
• на файл базы выставляются минимальные права доступа (0600, где возможно);
• busy_timeout защищает от «database is locked» при конкурентных обращениях.
"""

from __future__ import annotations

import os
import re
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import aiosqlite

from config import DB_PATH, DEFAULT_TZ

_SCHEME = "%Y-%m-%d %H:%M:%S"

# Эталон допустимого event_id — тот же, что при генерации в links.py.
_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,16}$")


def event_tz(event: dict[str, Any]):
    """Часовой пояс события: собственный, если задан при создании, иначе дефолтный."""
    name = (event.get("tz") or "").strip()
    if name:
        try:
            return ZoneInfo(name)
        except (KeyError, ValueError):  # неизвестная/неустановленная таймзона — фолбэк
            pass
    return DEFAULT_TZ


def _validate_event_id(event_id: Any) -> str:
    """Жёсткая проверка event_id: только [A-Za-z0-9_-], длина 1..16."""
    if not isinstance(event_id, str) or not _EVENT_ID_RE.fullmatch(event_id):
        raise ValueError(f"Некорректный event_id: {event_id!r}")
    return event_id


def _validate_user_id(user_id: Any) -> int:
    """user_id — положительное целое число (Telegram ID)."""
    if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id <= 0:
        raise ValueError(f"Некорректный user_id: {user_id!r}")
    return user_id


SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS events (
    id              TEXT PRIMARY KEY
                    CHECK (length(id) BETWEEN 1 AND 16
                           AND id NOT GLOB '*[^A-Za-z0-9_-]*'),
    title           TEXT NOT NULL CHECK (length(title) <= 200),
    description     TEXT NOT NULL CHECK (length(description) <= 2000),
    location        TEXT NOT NULL CHECK (length(location) <= 500),
    starts_at_utc   TEXT NOT NULL,
    ends_at_utc     TEXT NOT NULL CHECK (ends_at_utc > starts_at_utc),
    tz              TEXT NOT NULL DEFAULT '',
    owner_id        INTEGER
);

CREATE TABLE IF NOT EXISTS organizers (
    user_id     INTEGER PRIMARY KEY CHECK (user_id > 0),
    created_at  TEXT NOT NULL
);

-- Одноразовые коды-приглашения: организатор выдаёт код через /invite,
-- новый организатор гасит его командой /register <код>. Строка удаляется
-- при использовании, срок жизни проверяется по expires_at (UTC).
CREATE TABLE IF NOT EXISTS invites (
    code        TEXT PRIMARY KEY
                CHECK (length(code) BETWEEN 6 AND 32),
    created_by  INTEGER NOT NULL,
    created_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS subscriptions (
    event_id    TEXT NOT NULL
                CHECK (length(event_id) BETWEEN 1 AND 16),
    user_id     INTEGER NOT NULL CHECK (user_id > 0),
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
        await conn.execute("PRAGMA busy_timeout = 5000")
        await conn.execute("PRAGMA journal_mode = WAL")  # чтение без блокировки записи
        yield conn


async def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    async with _connect() as conn:
        await conn.executescript(SCHEMA)
        # Базы, созданные при единственном организаторе: индекс-ограничитель
        # больше не нужен — организаторов может быть несколько.
        await conn.execute("DROP INDEX IF EXISTS organizers_single")
        # Старые базы: колонка owner_id добавляется, если её ещё нет
        # (события без владельца затем назначаются организатору при регистрации).
        cur = await conn.execute("PRAGMA table_info(events)")
        columns = {row[1] for row in await cur.fetchall()}
        if "owner_id" not in columns:
            await conn.execute("ALTER TABLE events ADD COLUMN owner_id INTEGER")
        await conn.commit()
    # Файл базы доступен только владельцу процесса (best-effort на POSIX;
    # на Windows ntfs-права не меняются — это не ошибка).
    try:
        os.chmod(DB_PATH, 0o600)
    except OSError:
        pass


# ---------- события ----------

async def create_event(event: dict[str, Any]) -> None:
    _validate_event_id(event["id"])
    async with _connect() as conn:
        await conn.execute(
            "INSERT INTO events (id, title, description, location, starts_at_utc,"
            " ends_at_utc, tz, owner_id)"
            " VALUES (:id, :title, :description, :location, :starts_at_utc,"
            " :ends_at_utc, :tz, :owner_id)",
            event,
        )
        await conn.commit()


async def update_event(event_id: str, event: dict[str, Any]) -> None:
    """Обновляет содержимое события; перепланирование напоминаний — на вызывающей стороне."""
    _validate_event_id(event_id)
    async with _connect() as conn:
        await conn.execute(
            "UPDATE events SET title = :title, description = :description,"
            " location = :location, starts_at_utc = :starts_at_utc,"
            " ends_at_utc = :ends_at_utc, tz = :tz"
            " WHERE id = :id",
            {**event, "id": event_id},
        )
        await conn.commit()


async def get_event(event_id: str) -> dict[str, Any] | None:
    _validate_event_id(event_id)
    async with _connect() as conn:
        cur = await conn.execute("SELECT * FROM events WHERE id = ?", (event_id,))
        row = await cur.fetchone()
        return dict(row) if row else None


async def event_id_exists(event_id: str) -> bool:
    _validate_event_id(event_id)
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


async def list_upcoming_events_with_counts(
    now_str: str, owner_id: int | None = None
) -> list[dict[str, Any]]:
    """Будущие события с числом подписавшихся (поле fields e.* + subscribers).

    owner_id — показывать только события организатора (админ-панель);
    None — все события (служебные цели; пользовательским обработчикам так нельзя).
    """
    query = (
        "SELECT e.*, COUNT(s.user_id) AS subscribers"
        " FROM events e"
        " LEFT JOIN subscriptions s ON s.event_id = e.id"
        " WHERE e.starts_at_utc > ?"
    )
    params: list[Any] = [now_str]
    if owner_id is not None:
        query += " AND e.owner_id = ?"
        params.append(owner_id)
    query += " GROUP BY e.id ORDER BY e.starts_at_utc"
    async with _connect() as conn:
        cur = await conn.execute(query, params)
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
    _validate_event_id(event_id)
    async with _connect() as conn:
        await conn.execute("DELETE FROM events WHERE id = ?", (event_id,))
        await conn.commit()


# ---------- подписки ----------

async def subscribe(event_id: str, user_id: int) -> bool:
    """Идемпотентная подписка. True — если это новая запись."""
    _validate_event_id(event_id)
    _validate_user_id(user_id)
    async with _connect() as conn:
        cur = await conn.execute(
            "INSERT OR IGNORE INTO subscriptions (event_id, user_id) VALUES (?, ?)",
            (event_id, user_id),
        )
        await conn.commit()
        return cur.rowcount > 0


async def unsubscribe(event_id: str, user_id: int) -> bool:
    """True — если запись существовала и была удалена."""
    _validate_event_id(event_id)
    _validate_user_id(user_id)
    async with _connect() as conn:
        cur = await conn.execute(
            "DELETE FROM subscriptions WHERE event_id = ? AND user_id = ?",
            (event_id, user_id),
        )
        await conn.commit()
        return cur.rowcount > 0


async def get_user_subscriptions(user_id: int) -> list[dict[str, Any]]:
    """Будущие события, на которые пользователь подписан (от ближайших к далёким)."""
    _validate_user_id(user_id)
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
    _validate_event_id(event_id)
    async with _connect() as conn:
        cur = await conn.execute(
            "SELECT user_id FROM subscriptions WHERE event_id = ?", (event_id,)
        )
        return [row[0] for row in await cur.fetchall()]


# ---------- организаторы ----------

async def list_organizers() -> list[int]:
    """Telegram ID всех организаторов (в порядке регистрации)."""
    async with _connect() as conn:
        cur = await conn.execute("SELECT user_id FROM organizers ORDER BY rowid")
        return [int(row[0]) for row in await cur.fetchall()]


async def get_organizer_id() -> int | None:
    """Первый зарегистрированный организатор или None (для первичной регистрации)."""
    organizers = await list_organizers()
    return organizers[0] if organizers else None


async def add_organizer(user_id: int) -> bool:
    """Добавляет организатора. False — если он уже организатор."""
    _validate_user_id(user_id)
    async with _connect() as conn:
        try:
            await conn.execute(
                "INSERT INTO organizers (user_id, created_at) VALUES (?, ?)",
                (user_id, utcnow_str()),
            )
            await conn.commit()
        except sqlite3.IntegrityError:
            # Уже зарегистрирован (или гонка двух /register подряд).
            return False
        return True


async def claim_unowned_events(owner_id: int) -> int:
    """Назначает организатору события без владельца (базы со старой схемы)."""
    _validate_user_id(owner_id)
    async with _connect() as conn:
        cur = await conn.execute(
            "UPDATE events SET owner_id = ? WHERE owner_id IS NULL", (owner_id,)
        )
        await conn.commit()
        return cur.rowcount


async def list_organizer_details() -> list[dict[str, Any]]:
    """Организаторы с датой регистрации, первые зарегистрированные первыми."""
    async with _connect() as conn:
        cur = await conn.execute(
            "SELECT user_id, created_at FROM organizers ORDER BY rowid"
        )
        return [dict(row) for row in await cur.fetchall()]


async def remove_organizer(user_id: int) -> bool:
    """Удаляет организатора. владельца-первопроходца не трогает.

    False — если организатора нет или это первый (владелец): его удаление
    лишило бы бота единственного пути восстановления управления.
    """
    _validate_user_id(user_id)
    async with _connect() as conn:
        cur = await conn.execute(
            "SELECT user_id FROM organizers ORDER BY rowid LIMIT 1"
        )
        first = await cur.fetchone()
        if first is None or int(first[0]) == user_id:
            return False
        cur = await conn.execute("DELETE FROM organizers WHERE user_id = ?", (user_id,))
        await conn.commit()
        return cur.rowcount == 1


# ---------- приглашения ----------

async def create_invite(code: str, created_by: int, expires_at: str) -> None:
    """Сохраняет одноразовый код-приглашение; заодно чистит истёкшие."""
    _validate_user_id(created_by)
    async with _connect() as conn:
        await conn.execute("DELETE FROM invites WHERE expires_at <= ?", (utcnow_str(),))
        await conn.execute(
            "INSERT INTO invites (code, created_by, created_at, expires_at)"
            " VALUES (?, ?, ?, ?)",
            (code, created_by, utcnow_str(), expires_at),
        )
        await conn.commit()


async def get_invite(code: str) -> dict[str, Any] | None:
    async with _connect() as conn:
        cur = await conn.execute(
            "SELECT code, created_by, created_at, expires_at FROM invites WHERE code = ?",
            (code,),
        )
        row = await cur.fetchone()
        return dict(row) if row else None


async def consume_invite(code: str) -> bool:
    """Гасит код, только если он ещё не истёк. True — приглашение было активным.

    Удаление с проверкой срока одним запросом: две одновременные регистрации
    по одному коду оставят организатором только одного (второй DELETE
    получит rowcount = 0).
    """
    async with _connect() as conn:
        cur = await conn.execute(
            "DELETE FROM invites WHERE code = ? AND expires_at > ?",
            (code, utcnow_str()),
        )
        await conn.commit()
        return cur.rowcount == 1


async def list_invites() -> list[dict[str, Any]]:
    """Активные (неистёкшие) приглашения; истёкшие удаляются."""
    async with _connect() as conn:
        await conn.execute("DELETE FROM invites WHERE expires_at <= ?", (utcnow_str(),))
        await conn.commit()
        cur = await conn.execute(
            "SELECT code, created_by, created_at, expires_at FROM invites"
            " ORDER BY created_at",
        )
        return [dict(row) for row in await cur.fetchall()]


async def revoke_invite(code: str) -> bool:
    """Отзывает приглашение. True — если код существовал."""
    async with _connect() as conn:
        cur = await conn.execute("DELETE FROM invites WHERE code = ?", (code,))
        await conn.commit()
        return cur.rowcount == 1