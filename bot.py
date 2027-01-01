"""Точка входа: aiogram 3, обработчики /start, создание событий админом."""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

import config
import db
import links
import scheduler as scheduler_module
from scheduler import EventScheduler

logger = logging.getLogger(__name__)
router = Router()

BOT_USERNAME: str = ""
EVENT_SCHEDULER: EventScheduler | None = None

_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,16}$")

# Лимиты длины полей — синхронизированы с CHECK-ограничениями схемы в db.py.
TITLE_MAX_LEN = 200
DESCRIPTION_MAX_LEN = 2000
LOCATION_MAX_LEN = 500


def _too_long_fields(title: str, description: str, location: str) -> list[str]:
    """Имена полей, превышающие лимиты схемы (для понятной подсказки админу)."""
    return [
        name
        for name, value, limit in (
            ("Название", title, TITLE_MAX_LEN),
            ("Описание", description, DESCRIPTION_MAX_LEN),
            ("Локация", location, LOCATION_MAX_LEN),
        )
        if len(value) > limit
    ]

MY_MENU_TEXT = "📋 Мои напоминания"
EVENTS_MENU_TEXT = "📅 События"

# Ссылка на репозиторий задаётся в .env (REPO_URL), чтобы не править код при публикации.
REPO_URL = config.REPO_URL

PRIVACY_TEXT = (
    "🔒 <b>Политика обработки данных</b>\n\n"
    "<b>Что мы храним:</b>\n"
    "• факт вашей подписки: связку «событие ↔ ваш Telegram ID»;\n"
    "• параметры события (название, описание, локация, дата и время), "
    "которые вы видите в афише.\n\n"
    "<b>Чего мы НЕ храним:</b>\n"
    "• ваши переписки с ботом, контакты, геолокацию, файлы;\n"
    "• список подписчиков не показывается никому, даже администраторам — "
    "только общее количество.\n\n"
    "<b>Срок хранения:</b>\n"
    "• данные хранятся <u>только до начала события</u>: сразу после этого событие "
    "и все подписки на него удаляются из базы автоматически (каскадно);\n"
    "• отписавшийся пользователь удаляется из базы немедленно.\n\n"
    "<b>Передача третьим лицам:</b>\n"
    "• данные не передаются и не продаются; бот работает на обычном SQLite "
    "и не использует сторонние аналитические сервисы.\n\n"
    "Вопросы по данных — обратитесь владельцу бота."
)

_EVENT_ATTEMPT_RE = re.compile(r"\d{4}-\d{2}-\d{2}|\d{2}\.\d{2}\.\d{4}|[|]")


def _user_menu_keyboard(is_admin: bool = False) -> ReplyKeyboardMarkup:
    rows = [[KeyboardButton(text=MY_MENU_TEXT)]]
    if is_admin:
        rows.append([KeyboardButton(text=EVENTS_MENU_TEXT)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)

_TEMPLATE_HINT = (
    "Не смог распознать формат. Ожидаемый шаблон:\n"
    "<code>ГГГГ-ММ-ДД ЧЧ:ММ | длительность_мин | Название | Описание | Локация</code>\n"
    "Например:\n"
    "<code>2027-01-15 19:00 | 90 | Разбор проекта | Обсуждаем архитектуру | Онлайн</code>\n"
    "Дата/время и название обязательны (время в {tz}). "
    "Длительность по умолчанию 60 мин, описание и локация необязательны. "
    "Повторите сообщение."
)


@dataclass
class ParsedEvent:
    event_id: str
    title: str
    description: str
    location: str
    starts_local: datetime
    ends_local: datetime
    starts_utc: datetime
    ends_utc: datetime
    duration_min: int

    def as_db_row(self) -> dict:
        return {
            "id": self.event_id,
            "title": self.title,
            "description": self.description,
            "location": self.location,
            "starts_at_utc": db.to_utc_str(self.starts_utc),
            "ends_at_utc": db.to_utc_str(self.ends_utc),
        }


def parse_event_text(text: str) -> ParsedEvent:
    """Разбор 'дата время | длительность | название | описание | локация'.

    Бросает ValueError, если формат не распознан.
    """
    parts = [p.strip() for p in text.split("|")]
    parts = [p for p in parts if p] or parts
    if not parts or not parts[0]:
        raise ValueError("no parts")

    starts_local: datetime | None = None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            starts_local = datetime.strptime(parts[0], fmt)
            break
        except ValueError:
            continue
    if starts_local is None:
        raise ValueError("bad date")

    rest = parts[1:]
    duration_min = 60
    if rest and re.fullmatch(r"\d{1,4}", rest[0]):
        duration_min = int(rest[0])
        rest = rest[1:]
        if duration_min <= 0:
            raise ValueError("bad duration")

    if not rest or not rest[0]:
        raise ValueError("no title")

    title = rest[0]
    description = rest[1] if len(rest) > 1 else ""
    location = rest[2] if len(rest) > 2 else ""

    starts_local = starts_local.replace(tzinfo=config.DEFAULT_TZ)
    starts_utc = starts_local.astimezone(timezone.utc)
    ends_utc = starts_utc + timedelta(minutes=duration_min)
    return ParsedEvent(
        event_id="",  # будет заполнен в обработчике
        title=title,
        description=description,
        location=location,
        starts_local=starts_local,
        ends_local=starts_local + timedelta(minutes=duration_min),
        starts_utc=starts_utc,
        ends_utc=ends_utc,
        duration_min=duration_min,
    )


# ---------- админ: создание события ----------

async def handle_admin_text(message: Message) -> None:
    if message.from_user is None or message.from_user.id not in config.ADMIN_IDS:
        return
    try:
        parsed = parse_event_text(message.text or "")
    except ValueError:
        await message.answer(_TEMPLATE_HINT.format(tz=config.DEFAULT_TZ.key))
        return

    if parsed.starts_utc <= datetime.now(timezone.utc):
        await message.answer("⏰ Начало события уже прошло — укажите будущие дату и время.")
        return

    too_long = _too_long_fields(parsed.title, parsed.description, parsed.location)
    if too_long:
        await message.answer(
            f"Слишком длинные поля: {', '.join(too_long)}. "
            f"Лимиты: название — {TITLE_MAX_LEN}, описание — {DESCRIPTION_MAX_LEN}, "
            f"локация — {LOCATION_MAX_LEN} символов."
        )
        return

    parsed.event_id = await links.new_event_id()
    try:
        await db.create_event(parsed.as_db_row())
    except Exception:
        logger.exception("Не удалось сохранить событие.")
        await message.answer("Не смог сохранить событие — подробности в логах бота.")
        return
    if EVENT_SCHEDULER is not None:
        EVENT_SCHEDULER.schedule_event(parsed.as_db_row())
    logger.info("Создано событие %s: %s", parsed.event_id, parsed.title)

    ev_link = f"https://t.me/{BOT_USERNAME}?start=ev_{parsed.event_id}"
    cal_link = f"https://t.me/{BOT_USERNAME}?start=cal_{parsed.event_id}"
    gcal_link = links.google_calendar_url(parsed.as_db_row())

    lines = [
        "✅ <b>Событие создано</b>",
        "",
        f"📌 <b>{html.escape(parsed.title)}</b>",
        f"🕒 Начало: {parsed.starts_local:%d.%m.%Y %H:%M} ({html.escape(config.DEFAULT_TZ.key)})"
        f" — {parsed.starts_utc:%d.%m.%Y %H:%M} UTC",
        f"⏳ Окончание: {parsed.ends_local:%d.%m.%Y %H:%M} ({html.escape(config.DEFAULT_TZ.key)})"
        f" — {parsed.ends_utc:%d.%m.%Y %H:%M} UTC",
        f"⏱ Длительность: {parsed.duration_min} мин",
    ]
    if parsed.description:
        lines.append(f"📝 {html.escape(parsed.description)}")
    if parsed.location:
        lines.append(f"📍 {html.escape(parsed.location)}")
    post_md = (
        f"[🔔 Напомнить в Telegram]({ev_link}) · "
        f"[📅 Добавить в календарь]({cal_link})"
    )
    lines += [
        "",
        "Напомнить в Telegram:",
        f"<code>{ev_link}</code>",
        "",
        "Добавить в календарь:",
        f"<code>{cal_link}</code>",
        "",
        "Готовая строка для поста (Markdown — вставьте в бота публикации):",
        f"<code>{post_md}</code>",
        "",
        f'<a href="{html.escape(gcal_link, quote=True)}">Открыть в Google Календаре</a>',
    ]
    await message.answer("\n".join(lines), parse_mode=ParseMode.HTML, disable_web_page_preview=True)


# ---------- /start ----------

@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    payload = (message.text or "").split(maxsplit=1)
    token = payload[1].strip() if len(payload) == 2 else ""

    if token.startswith("ev_"):
        await handle_ev_start(message, token[3:])
    elif token.startswith("cal_"):
        await handle_cal_start(message, token[4:])
    else:
        is_admin = message.from_user is not None and message.from_user.id in config.ADMIN_IDS
        await message.answer(
            "👋 Привет! Этот бот создаёт ссылки-приглашения на события и напоминает подписчикам.\n\n"
            "Ссылки вида <code>ev_...</code> и <code>cal_...</code> выдаёт администратор.\n\n"
            f"Кнопка «{MY_MENU_TEXT}» или команда /my покажет, на какие события вы подписаны.\n"
            "🔒 Как мы обрабатываем данные — /privacy.",
            reply_markup=_user_menu_keyboard(is_admin),
        )


async def handle_ev_start(message: Message, event_id: str) -> None:
    if message.from_user is None:
        return
    if not _EVENT_ID_RE.fullmatch(event_id):
        await message.answer("Ссылка недействительна.")
        return
    event = await db.get_event(event_id)
    if event is None or db.from_utc_str(event["starts_at_utc"]) <= datetime.now(timezone.utc):
        await message.answer("😕 Событие не найдено или уже началось.")
        return

    is_new = await db.subscribe(event_id, message.from_user.id)
    starts_local = db.from_utc_str(event["starts_at_utc"]).astimezone(config.DEFAULT_TZ)
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Отменить напоминание", callback_data=f"unsub:{event_id}")]
        ]
    )
    text = (
        f"✅ Вы подписаны на напоминание о событии\n\n"
        f"📌 <b>{html.escape(event['title'])}</b>\n"
        f"🕒 {starts_local:%d.%m.%Y %H:%M} ({html.escape(config.DEFAULT_TZ.key)})\n"
        f"Мы напишем за 60 и за 15 минут до начала.\n\n"
        f"🔒 Ваш ID хранится только до начала события и затем удаляется. "
        f"Подробнее — /privacy."
    )
    if not is_new:
        text = "ℹ️ Вы уже подписаны на это событие."
    await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)


async def handle_cal_start(message: Message, event_id: str) -> None:
    if not _EVENT_ID_RE.fullmatch(event_id):
        await message.answer("Ссылка недействительна.")
        return
    event = await db.get_event(event_id)
    if event is None or db.from_utc_str(event["ends_at_utc"]) <= datetime.now(timezone.utc):
        await message.answer("😕 Событие не найдено или уже прошло.")
        return

    ics_bytes = links.build_ics(event)
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📅 Открыть в Google Календаре", url=links.google_calendar_url(event))]
        ]
    )
    starts_local = db.from_utc_str(event["starts_at_utc"]).astimezone(config.DEFAULT_TZ)
    await message.answer_document(
        BufferedInputFile(ics_bytes, filename=f"{event_id}.ics"),
        caption=(
            f"📅 <b>{html.escape(event['title'])}</b>\n"
            f"🕒 {starts_local:%d.%m.%Y %H:%M} ({html.escape(config.DEFAULT_TZ.key)})\n"
            "Сохраните файл и откройте его — напоминание за 30 минут будет внутри."
        ),
        parse_mode=ParseMode.HTML,
        reply_markup=keyboard,
    )


# ---------- callback: отписка ----------

@router.callback_query(F.data.startswith("unsub:"))
async def cb_unsubscribe(callback: CallbackQuery) -> None:
    event_id = callback.data.split(":", 1)[1] if callback.data else ""
    if not _EVENT_ID_RE.fullmatch(event_id):
        await callback.answer("Ссылка недействительна.", show_alert=True)
        return
    if callback.from_user:
        removed = await db.unsubscribe(event_id, callback.from_user.id)
    else:
        removed = False
    if callback.message:
        try:
            await callback.message.edit_text("🔕 Напоминание об этом событии отменено." if removed
                                             else "Вы уже не подписаны на это событие.")
        except Exception:
            pass
    await callback.answer()


# ---------- меню: мои напоминания ----------

def _render_my_subscriptions(
    subscriptions: list[dict],
) -> tuple[str, InlineKeyboardMarkup]:
    keyboard_rows: list[list[InlineKeyboardButton]] = []
    if not subscriptions:
        return (
            "У вас пока нет активных напоминаний.\n"
            "Нажмите «➕ Добавить напоминание» и пришлите код события "
            "или ссылку вида <code>ev_...</code>.",
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="➕ Добавить напоминание", callback_data="sub:prompt")]
                ]
            ),
        )

    lines = ["📋 <b>Ваши напоминания</b>", ""]
    for event in subscriptions:
        starts_local = db.from_utc_str(event["starts_at_utc"]).astimezone(config.DEFAULT_TZ)
        lines.append(f"📌 <b>{html.escape(event['title'])}</b>")
        lines.append(f"🕒 {starts_local:%d.%m.%Y %H:%M} ({html.escape(config.DEFAULT_TZ.key)})")
        if event["location"]:
            lines.append(f"📍 {html.escape(event['location'])}")
        lines.append("")
        keyboard_rows.append(
            [InlineKeyboardButton(text=f"🔕 Отменить: {event['title'][:32]}", callback_data=f"del:{event['id']}")]
        )
    keyboard_rows.append(
        [InlineKeyboardButton(text="➕ Добавить напоминание", callback_data="sub:prompt")]
    )
    return "\n".join(lines).rstrip(), InlineKeyboardMarkup(inline_keyboard=keyboard_rows)


async def show_my_subscriptions(target: Message | CallbackQuery) -> None:
    if target.from_user is None:
        return
    subscriptions = await db.get_user_subscriptions(target.from_user.id)
    text, markup = _render_my_subscriptions(subscriptions)
    if isinstance(target, Message):
        await target.answer(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    elif target.message:
        try:
            await target.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except Exception:
            pass


@router.message(Command("my"))
async def cmd_my(message: Message) -> None:
    await show_my_subscriptions(message)


@router.message(Command("privacy"))
async def cmd_privacy(message: Message) -> None:
    await message.answer(PRIVACY_TEXT, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


@router.message(F.text == MY_MENU_TEXT)
async def on_my_menu_button(message: Message) -> None:
    await show_my_subscriptions(message)


@router.callback_query(F.data.startswith("del:"))
async def cb_delete_from_list(callback: CallbackQuery) -> None:
    """Отписка из списка «Мои напоминания» с перерисовкой списка."""
    event_id = callback.data.split(":", 1)[1] if callback.data else ""
    if not _EVENT_ID_RE.fullmatch(event_id):
        await callback.answer("Ссылка недействительна.", show_alert=True)
        return
    if callback.from_user:
        await db.unsubscribe(event_id, callback.from_user.id)
    await show_my_subscriptions(callback)
    await callback.answer("Напоминание отменено.")


@router.callback_query(F.data == "sub:prompt")
async def cb_sub_prompt(callback: CallbackQuery) -> None:
    """«➕ Добавить напоминание»: просим прислать код события или ev_-ссылку."""
    await callback.answer()
    if callback.message:
        await callback.message.answer(
            "Пришлите мне код события (например, <code>AbCd1234_-</code>) "
            "или ссылку вида <code>t.me/...</code> с параметром <code>start=ev_...</code> — "
            "и я подпишу вас на напоминание.",
            parse_mode=ParseMode.HTML,
        )


# ---------- админ: список событий и отмена ----------

def _render_admin_events(
    events: list[dict],
) -> tuple[str, InlineKeyboardMarkup | None]:
    if not events:
        return "📅 <b>Будущих событий нет.</b>\nОтправьте событие в формате шаблона, чтобы создать.", None

    lines = [f"📅 <b>Будущие события ({len(events)})</b>", ""]
    keyboard_rows: list[list[InlineKeyboardButton]] = []
    for index, event in enumerate(events, start=1):
        starts_local = db.from_utc_str(event["starts_at_utc"]).astimezone(config.DEFAULT_TZ)
        lines.append(
            f"{index}. 📌 <b>{html.escape(event['title'])}</b>"
            f"\n    🕒 {starts_local:%d.%m.%Y %H:%M} ({html.escape(config.DEFAULT_TZ.key)})"
            f"\n    👥 Подписались: <b>{event['subscribers']}</b>"
        )
        if event["location"]:
            lines.append(f"    📍 {html.escape(event['location'])}")
        lines.append("")
        keyboard_rows.append(
            [InlineKeyboardButton(
                text=f"❌ Отменить: {event['title'][:24]}",
                callback_data=f"cancel:{event['id']}",
            )]
        )
    return "\n".join(lines).rstrip(), InlineKeyboardMarkup(inline_keyboard=keyboard_rows)


async def show_admin_events(target: Message | CallbackQuery) -> None:
    events = await db.list_upcoming_events_with_counts(db.utcnow_str())
    text, markup = _render_admin_events(events)
    if isinstance(target, Message):
        await target.answer(text, parse_mode=ParseMode.HTML)
    elif target.message:
        try:
            await target.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except Exception:
            pass


def _is_admin(user_id: int | None) -> bool:
    return user_id is not None and user_id in config.ADMIN_IDS


@router.message(Command("events"))
async def cmd_events(message: Message) -> None:
    if message.from_user is None:
        return
    if not _is_admin(message.from_user.id):
        await message.answer("Эта команда доступна только администратору. Ваш ID для владельца: /whoami")
        return
    await show_admin_events(message)


@router.message(F.text == EVENTS_MENU_TEXT)
async def on_events_menu_button(message: Message) -> None:
    if message.from_user is not None and _is_admin(message.from_user.id):
        await show_admin_events(message)


@router.callback_query(F.data.startswith("cancel:"))
async def cb_cancel_prompt(callback: CallbackQuery) -> None:
    """Шаг 1 отмены: показать выбор — уведомлять подписчиков или нет."""
    event_id = callback.data.split(":", 1)[1] if callback.data else ""
    if not _EVENT_ID_RE.fullmatch(event_id) or not _is_admin(callback.from_user.id if callback.from_user else None):
        await callback.answer("Недействительная команда.", show_alert=True)
        return
    event = await db.get_event(event_id)
    if event is None:
        await callback.answer("Событие уже удалено.", show_alert=True)
        await show_admin_events(callback)
        return

    subscribers = await db.get_subscribers(event_id)
    starts_local = db.from_utc_str(event["starts_at_utc"]).astimezone(config.DEFAULT_TZ)
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"📢 Отменить и уведомить ({len(subscribers)})",
                    callback_data=f"cancel_notify:{event_id}",
                )
            ],
            [InlineKeyboardButton(text="🔇 Отменить без уведомления", callback_data=f"cancel_silent:{event_id}")],
            [InlineKeyboardButton(text="← Назад к списку", callback_data="events_list")],
        ]
    )
    if callback.message:
        try:
            await callback.message.edit_text(
                f"❓ <b>Отменить событие?</b>\n\n"
                f"📌 <b>{html.escape(event['title'])}</b>\n"
                f"🕒 {starts_local:%d.%m.%Y %H:%M} ({html.escape(config.DEFAULT_TZ.key)})\n"
                f"👥 Подписчиков на напоминания: <b>{len(subscribers)}</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
            )
        except Exception:
            pass
    await callback.answer()


@router.callback_query(F.data == "events_list")
async def cb_back_to_list(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id if callback.from_user else None):
        await callback.answer("Недействительная команда.", show_alert=True)
        return
    await show_admin_events(callback)
    await callback.answer()


async def _cancel_event(callback: CallbackQuery, event_id: str, notify: bool) -> None:
    if not _EVENT_ID_RE.fullmatch(event_id):
        await callback.answer("Недействительная команда.", show_alert=True)
        return
    if not _is_admin(callback.from_user.id if callback.from_user else None):
        await callback.answer("Недействительная команда.", show_alert=True)
        return
    # Отвечаем сразу: на обработку callback у Telegram ~15 секунд, а рассылка
    # подписчикам может занять дольше.
    await callback.answer("Отменяю событие…")

    event = await db.get_event(event_id)
    if event is None:
        if callback.message:
            try:
                await callback.message.edit_text("🗑 Это событие уже было удалено.")
            except Exception:
                pass
        return

    notified = 0
    if notify:
        subscriber_ids = await db.get_subscribers(event_id)
        starts_local = db.from_utc_str(event["starts_at_utc"]).astimezone(config.DEFAULT_TZ)
        cancel_text = (
            "❌ <b>Событие отменено</b>\n\n"
            f"📌 <b>{html.escape(event['title'])}</b>\n"
            f"🕒 {starts_local:%d.%m.%Y %H:%M} ({html.escape(config.DEFAULT_TZ.key)})\n\n"
            "Извините за неудобства — напоминание больше не придёт."
        )
        for user_id in subscriber_ids:
            try:
                await callback.bot.send_message(user_id, cancel_text, parse_mode=ParseMode.HTML)
                notified += 1
            except Exception:
                # Пользователь заблокировал бота — всё равно удалим строку подписки.
                await db.unsubscribe(event_id, user_id)

    await db.delete_event(event_id)
    if EVENT_SCHEDULER is not None:
        EVENT_SCHEDULER.cancel_event(event_id)

    suffix = f" Подписчиков уведомлено: {notified}." if notify else " Уведомления не отправлялись."
    if callback.message:
        try:
            await callback.message.edit_text(
                f"🗑 Событие «{html.escape(event['title'])}» отменено и удалено.{suffix}",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass


@router.callback_query(F.data.startswith("cancel_notify:"))
async def cb_cancel_with_notify(callback: CallbackQuery) -> None:
    await _cancel_event(callback, callback.data.split(":", 1)[1], notify=True)


@router.callback_query(F.data.startswith("cancel_silent:"))
async def cb_cancel_silent(callback: CallbackQuery) -> None:
    await _cancel_event(callback, callback.data.split(":", 1)[1], notify=False)


# ---------- команды ----------

@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    lines = [
        "Я бот событий и напоминаний.\n",
        "Администраторы отправляют событие в формате:\n"
        "<code>2027-01-15 19:00 | 90 | Разбор проекта | Обсуждаем архитектуру | Онлайн</code>\n",
        "Подписчики получают напоминания за 60 и за 15 минут до начала.",
        "",
        f"📋 {MY_MENU_TEXT} или /my — ваши подписки.\n"
        "🔒 /privacy — политика обработки данных.",
    ]
    if message.from_user is not None and _is_admin(message.from_user.id):
        lines.append(f"📅 {EVENTS_MENU_TEXT} или /events — список событий, счётчик подписчиков и отмена.")
    await message.answer("\n".join(lines))


_EV_LINK_RE = re.compile(r"(?:^|[?&])start=ev_([A-Za-z0-9_-]{1,16})(?![A-Za-z0-9_-])")


def extract_event_code(text: str) -> str | None:
    """Достаёт event_id из ev_-ссылки, строки 'ev_<id>' или голого кода."""
    text = (text or "").strip()
    match = _EV_LINK_RE.search(text)
    if match:
        return match.group(1)
    if text.startswith("ev_"):
        text = text[3:]
    if _EVENT_ID_RE.fullmatch(text):
        return text
    return None


@router.message(F.text & ~F.text.startswith("/"))
async def on_plain_text(message: Message) -> None:
    if message.from_user is None:
        return
    if message.from_user.id in config.ADMIN_IDS:
        await handle_admin_text(message)
    else:
        code = extract_event_code(message.text or "")
        if code:
            await handle_ev_start(message, code)
        elif _EVENT_ATTEMPT_RE.search(message.text or ""):
            await message.answer(_not_admin_message(message.from_user.id), parse_mode=ParseMode.HTML)
        else:
            await message.answer(
                "Чтобы подписаться, отправьте код события или ссылку вида "
                "<code>t.me/...?start=ev_...</code>.\n"
                "Создавать события может только администратор — подробности: /whoami",
                parse_mode=ParseMode.HTML,
            )


def _not_admin_message(user_id: int) -> str:
    return (
        "⛔️ Вы не являетесь администратором этого бота, поэтому создавать события "
        "в нём нельзя.\n\n"
        f"🆔 Ваш Telegram ID: <code>{user_id}</code>\n"
        "Передайте его владельцу этого бота — он добавит вас в список ADMIN_IDS, "
        "и вы сможете создавать события здесь.\n\n"
        "💡 Либо разверните своего бота — это бесплатно и занимает пару минут:\n"
        f"📦 Репозиторий: <a href=\"{html.escape(REPO_URL, quote=True)}\">event-reminder-bot</a>\n"
        "📖 Инструкция: README → раздел «🚀 Быстрый запуск своего бота»\n\n"
        "Кстати, подписаться на напоминания вы можете уже сейчас — "
        "отправьте мне код события или ссылку <code>ev_...</code>, либо нажмите /my."
    )


@router.message(Command("whoami"))
async def cmd_whoami(message: Message) -> None:
    if message.from_user is None:
        return
    if message.from_user.id in config.ADMIN_IDS:
        await message.answer(
            f"✅ Вы администратор этого бота.\nВаш ID: <code>{message.from_user.id}</code>",
            parse_mode=ParseMode.HTML,
        )
    else:
        await message.answer(_not_admin_message(message.from_user.id), parse_mode=ParseMode.HTML)


# ---------- запуск ----------

async def main() -> None:
    global BOT_USERNAME, EVENT_SCHEDULER

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if not config.BOT_TOKEN:
        raise SystemExit("BOT_TOKEN не задан. Скопируйте .env.example в .env и заполните его.")

    await db.init_db()

    bot = Bot(token=config.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    me = await bot.get_me()
    BOT_USERNAME = me.username or ""
    scheduler_module.BOT_USERNAME = BOT_USERNAME

    dp = Dispatcher()
    dp.include_router(router)

    EVENT_SCHEDULER = EventScheduler(bot)
    await EVENT_SCHEDULER.start()

    # Pending-апдейты (например, клики по /start ev_... во время рестарта)
    # не сбрасываем — обработаем их сразу после запуска.
    await bot.delete_webhook(drop_pending_updates=False)
    logger.info("Бот @%s запущен (polling).", BOT_USERNAME)
    try:
        await dp.start_polling(bot)
    finally:
        if EVENT_SCHEDULER:
            EVENT_SCHEDULER.shutdown()
        await bot.session.close()


if __name__ == "__main__":
    import asyncio

    asyncio.run(main())