"""Планирование напоминаний (APScheduler) и автоудаление прошедших событий."""

from __future__ import annotations

import asyncio
import html
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from apscheduler.schedulers.asyncio import AsyncIOScheduler

import config
import db
import links

logger = logging.getLogger(__name__)

# Устанавливается в bot.py при старте; используется для кнопок в напоминаниях.
BOT_USERNAME: str | None = None


class EventScheduler:
    def __init__(self, bot: Bot) -> None:
        self._bot = bot
        self._scheduler = AsyncIOScheduler(timezone=timezone.utc)

    async def start(self) -> None:
        await self.reschedule_all()
        self._scheduler.add_job(
            self.reschedule_all,
            "interval",
            minutes=5,
            id="cleanup",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )
        self._scheduler.start()
        logger.info("Планировщик запущен.")

    def shutdown(self) -> None:
        self._scheduler.shutdown(wait=False)

    # ---------- планирование ----------

    async def reschedule_all(self) -> None:
        """Очистка просроченных событий + восстановление задач для будущих."""
        now_str = db.utcnow_str()
        removed_ids = await db.delete_expired_events(now_str)
        for event_id in removed_ids:
            self._cancel_event_jobs(event_id)
            logger.info("Событие %s просрочено и удалено.", event_id)
        for event in await db.list_future_events(db.utcnow_str()):
            self.schedule_event(event)

    def schedule_event(self, event: dict[str, Any]) -> None:
        """Ставит задачи напоминаний и «событие началось»; прошедшие моменты пропускает."""
        starts_utc = db.from_utc_str(event["starts_at_utc"])
        now = datetime.now(timezone.utc)
        for offset in config.REMINDER_OFFSETS_MIN:
            fire_at = starts_utc - timedelta(minutes=offset)
            if fire_at <= now:
                continue  # до события осталось меньше offset минут — не актуально
            self._scheduler.add_job(
                self.send_reminders,
                "date",
                run_date=fire_at,
                args=[event["id"], offset],
                id=f"rem:{event['id']}:{offset}",
                replace_existing=True,
            )
        if starts_utc > now:
            self._scheduler.add_job(
                self.notify_event_started,
                "date",
                run_date=starts_utc,
                args=[event["id"]],
                id=f"start:{event['id']}",
                replace_existing=True,
            )

    def cancel_event(self, event_id: str) -> None:
        """Публичная отмена всех запланированных задач события."""
        self._cancel_event_jobs(event_id)

    def _cancel_event_jobs(self, event_id: str) -> None:
        for job in self._scheduler.get_jobs():
            if job.id == f"start:{event_id}" or job.id.startswith(f"rem:{event_id}:"):
                job.remove()

    # ---------- рассылка ----------

    async def send_reminders(self, event_id: str, offset_minutes: int) -> None:
        event = await db.get_event(event_id)
        if event is None:
            return
        starts_utc = db.from_utc_str(event["starts_at_utc"])
        text = self._reminder_text(event, offset_minutes, starts_utc)
        markup = self._reminder_markup(event_id)

        for user_id in await db.get_subscribers(event_id):
            await self._send_with_retry(event_id, user_id, text, markup)
            await asyncio.sleep(0.05)  # не упираться в глобальный лимит отправки

    async def _send_with_retry(
        self,
        event_id: str,
        user_id: int,
        text: str,
        markup: InlineKeyboardMarkup | None,
    ) -> None:
        """Отправка с одной повторной попыткой при 429 (TelegramRetryAfter)."""
        for attempt in range(2):
            try:
                await self._bot.send_message(user_id, text, reply_markup=markup)
                return
            except TelegramRetryAfter as e:
                if attempt == 0:
                    await asyncio.sleep(min(e.retry_after, 15))
                    continue
                logger.warning("429 не отпустил: напоминание %s пользователю %s пропущено.", event_id, user_id)
            except (TelegramForbiddenError, TelegramBadRequest):
                # Пользователь заблокировал бота / чат недоступен — чистим подписку.
                await db.unsubscribe(event_id, user_id)
                logger.info("Подписка %s/%s удалена из-за ошибки доставки.", event_id, user_id)
                return
            except Exception:
                logger.exception("Не удалось отправить напоминание пользователю %s.", user_id)
                return

    def _reminder_text(self, event: dict[str, Any], offset_minutes: int, starts_utc: datetime) -> str:
        tz = db.event_tz(event)
        starts_local = starts_utc.astimezone(tz)
        lines = [
            f"⏰ Напоминание: начнётся через {offset_minutes} мин.",
            "",
            f"📌 {html.escape(event['title'])}",
            f"🕒 {starts_local:%d.%m.%Y %H:%M} ({tz.key})",
        ]
        if event["location"]:
            lines.append(f"📍 {html.escape(event['location'])}")
        if offset_minutes >= 60 and event["description"]:
            lines.append(f"📝 {html.escape(event['description'])}")
        return "\n".join(lines)

    async def notify_event_started(self, event_id: str) -> None:
        """В момент начала события пишет подписчикам (название вместо слова «событие»)."""
        event = await db.get_event(event_id)
        if event is None:
            return
        text = f"🎉 <b>{html.escape(event['title'])}</b> — начинается прямо сейчас!"
        for user_id in await db.get_subscribers(event_id):
            await self._send_with_retry(event_id, user_id, text, None)
            await asyncio.sleep(0.05)  # не упираться в глобальный лимит отправки

    def _reminder_markup(self, event_id: str) -> InlineKeyboardMarkup | None:
        if not BOT_USERNAME:
            return None
        url = f"https://t.me/{BOT_USERNAME}?start=cal_{event_id}"
        return InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="📅 Добавить в календарь", url=url)]]
        )