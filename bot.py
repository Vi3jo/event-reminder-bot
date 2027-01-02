"""Точка входа: aiogram 3, обработчики /start, создание событий админом."""

from __future__ import annotations

import html
import hmac
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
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
WIZARD_MENU_TEXT = "🪄 Мастер события"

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
        rows.append([KeyboardButton(text=WIZARD_MENU_TEXT)])
    # is_persistent: клиент старается не прятать клавиатуру (переключение чатов,
    # очистка истории) — иначе после очистки она возвращается только по /start.
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, is_persistent=True)

_TEMPLATE_HINT = (
    "Не смог распознать формат. Ожидаемый шаблон:\n"
    "<code>ГГГГ-ММ-ДД ЧЧ:ММ | длительность_мин | Название | Описание | Локация | ЧасовойПояс</code>\n"
    "Примеры:\n"
    "<code>2027-01-15 19:00 | 90 | Разбор проекта | Обсуждаем архитектуру | Онлайн</code>\n"
    "<code>2027-01-15 19:00 | Разбор проекта</code> — минимум: дата/время и название, "
    "длительность по умолчанию 60 мин.\n"
    "Дата/время и название обязательны (время в {tz}). "
    "Длительность по умолчанию 60 мин, описание, локация и часовой пояс "
    "(шестое поле, например Europe/Berlin) необязательны. "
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
    tz_name: str = ""

    def as_db_row(self) -> dict:
        return {
            "id": self.event_id,
            "title": self.title,
            "description": self.description,
            "location": self.location,
            "starts_at_utc": db.to_utc_str(self.starts_utc),
            "ends_at_utc": db.to_utc_str(self.ends_utc),
            "tz": self.tz_name,
        }


_DATETIME_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d")


def _parse_datetime_lenient(text: str) -> datetime | None:
    """Дата/время в любом из допустимых форматов или None."""
    for fmt in _DATETIME_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def parse_event_text(text: str) -> ParsedEvent:
    """Разбор 'дата время | длительность | название | описание | локация | часовой пояс'.

    Шестое поле — необязательный IANA-идентификатор таймзоны (Europe/Berlin);
    по умолчанию время трактуется в таймзоне бота (DEFAULT_TZ).
    Бросает ValueError, если формат не распознан.
    """
    parts = [p.strip() for p in text.split("|")]
    # Хвостовые пустые поля отбрасываем, внутренние пустые сохраняют позиции:
    # строка «дата | 90 | Название |  | Локация» (правку копируют из бота)
    # должна разбираться без смещения полей.
    while len(parts) > 1 and not parts[-1]:
        parts.pop()
    if not parts or not parts[0]:
        raise ValueError("no parts")

    starts_local = _parse_datetime_lenient(parts[0])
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

    # Шестое поле — часовой пояс события; валидируем как IANA-идентификатор.
    tz_name = ""
    if len(rest) > 3:
        tz_name = rest[3]
        try:
            ZoneInfo(tz_name)
        except (KeyError, ValueError):
            raise ValueError("bad tz")

    event_tz = ZoneInfo(tz_name) if tz_name else config.DEFAULT_TZ
    starts_local = starts_local.replace(tzinfo=event_tz)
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
        tz_name=tz_name,
    )


# ---------- админ: создание события ----------

# user_id -> event_id, который админ сейчас правит (в памяти: инстанс бота один).
_EDIT_STATE: dict[int, str] = {}
# user_id -> ключ поля, которое админ правит поштучно (см. _EDIT_FIELDS).
_EDIT_FIELD_STATE: dict[int, str] = {}

# Зарегистрированные организаторы (может быть несколько). Источник истины —
# таблица organizers в БД; в памяти — копия для быстрых синхронных проверок
# _is_admin. Заполняется при старте (load_organizers), /register и /invite.
_organizers: set[int] = set()

# Срок жизни одноразового кода-приглашения (/invite).
_INVITE_TTL = timedelta(hours=24)


def _is_admin(user_id: int | None) -> bool:
    return user_id is not None and user_id in _organizers


async def load_organizers() -> None:
    """Загружает организаторов из БД в память (вызывается при старте бота)."""
    _organizers.clear()
    _organizers.update(await db.list_organizers())


def _no_organizer_text() -> str:
    """Первый запуск: организаторов ещё нет — объясняем, как зарегистрироваться."""
    return (
        "👋 Привет! Этот бот создаёт ссылки-приглашения на события и напоминает подписчикам.\n\n"
        "⚙️ Бот ещё не привязан ни к одному организатору — создание событий закрыто.\n"
        "Чтобы стать организатором:\n"
        "1. Откройте .env на сервере с ботом и скопируйте значение ORGANIZER_CODE;\n"
        "2. Отправьте команду: <code>/register код</code> — например, "
        "<code>/register dl4x8k2m9p</code>.\n\n"
        "Первый код — учредительный: им регистрируется первый организатор. "
        "Дальнейших организаторов добавляет уже зарегистрированный командой /invite.\n\n"
        "Подписываться на напоминания можно уже сейчас: отправьте код события "
        "или ссылку вида <code>t.me/...?start=ev_...</code>.\n"
        "🔒 Как мы обрабатываем данные — /privacy."
    )


async def _register_organizer(message: Message, user_id: int, note: str = "") -> None:
    """Общий финал регистрации: БД, память, ответ с меню организатора."""
    try:
        registered = await db.add_organizer(user_id)
        claimed = await db.claim_unowned_events(user_id)
    except Exception:
        logger.exception("Не удалось зарегистрировать организатора.")
        await message.answer("Не смог сохранить регистрацию — подробности в логах бота.")
        return
    if not registered:
        await message.answer("Вы уже зарегистрированы как организатор этого бота.")
        return
    _organizers.add(user_id)
    logger.info("Зарегистрирован организатор user_id=%s", user_id)
    old_note = f" Старые события без владельца назначены вам: {claimed}." if claimed else ""
    await message.answer(
        "✅ Вы зарегистрированы как организатор: создавайте события строкой, "
        f"через /events или мастер.{old_note}{note}\n"
        "Все организаторы видят и правят все события; новых организаторов "
        "добавляйте командой /invite.",
        reply_markup=_user_menu_keyboard(True),
    )


@router.message(Command("register"))
async def cmd_register(message: Message) -> None:
    """Регистрация организатора: по учредительному коду из .env или коду-приглашению."""
    if message.from_user is None:
        return
    user_id = message.from_user.id
    if _is_admin(user_id):
        await message.answer("✅ Вы уже зарегистрированы как организатор этого бота.")
        return
    parts = (message.text or "").split(maxsplit=1)
    code = parts[1].strip() if len(parts) == 2 else ""

    # 1) Код-приглашение от организатора (одноразовый, с сроком жизни).
    if code:
        invite = await db.get_invite(code)
        if invite is not None and invite["expires_at"] <= db.utcnow_str():
            await db.revoke_invite(code)
            await message.answer("Код-приглашение истёк — попросите организатора создать новый (/invite).")
            return
        if invite is not None and await db.consume_invite(code):
            await _register_organizer(
                message, user_id, note=" Вас пригласил действующий организатор."
            )
            return

    # 2) Учредительный код из .env — только пока организаторов нет вообще.
    organizers_exist = await db.get_organizer_id() is not None
    if organizers_exist:
        await message.answer(
            "Неверный или использованный код. Новых организаторов добавляет "
            "действующий организатор: попросите его отправить /invite и прислать вам код."
        )
        return
    if not config.ORGANIZER_CODE:
        await message.answer(
            "Код регистрации не задан: укажите ORGANIZER_CODE в .env на сервере, "
            "перезапустите бота и повторите /register <код>."
        )
        return
    # Сравниваем в bytes: compare_digest не принимает строки с не-ASCII.
    if not code or not hmac.compare_digest(
        code.encode("utf-8"), config.ORGANIZER_CODE.encode("utf-8")
    ):
        await message.answer(
            "Неверный код регистрации. Возьмите его из ORGANIZER_CODE в .env на сервере."
        )
        return
    await _register_organizer(message, user_id)


@router.message(Command("invite"))
async def cmd_invite(message: Message) -> None:
    """Организатор создаёт одноразовый код-приглашение для нового организатора."""
    if message.from_user is None:
        return
    if not _is_admin(message.from_user.id):
        await message.answer("🔒 Команда доступна только организаторам бота.")
        return
    code = secrets.token_urlsafe(6)  # 8 безопасных для пересылки символов
    expires_at = db.to_utc_str(datetime.now(timezone.utc) + _INVITE_TTL)
    try:
        await db.create_invite(code, message.from_user.id, expires_at)
    except Exception:
        logger.exception("Не удалось создать приглашение.")
        await message.answer("Не смог сохранить приглашение — подробности в логах бота.")
        return
    await message.answer(
        "🎟 <b>Код-приглашение создан</b> (одноразовый, действует 24 часа):\n"
        f"<code>{html.escape(code)}</code>\n\n"
        "Передайте его в личку человеку, которого хотите сделать организатором. "
        "Он отправит боту:\n"
        f"<code>/register {html.escape(code)}</code>\n\n"
        "После регистрации код перестаёт работать. Активные коды — /invites, "
        "отозвать — /revoke &lt;код&gt;.",
        parse_mode=ParseMode.HTML,
    )


@router.message(Command("invites"))
async def cmd_invites(message: Message) -> None:
    """Список активных кодов-приглашений (только для организаторов)."""
    if message.from_user is None:
        return
    if not _is_admin(message.from_user.id):
        await message.answer("🔒 Команда доступна только организаторам бота.")
        return
    invites = await db.list_invites()
    if not invites:
        await message.answer("Активных приглашений нет. Создать код: /invite")
        return
    lines = ["🎟 <b>Активные приглашения</b>:", ""]
    for invite in invites:
        expires_local = db.from_utc_str(invite["expires_at"]).astimezone(config.DEFAULT_TZ)
        lines.append(
            f"<code>{html.escape(invite['code'])}</code> — действует до "
            f"{expires_local:%d.%m.%Y %H:%M} ({html.escape(config.DEFAULT_TZ.key)})"
        )
    lines += ["", "Отозвать код: /revoke &lt;код&gt;", "Создать ещё: /invite"]
    await message.answer("\n".join(lines), parse_mode=ParseMode.HTML)


@router.message(Command("revoke"))
async def cmd_revoke(message: Message) -> None:
    """Отзывает активное приглашение (только для организаторов)."""
    if message.from_user is None:
        return
    if not _is_admin(message.from_user.id):
        await message.answer("🔒 Команда доступна только организаторам бота.")
        return
    parts = (message.text or "").split(maxsplit=1)
    code = parts[1].strip() if len(parts) == 2 else ""
    if not code:
        await message.answer("Укажите код: <code>/revoke код</code> — активные коды: /invites", parse_mode=ParseMode.HTML)
        return
    if await db.revoke_invite(code):
        await message.answer("🗑 Приглашение отозвано — код больше не сработает.")
    else:
        await message.answer("Такого кода нет (или он уже истёк). Активные коды: /invites")


def _render_organizers(
    organizers: list[dict], owner_id: int
) -> tuple[str, InlineKeyboardMarkup]:
    lines = ["👥 <b>Организаторы</b>", ""]
    rows: list[list[InlineKeyboardButton]] = []
    for i, org in enumerate(organizers, start=1):
        created_local = db.from_utc_str(org["created_at"]).astimezone(config.DEFAULT_TZ)
        mark = " — <b>владелец</b>" if org["user_id"] == owner_id else ""
        lines.append(
            f"{i}. <code>{org['user_id']}</code>, с {created_local:%d.%m.%Y %H:%M}{mark}"
        )
        if org["user_id"] != owner_id:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"❌ Убрать {org['user_id']}",
                        callback_data=f"orgdel:{org['user_id']}",
                    )
                ]
            )
    lines += ["", "Убирать организаторов может только владелец."]
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(Command("organizers"))
async def cmd_organizers(message: Message) -> None:
    """Владелец (первый организатор) видит список и убирает приглашённых."""
    if message.from_user is None:
        return
    owner_id = await db.get_organizer_id()
    if owner_id is None or message.from_user.id != owner_id:
        await message.answer("🔒 Список организаторов доступен только владельцу бота.")
        return
    text, markup = _render_organizers(await db.list_organizer_details(), owner_id)
    await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=markup)


@router.callback_query(F.data.startswith("orgdel:"))
async def cb_org_delete_prompt(callback: CallbackQuery) -> None:
    """Шаг 1 удаления организатора: подтверждение."""
    if callback.from_user is None or callback.data is None:
        return
    owner_id = await db.get_organizer_id()
    if owner_id is None or callback.from_user.id != owner_id:
        await callback.answer("Недействительная команда.", show_alert=True)
        return
    raw = callback.data.split(":", 1)[1]
    if not raw.isdigit():
        await callback.answer("Недействительная команда.", show_alert=True)
        return
    target_id = int(raw)
    if target_id == owner_id or target_id not in _organizers:
        await callback.answer("Такого организатора нет.", show_alert=True)
        return
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🗑 Да, убрать", callback_data=f"orgdel_yes:{target_id}"
                ),
                InlineKeyboardButton(text="Отмена", callback_data="orgdel_no"),
            ]
        ]
    )
    if callback.message:
        try:
            await callback.message.edit_text(
                f"Убрать организатора <code>{target_id}</code>?\n"
                "Он потеряет доступ к созданию и правке событий "
                "(подписки на напоминания сохранятся).",
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
            )
        except Exception:
            pass
    await callback.answer()


@router.callback_query(F.data.startswith("orgdel_yes:"))
async def cb_org_delete_yes(callback: CallbackQuery) -> None:
    """Шаг 2 удаления организатора: подтверждающее нажатие."""
    if callback.from_user is None or callback.data is None:
        return
    owner_id = await db.get_organizer_id()
    if owner_id is None or callback.from_user.id != owner_id:
        await callback.answer("Недействительная команда.", show_alert=True)
        return
    raw = callback.data.split(":", 1)[1]
    if not raw.isdigit():
        await callback.answer("Недействительная команда.", show_alert=True)
        return
    target_id = int(raw)
    if not await db.remove_organizer(target_id):
        await callback.answer("Такого организатора нет.", show_alert=True)
        return
    _organizers.discard(target_id)
    # Незавершённые диалоги удалённого больше не актуальны.
    _EDIT_STATE.pop(target_id, None)
    _EDIT_FIELD_STATE.pop(target_id, None)
    _WIZARD_STATE.pop(target_id, None)
    logger.info("Организатор user_id=%s убран владельзом", target_id)
    try:
        await callback.bot.send_message(
            target_id,
            "❗ Вас убрали как организатора этого бота.\n"
            "Подписки на напоминания событий сохранены — вы продолжали "
            "их получать.",
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        pass  # пользователь мог заблокировать бота — не ошибка
    text, markup = _render_organizers(await db.list_organizer_details(), owner_id)
    if callback.message:
        try:
            await callback.message.edit_text(
                text, parse_mode=ParseMode.HTML, reply_markup=markup
            )
        except Exception:
            pass
    await callback.answer("Организатор убран.")


@router.callback_query(F.data == "orgdel_no")
async def cb_org_delete_no(callback: CallbackQuery) -> None:
    """Отмена удаления: возвращаемся к списку организаторов."""
    if callback.from_user is None:
        return
    owner_id = await db.get_organizer_id()
    if owner_id is None or callback.from_user.id != owner_id:
        await callback.answer("Недействительная команда.", show_alert=True)
        return
    text, markup = _render_organizers(await db.list_organizer_details(), owner_id)
    if callback.message:
        try:
            await callback.message.edit_text(
                text, parse_mode=ParseMode.HTML, reply_markup=markup
            )
        except Exception:
            pass
    await callback.answer()


async def handle_admin_text(message: Message) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None):
        return
    if message.from_user.id in _WIZARD_STATE:
        await _wizard_answer(message)
        return
    editing_id = _EDIT_STATE.get(message.from_user.id)
    if editing_id:
        field = _EDIT_FIELD_STATE.get(message.from_user.id)
        if field:
            await _apply_field_edit(message, editing_id, field)
        else:
            await _apply_event_edit(message, editing_id)
        return
    # Админ мог прислать код события или ev_-ссылку (например, ответом на
    # «➕ Добавить напоминание») — подписываем, а не распознать как событие.
    code = extract_event_code(message.text or "")
    if code:
        await handle_ev_start(message, code)
        return
    try:
        parsed = parse_event_text(message.text or "")
    except ValueError:
        await message.answer(_TEMPLATE_HINT.format(tz=config.DEFAULT_TZ.key))
        return
    await _create_event_and_reply(message, parsed)


async def _create_event_and_reply(message: Message, parsed: ParsedEvent) -> None:
    """Общий финал создания события: проверки, запись в БД, планирование и ответ.

    Используется и однострочным форматом, и мастером добавления.
    """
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
    row = {**parsed.as_db_row(), "owner_id": message.from_user.id if message.from_user else None}
    try:
        await db.create_event(row)
    except Exception:
        logger.exception("Не удалось сохранить событие.")
        await message.answer("Не смог сохранить событие — подробности в логах бота.")
        return
    if EVENT_SCHEDULER is not None:
        EVENT_SCHEDULER.schedule_event(row)
    logger.info("Создано событие %s: %s", parsed.event_id, parsed.title)

    ev_link = f"https://t.me/{BOT_USERNAME}?start=ev_{parsed.event_id}"
    cal_link = f"https://t.me/{BOT_USERNAME}?start=cal_{parsed.event_id}"
    gcal_link = links.google_calendar_url(parsed.as_db_row())

    tz_key = html.escape(parsed.starts_local.tzinfo.key)
    lines = [
        "✅ <b>Событие создано</b>",
        "",
        f"📌 <b>{html.escape(parsed.title)}</b>",
        f"🕒 Начало: {parsed.starts_local:%d.%m.%Y %H:%M} ({tz_key})"
        f" — {parsed.starts_utc:%d.%m.%Y %H:%M} UTC",
        f"⏳ Окончание: {parsed.ends_local:%d.%m.%Y %H:%M} ({tz_key})"
        f" — {parsed.ends_utc:%d.%m.%Y %H:%M} UTC",
        f"⏱ Длительность: {parsed.duration_min} мин",
    ]
    if parsed.description:
        lines.append(f"📝 {html.escape(parsed.description)}")
    if parsed.location:
        lines.append(f"📍 {html.escape(parsed.location)}")
    lines += [
        "",
        "Напомнить в Telegram:",
        f"<code>{ev_link}</code>",
        "",
        "Добавить в календарь:",
        f"<code>{cal_link}</code>",
        "",
        "Готовая строка для поста — скопируйте её прямо из сообщения, "
        "и в пост вставятся кликабельные ссылки:",
        f'<a href="{html.escape(ev_link, quote=True)}">🔔 Напомнить в Telegram</a>'
        f' · <a href="{html.escape(cal_link, quote=True)}">📅 Добавить в календарь</a>',
        "",
        f'<a href="{html.escape(gcal_link, quote=True)}">Открыть в Google Календаре</a>',
    ]
    await message.answer("\n".join(lines), parse_mode=ParseMode.HTML, disable_web_page_preview=True)


# ---------- админ: мастер создания события (вопрос за шагом) ----------

# user_id -> {"step": int, "data": dict}; состояние в памяти — инстанс бота один.
_WIZARD_STATE: dict[int, dict] = {}
_WIZARD_SKIP = {"-", "—"}
_WIZARD_CANCEL = {"отмена", "отмена", "/cancel"}


def _wizard_prompt(step: int, data: dict | None = None) -> str:
    tz_key = html.escape(config.DEFAULT_TZ.key)
    prompts = [
        "🪄 <b>Мастер: новое событие</b> — шаг 1/6.\n\n"
        "📅 Введите дату и время начала в формате <code>ГГГГ-ММ-ДД ЧЧ:ММ</code>.\n"
        f"Сегодня: <code>{datetime.now(config.DEFAULT_TZ):%Y-%m-%d}</code> — "
        "нажмите, чтобы скопировать, и допишите время.\n"
        "Пример: <code>2027-01-15 19:00</code>\n\n"
        "Отмена в любой момент: /cancel или кнопка ❌ Отменить.",
        "📌 <b>Шаг 2/6.</b> Как называется событие? Пример: <code>Разбор проекта</code>\n\n"
        "Отмена: /cancel или кнопка ❌ ниже.",
        "⏱ <b>Шаг 3/6.</b> Длительность в минутах? Пример: <code>90</code>.\n"
        "Отправьте «-» или нажмите ⏭, чтобы оставить 60 минут по умолчанию.",
        "📝 <b>Шаг 4/6.</b> Описание события? Отправьте «-» или нажмите ⏭, чтобы пропустить.",
        "📍 <b>Шаг 5/6.</b> Локация? Пример: <code>Онлайн</code>. "
        "Отправьте «-» или нажмите ⏭, чтобы пропустить.",
        "🌍 <b>Шаг 6/6.</b> Часовой пояс события (IANA)? Пример: <code>Europe/Berlin</code>.\n"
        f"Отправьте «-» или нажмите ⏭, чтобы использовать пояс бота ({tz_key}).\n\n"
        "Дата и время из шага 1 будут отнесены к этому поясу.",
    ]
    prompt = prompts[step]
    if step >= 2 and data is not None:
        prompt += "\n\n" + _wizard_defaults_line(data)
    return prompt


def _wizard_defaults_line(data: dict) -> str:
    """Что «💾 Сохранить» использует для уже заполненных и оставшихся полей."""
    duration_min = data.get("duration_min", 60)
    description = html.escape(data.get("description") or "не задано")
    location = html.escape(data.get("location") or "не задано")
    tz_name = data.get("tz_name", "")
    tz = html.escape(tz_name) if tz_name else f"{html.escape(config.DEFAULT_TZ.key)} (бот)"
    return (
        "💾 «Сохранить» — создать событие прямо сейчас с текущими значениями: "
        f"{duration_min} мин · описание: {description} · локация: {location} · пояс: {tz}."
    )


def _wizard_keyboard(step: int) -> InlineKeyboardMarkup:
    """Кнопки вопроса: с первого необязательного шага — сохранить/пропустить, на всех — отмена."""
    rows: list[list[InlineKeyboardButton]] = []
    if step >= 2:
        rows.append(
            [
                InlineKeyboardButton(text="💾 Сохранить", callback_data="wiz:save"),
                InlineKeyboardButton(text="⏭ Пропустить вопрос", callback_data="wiz:skip"),
            ]
        )
    rows.append([InlineKeyboardButton(text="❌ Отменить", callback_data="wiz:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(F.text == WIZARD_MENU_TEXT)
async def on_wizard_button(message: Message) -> None:
    """Кнопка «🪄 Мастер события»: пошаговое создание вместо строки с разделителями."""
    if message.from_user is None or not _is_admin(message.from_user.id):
        return
    # Правка и мастер одновременно несовместимы — одно гасит другое.
    _EDIT_STATE.pop(message.from_user.id, None)
    _EDIT_FIELD_STATE.pop(message.from_user.id, None)
    _WIZARD_STATE[message.from_user.id] = {"step": 0, "data": {}}
    await message.answer(
        _wizard_prompt(0), parse_mode=ParseMode.HTML, reply_markup=_wizard_keyboard(0)
    )


@router.message(Command("cancel"))
async def cmd_cancel_wizard(message: Message) -> None:
    """Выход из мастера по команде /cancel."""
    if message.from_user is None or message.from_user.id not in _WIZARD_STATE:
        await message.answer("Сейчас нечего отменять — мастер не запущен.")
        return
    _WIZARD_STATE.pop(message.from_user.id, None)
    await message.answer("❌ Мастер отменён. Событие не создано.")


async def _wizard_answer(message: Message) -> None:
    """Обработка ответа на текущий вопрос мастера."""
    if message.from_user is None:
        return
    user_id = message.from_user.id
    state = _WIZARD_STATE[user_id]
    text = (message.text or "").strip()
    if text.lower() in _WIZARD_CANCEL:
        _WIZARD_STATE.pop(user_id, None)
        await message.answer("❌ Мастер отменён. Событие не создано.")
        return

    step = state["step"]
    data = state["data"]
    error: str | None = None
    if step == 0:
        starts_local = _parse_datetime_lenient(text)
        if starts_local is None:
            error = (
                "Не смог распознать дату и время. Формат: <code>ГГГГ-ММ-ДД ЧЧ:ММ</code>, "
                "пример <code>2027-01-15 19:00</code>."
            )
        else:
            data["starts_local"] = starts_local
    elif step == 1:
        if not text or text in _WIZARD_SKIP:
            error = "Название обязательно — событие не может быть безымянным."
        elif len(text) > TITLE_MAX_LEN:
            error = f"Название слишком длинное — лимит {TITLE_MAX_LEN} символов."
        else:
            data["title"] = text
    elif step == 2:
        if text in _WIZARD_SKIP:
            data["duration_min"] = 60
        elif re.fullmatch(r"\d{1,4}", text) and int(text) > 0:
            data["duration_min"] = int(text)
        else:
            error = "Нужно целое число минут (например, <code>90</code>) или «-» для 60 по умолчанию."
    elif step == 3:
        if len(text) > DESCRIPTION_MAX_LEN:
            error = f"Описание слишком длинное — лимит {DESCRIPTION_MAX_LEN} символов."
        else:
            data["description"] = "" if text in _WIZARD_SKIP else text
    elif step == 4:
        if len(text) > LOCATION_MAX_LEN:
            error = f"Локация слишком длинная — лимит {LOCATION_MAX_LEN} символов."
        else:
            data["location"] = "" if text in _WIZARD_SKIP else text
    elif step == 5:
        if text in _WIZARD_SKIP:
            data["tz_name"] = ""
        else:
            try:
                ZoneInfo(text)
                data["tz_name"] = text
            except (KeyError, ValueError):
                error = (
                    f"Неизвестный часовой пояс «{html.escape(text)}». "
                    "Пример: <code>Europe/Berlin</code> или «-» для пояса бота."
                )

    if error:
        await message.answer(
            f"⚠️ {error}\n\n{_wizard_prompt(step, data)}",
            parse_mode=ParseMode.HTML,
            reply_markup=_wizard_keyboard(step),
        )
        return

    await _wizard_advance_to(message, step + 1, data, user_id)


async def _wizard_advance_to(target: Message, step: int, data: dict, user_id: int) -> None:
    """Переход к следующему шагу мастера (step — уже увеличенный номер вопроса)."""
    if step < 6:  # вопросы 0..5; после шестого — создание события
        _WIZARD_STATE[user_id]["step"] = step
        await target.answer(
            _wizard_prompt(step, data),
            parse_mode=ParseMode.HTML,
            reply_markup=_wizard_keyboard(step),
        )
        return
    _WIZARD_STATE.pop(user_id, None)
    await _finish_wizard(target, data)


async def _finish_wizard(message: Message, data: dict) -> None:
    """Сборка ParsedEvent из ответов мастера и общее создание события."""
    tz_name = data.get("tz_name", "")
    event_tz = ZoneInfo(tz_name) if tz_name else config.DEFAULT_TZ
    starts_local = data["starts_local"].replace(tzinfo=event_tz)
    duration_min = data["duration_min"]
    starts_utc = starts_local.astimezone(timezone.utc)
    ends_utc = starts_utc + timedelta(minutes=duration_min)
    parsed = ParsedEvent(
        event_id="",  # заполнит _create_event_and_reply
        title=data["title"],
        description=data["description"],
        location=data["location"],
        starts_local=starts_local,
        ends_local=starts_local + timedelta(minutes=duration_min),
        starts_utc=starts_utc,
        ends_utc=ends_utc,
        duration_min=duration_min,
        tz_name=tz_name,
    )
    await _create_event_and_reply(message, parsed)


@router.callback_query(F.data == "wiz:cancel")
async def cb_wizard_cancel(callback: CallbackQuery) -> None:
    """Кнопка «❌ Отменить» — есть на всех шагах мастера."""
    if callback.from_user is None:
        return
    if callback.from_user.id not in _WIZARD_STATE:
        await callback.answer("Мастер уже завершён.", show_alert=True)
        return
    _WIZARD_STATE.pop(callback.from_user.id, None)
    if callback.message:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
    await callback.answer()
    if callback.message:
        await callback.message.answer("❌ Мастер отменён. Событие не создано.")


@router.callback_query(F.data == "wiz:skip")
async def cb_wizard_skip(callback: CallbackQuery) -> None:
    """Кнопка «⏭ Пропустить вопрос» — то же, что отправить «-»."""
    if callback.from_user is None:
        return
    user_id = callback.from_user.id
    if user_id not in _WIZARD_STATE:
        await callback.answer("Мастер уже завершён.", show_alert=True)
        return
    state = _WIZARD_STATE[user_id]
    step = state["step"]
    data = state["data"]
    if step == 2:
        data["duration_min"] = 60
    elif step == 3:
        data["description"] = ""
    elif step == 4:
        data["location"] = ""
    elif step == 5:
        data["tz_name"] = ""
    else:
        await callback.answer("Этот шаг обязателен.", show_alert=True)
        return
    await callback.answer()
    if callback.message:
        await _wizard_advance_to(callback.message, step + 1, data, user_id)


@router.callback_query(F.data == "wiz:save")
async def cb_wizard_save(callback: CallbackQuery) -> None:
    """Кнопка «💾 Сохранить»: создать событие сразу, недозаполненные поля — дефолты."""
    if callback.from_user is None:
        return
    user_id = callback.from_user.id
    if user_id not in _WIZARD_STATE:
        await callback.answer("Мастер уже завершён.", show_alert=True)
        return
    state = _WIZARD_STATE[user_id]
    if "starts_local" not in state["data"] or "title" not in state["data"]:
        # Кнопка могла остаться на старом сообщении — обязательные поля не заполнены.
        await callback.answer("Сначала укажите дату/время и название.", show_alert=True)
        return
    _WIZARD_STATE.pop(user_id)
    defaults = {"duration_min": 60, "description": "", "location": "", "tz_name": ""}
    defaults.update(state["data"])  # уже введённые значения важнее дефолтов
    await callback.answer()
    if callback.message:
        await _finish_wizard(callback.message, defaults)


async def _apply_event_edit(message: Message, event_id: str) -> None:
    """Применение нового текста события: админ находится в состоянии правки."""
    if message.from_user is None:
        return
    user_id = message.from_user.id
    try:
        parsed = parse_event_text(message.text or "")
    except ValueError:
        await message.answer(_TEMPLATE_HINT.format(tz=config.DEFAULT_TZ.key))
        return  # состояние сохраняем — админ может попробовать ещё раз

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

    old_event = await db.get_event(event_id)
    if old_event is None:
        _EDIT_STATE.pop(user_id, None)
        await message.answer("🗑 Событие, которое вы хотели изменить, уже удалено или началось.")
        return

    parsed.event_id = event_id
    new_row = parsed.as_db_row()
    changed_fields = [
        name
        for name, old_value, new_value in (
            ("название", old_event["title"], new_row["title"]),
            ("описание", old_event["description"], new_row["description"]),
            ("локация", old_event["location"], new_row["location"]),
            ("дату/время", old_event["starts_at_utc"], new_row["starts_at_utc"]),
            ("часовой пояс", old_event.get("tz") or "", new_row["tz"]),
        )
        if old_value != new_value
    ]
    if not changed_fields:
        _EDIT_STATE.pop(user_id, None)
        await message.answer("ℹ️ Ничего не изменилось — событие идентично текущему.")
        return

    await db.update_event(event_id, new_row)
    if EVENT_SCHEDULER is not None:
        EVENT_SCHEDULER.cancel_event(event_id)
        EVENT_SCHEDULER.schedule_event(new_row)
    _EDIT_STATE.pop(user_id, None)
    logger.info("Событие %s изменено: %s.", event_id, ", ".join(changed_fields))

    # Уведомляем подписчиков: что было и стало (каждое в своём часовом поясе).
    notified = await _notify_subscribers_of_change(
        message, event_id, old_event, new_row, parsed.starts_local
    )
    await message.answer(
        f"✅ Событие изменено ({', '.join(changed_fields)}). "
        f"Подписчиков уведомлено: {notified}."
    )


def _event_duration_min(event: dict) -> int:
    duration = db.from_utc_str(event["ends_at_utc"]) - db.from_utc_str(event["starts_at_utc"])
    return int(duration.total_seconds() // 60)


async def _notify_subscribers_of_change(
    message: Message, event_id: str, old_event: dict, new_row: dict, new_starts_local: datetime
) -> int:
    """Рассылает подписчикам «было/стало»; возвращает число доставленных."""
    old_tz = db.event_tz(old_event)
    new_tz = db.event_tz(new_row)
    old_start = db.from_utc_str(old_event["starts_at_utc"]).astimezone(old_tz)
    change_lines = [
        "🔄 <b>Событие изменено</b>",
        "",
        f"📌 <b>{html.escape(new_row['title'])}</b>",
        f"🕒 Было: {old_start:%d.%m.%Y %H:%M} ({html.escape(old_tz.key)})",
        f"     Стало: {new_starts_local:%d.%m.%Y %H:%M} ({html.escape(new_tz.key)})",
    ]
    if new_row["location"]:
        change_lines.append(f"📍 {html.escape(new_row['location'])}")
    change_lines.append("\nНапоминания перепланированы — ждём вас в новое время!")
    change_text = "\n".join(change_lines)

    notified = 0
    for subscriber_id in await db.get_subscribers(event_id):
        try:
            await message.bot.send_message(subscriber_id, change_text, parse_mode=ParseMode.HTML)
            notified += 1
        except Exception:
            # Пользователь заблокировал бота — чистим строку подписки.
            await db.unsubscribe(event_id, subscriber_id)
    return notified


def _event_copy_line(event: dict) -> str:
    """Строка события в формате шаблона — её админ копирует и правит при необходимости.

    Пустые необязательные поля сохраняют свои позиции (пустое между | |),
    чтобы parse_event_text разобрал строку обратно без смещения.
    """
    tz = db.event_tz(event)
    starts = db.from_utc_str(event["starts_at_utc"]).astimezone(tz)
    parts = [
        f"{starts:%Y-%m-%d %H:%M}",
        str(_event_duration_min(event)),
        event["title"],
        event["description"],
        event["location"],
    ]
    if event.get("tz"):
        parts.append(event["tz"])
    while len(parts) > 1 and not parts[-1]:
        parts.pop()
    return " | ".join(parts)


_EDIT_FIELDS: dict[str, str] = {
    "datetime": "📅 Дата/время",
    "duration": "⏱ Длительность",
    "title": "📌 Название",
    "description": "📝 Описание",
    "location": "📍 Локация",
    "tz": "🌍 Часовой пояс",
}


def _render_edit_prompt(event: dict) -> tuple[str, InlineKeyboardMarkup]:
    """Экран правки: копируемая строка события + кнопки поштучной правки полей."""
    tz = db.event_tz(event)
    starts_local = db.from_utc_str(event["starts_at_utc"]).astimezone(tz)
    text = (
        "✏️ <b>Правка события</b>\n\n"
        f"📌 <b>{html.escape(event['title'])}</b>\n"
        f"🕒 {starts_local:%d.%m.%Y %H:%M} ({html.escape(tz.key)})\n\n"
        "Строка события — скопируйте, отредактируйте и отправьте одним сообщением:\n"
        f"<code>{html.escape(_event_copy_line(event))}</code>\n\n"
        "Или измените одно поле кнопкой. Подписчики получат уведомление об изменении.\n"
        "Выйти — кнопка ниже или /cancel_edit."
    )
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📅 Дата/время", callback_data="edit_field:datetime"),
                InlineKeyboardButton(text="⏱ Длительность", callback_data="edit_field:duration"),
            ],
            [
                InlineKeyboardButton(text="📌 Название", callback_data="edit_field:title"),
                InlineKeyboardButton(text="📝 Описание", callback_data="edit_field:description"),
            ],
            [
                InlineKeyboardButton(text="📍 Локация", callback_data="edit_field:location"),
                InlineKeyboardButton(text="🌍 Часовой пояс", callback_data="edit_field:tz"),
            ],
            [InlineKeyboardButton(text="✖️ Отменить правку", callback_data="edit_abort")],
        ]
    )
    return text, keyboard


def _edit_field_question(event: dict, field: str) -> str:
    """Вопрос о новом значении одного поля (как в мастере, но одно поле)."""
    tz = db.event_tz(event)
    starts_local = db.from_utc_str(event["starts_at_utc"]).astimezone(tz)
    current = {
        "datetime": f"{starts_local:%d.%m.%Y %H:%M} ({html.escape(tz.key)})",
        "duration": f"{_event_duration_min(event)} мин",
        "title": html.escape(event["title"]),
        "description": html.escape(event["description"]) or "не задано",
        "location": html.escape(event["location"]) or "не задано",
        "tz": html.escape(tz.key),
    }[field]
    hint = {
        "datetime": "дату и время в формате <code>ГГГГ-ММ-ДД ЧЧ:ММ</code>",
        "duration": "целое число минут, например <code>90</code>",
        "title": "новый текст названия",
        "description": "новый текст или «-», чтобы очистить",
        "location": "новый текст или «-», чтобы очистить",
        "tz": "IANA-пояс, например <code>Europe/Berlin</code>, или «-» для пояса бота",
    }[field]
    extra = (
        f"\nВремя будет отнесено к текущему поясу события ({html.escape(tz.key)})."
        if field == "datetime"
        else ""
    )
    return (
        f"✏️ <b>Правка: {_EDIT_FIELDS[field]}</b>\n"
        f"Сейчас: {current}\n\n"
        f"Пришлите новое значение — {hint}.{extra}\n"
        "Отмена: /cancel_edit."
    )


async def _apply_field_edit(message: Message, event_id: str, field: str) -> None:
    """Применение нового значения одного поля события."""
    if message.from_user is None:
        return
    user_id = message.from_user.id
    text = (message.text or "").strip()
    event = await db.get_event(event_id)
    if event is None:
        _EDIT_STATE.pop(user_id, None)
        _EDIT_FIELD_STATE.pop(user_id, None)
        await message.answer("🗑 Событие, которое вы хотели изменить, уже удалено или началось.")
        return

    error: str | None = None
    new_row = dict(event)
    new_starts_local: datetime | None = None
    if field == "datetime":
        starts_naive = _parse_datetime_lenient(text)
        if starts_naive is None:
            error = "Не смог распознать дату и время. Формат: <code>ГГГГ-ММ-ДД ЧЧ:ММ</code>."
        else:
            starts_local = starts_naive.replace(tzinfo=db.event_tz(event))
            new_starts_local = starts_local
            new_row["starts_at_utc"] = db.to_utc_str(starts_local.astimezone(timezone.utc))
            new_row["ends_at_utc"] = db.to_utc_str(
                (starts_local + timedelta(minutes=_event_duration_min(event))).astimezone(timezone.utc)
            )
    elif field == "duration":
        if not re.fullmatch(r"\d{1,4}", text) or int(text) <= 0:
            error = "Нужно целое число минут больше нуля, например <code>90</code>."
        else:
            starts_utc = db.from_utc_str(event["starts_at_utc"])
            new_row["ends_at_utc"] = db.to_utc_str(starts_utc + timedelta(minutes=int(text)))
    elif field == "title":
        if not text or text in _WIZARD_SKIP:
            error = "Название не может быть пустым."
        elif len(text) > TITLE_MAX_LEN:
            error = f"Название слишком длинное — лимит {TITLE_MAX_LEN} символов."
        else:
            new_row["title"] = text
    elif field == "description":
        if len(text) > DESCRIPTION_MAX_LEN:
            error = f"Описание слишком длинное — лимит {DESCRIPTION_MAX_LEN} символов."
        else:
            new_row["description"] = "" if text in _WIZARD_SKIP else text
    elif field == "location":
        if len(text) > LOCATION_MAX_LEN:
            error = f"Локация слишком длинная — лимит {LOCATION_MAX_LEN} символов."
        else:
            new_row["location"] = "" if text in _WIZARD_SKIP else text
    elif field == "tz":
        new_tz: ZoneInfo | None
        if not text or text in _WIZARD_SKIP:
            new_tz = config.DEFAULT_TZ
            new_row["tz"] = ""
        else:
            try:
                new_tz = ZoneInfo(text)
                new_row["tz"] = text
            except (KeyError, ValueError):
                new_tz = None
                error = f"Неизвестный часовой пояс «{html.escape(text)}». Пример: <code>Europe/Berlin</code>."
        if new_tz is not None:
            # То же настенное время, но в новом поясе.
            old_starts = db.from_utc_str(event["starts_at_utc"]).astimezone(db.event_tz(event))
            new_starts = old_starts.replace(tzinfo=new_tz)
            new_starts_local = new_starts
            new_row["starts_at_utc"] = db.to_utc_str(new_starts.astimezone(timezone.utc))
            new_row["ends_at_utc"] = db.to_utc_str(
                (new_starts + timedelta(minutes=_event_duration_min(event))).astimezone(timezone.utc)
            )

    if error:
        await message.answer(
            f"⚠️ {error}\n\n{_edit_field_question(event, field)}", parse_mode=ParseMode.HTML
        )
        return

    if (
        field in ("datetime", "tz")
        and new_row["starts_at_utc"] <= db.utcnow_str()
    ):
        await message.answer("⏰ Начало события уже прошло — укажите будущие дату и время.")
        return

    if new_row == event:
        _EDIT_FIELD_STATE.pop(user_id, None)
        await message.answer("ℹ️ Ничего не изменилось — значение совпадает с текущим.")
        await _answer_edit_menu(message, event_id)
        return

    await db.update_event(event_id, new_row)
    if EVENT_SCHEDULER is not None:
        EVENT_SCHEDULER.cancel_event(event_id)
        EVENT_SCHEDULER.schedule_event(new_row)
    _EDIT_FIELD_STATE.pop(user_id, None)  # поле обновлено, меню правки остаётся открытым
    logger.info("Событие %s изменено (поле %s).", event_id, field)
    if new_starts_local is None:
        new_starts_local = db.from_utc_str(new_row["starts_at_utc"]).astimezone(db.event_tz(new_row))
    notified = await _notify_subscribers_of_change(message, event_id, event, new_row, new_starts_local)
    await message.answer(
        f"✅ Поле «{_EDIT_FIELDS[field]}» обновлено. Подписчиков уведомлено: {notified}."
    )
    await _answer_edit_menu(message, event_id)


async def _answer_edit_menu(message: Message, event_id: str) -> None:
    """Показать экран правки заново (после изменения поля или возврата к меню)."""
    event = await db.get_event(event_id)
    if event is None:
        return
    text, keyboard = _render_edit_prompt(event)
    await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)


@router.callback_query(F.data.startswith("edit:"))
async def cb_edit_prompt(callback: CallbackQuery) -> None:
    """Экран правки: копируемая строка события + кнопки поштучной правки полей."""
    event_id = callback.data.split(":", 1)[1] if callback.data else ""
    if not _EVENT_ID_RE.fullmatch(event_id) or not _is_admin(callback.from_user.id if callback.from_user else None):
        await callback.answer("Недействительная команда.", show_alert=True)
        return
    event = await db.get_event(event_id)
    if event is None:
        await callback.answer("Событие уже удалено.", show_alert=True)
        await show_admin_events(callback)
        return
    if callback.from_user:
        _EDIT_STATE[callback.from_user.id] = event_id
        _EDIT_FIELD_STATE.pop(callback.from_user.id, None)
        _WIZARD_STATE.pop(callback.from_user.id, None)  # правка и мастер несовместимы
    text, keyboard = _render_edit_prompt(event)
    if callback.message:
        try:
            await callback.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)
        except Exception:
            pass
    await callback.answer()


@router.callback_query(F.data.startswith("edit_field:"))
async def cb_edit_field(callback: CallbackQuery) -> None:
    """Админ выбрал поле для правки — задаём вопрос об одном значении."""
    field = callback.data.split(":", 1)[1] if callback.data else ""
    if (
        field not in _EDIT_FIELDS
        or callback.from_user is None
        or not _is_admin(callback.from_user.id)
    ):
        await callback.answer("Недействительная команда.", show_alert=True)
        return
    event_id = _EDIT_STATE.get(callback.from_user.id)
    event = await db.get_event(event_id) if event_id else None
    if event is None:
        _EDIT_STATE.pop(callback.from_user.id, None)
        await callback.answer("Событие уже удалено.", show_alert=True)
        return
    _EDIT_FIELD_STATE[callback.from_user.id] = field
    await callback.answer()
    await callback.message.answer(
        _edit_field_question(event, field), parse_mode=ParseMode.HTML
    )


@router.callback_query(F.data == "edit_abort")
async def cb_edit_abort(callback: CallbackQuery) -> None:
    if callback.from_user:
        _EDIT_STATE.pop(callback.from_user.id, None)
        _EDIT_FIELD_STATE.pop(callback.from_user.id, None)
    if callback.message:
        try:
            await callback.message.edit_text("✏️ Правка события отменена.")
        except Exception:
            pass
    await callback.answer()


@router.message(Command("cancel_edit"))
async def cmd_cancel_edit(message: Message) -> None:
    if message.from_user is None:
        return
    if _EDIT_STATE.pop(message.from_user.id, None):
        _EDIT_FIELD_STATE.pop(message.from_user.id, None)
        await message.answer("✏️ Правка события отменена.")
    else:
        await message.answer("Сейчас нет активной правки.")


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
        if not _organizers:
            # Первый запуск: организатора ещё нет — показываем инструкцию регистрации.
            await message.answer(_no_organizer_text(), parse_mode=ParseMode.HTML)
            return
        is_admin = _is_admin(message.from_user.id if message.from_user else None)
        await message.answer(
            "👋 Привет! Этот бот создаёт ссылки-приглашения на события и напоминает подписчикам.\n\n"
            "Ссылки вида <code>ev_...</code> и <code>cal_...</code> выдаёт администратор.\n\n"
            f"Кнопка «{MY_MENU_TEXT}» или команда /my покажет, на какие события вы подписаны.\n"
            "🔒 Как мы обрабатываем данные — /privacy.",
            reply_markup=_user_menu_keyboard(is_admin),
        )


async def _notify_admins_new_subscription(bot: Bot, event: dict) -> None:
    """Админам — только факт и количество, без ID и имени подписчика (см. /privacy).

    Отправляется только при NOTIFY_ADMINS_ON_SUB=true (по умолчанию выключено).
    """
    if not config.NOTIFY_ADMINS_ON_SUB:
        return
    total = len(await db.get_subscribers(event["id"]))
    admin_note = (
        f"🔔 Новая подписка на «{html.escape(event['title'])}»\n"
        f"👥 Всего подписчиков: {total}"
    )
    for organizer_id in sorted(_organizers):
        try:
            await bot.send_message(organizer_id, admin_note, parse_mode=ParseMode.HTML)
        except Exception:
            pass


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
    tz = db.event_tz(event)
    starts_local = db.from_utc_str(event["starts_at_utc"]).astimezone(tz)
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Отменить напоминание", callback_data=f"unsub:{event_id}")]
        ]
    )
    text = (
        f"✅ Вы подписаны на напоминание о событии\n\n"
        f"📌 <b>{html.escape(event['title'])}</b>\n"
        f"🕒 {starts_local:%d.%m.%Y %H:%M} ({html.escape(tz.key)})\n"
        f"Мы напишем за 60 и за 15 минут до начала.\n\n"
        f"🔒 Ваш ID хранится только до начала события и затем удаляется. "
        f"Подробнее — /privacy."
    )
    if not is_new:
        text = "ℹ️ Вы уже подписаны на это событие."
    await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)

    if is_new:
        await _notify_admins_new_subscription(message.bot, event)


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
    starts_local = db.from_utc_str(event["starts_at_utc"]).astimezone(db.event_tz(event))
    await message.answer_document(
        BufferedInputFile(ics_bytes, filename=f"{event_id}.ics"),
        caption=(
            f"📅 <b>{html.escape(event['title'])}</b>\n"
            f"🕒 {starts_local:%d.%m.%Y %H:%M} ({html.escape(db.event_tz(event).key)})\n"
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
        tz = db.event_tz(event)
        starts_local = db.from_utc_str(event["starts_at_utc"]).astimezone(tz)
        lines.append(f"📌 <b>{html.escape(event['title'])}</b>")
        lines.append(f"🕒 {starts_local:%d.%m.%Y %H:%M} ({html.escape(tz.key)})")
        if event["location"]:
            lines.append(f"📍 {html.escape(event['location'])}")
        lines.append("")
        keyboard_rows.append(
            [InlineKeyboardButton(text=f"🔕 Отменить: {event['title'][:32]}", callback_data=f"del:{event['id']}")]
        )
    keyboard_rows.append(
        [InlineKeyboardButton(text="📥 Скачать все одним .ics", callback_data="icsall")]
    )
    keyboard_rows.append(
        [InlineKeyboardButton(text="➕ Добавить напоминание", callback_data="sub:prompt")]
    )
    return "\n".join(lines).rstrip(), InlineKeyboardMarkup(inline_keyboard=keyboard_rows)


@router.callback_query(F.data == "icsall")
async def cb_ics_all(callback: CallbackQuery) -> None:
    """«📥 Скачать все»: один .ics-файл со всеми активными подписками."""
    await callback.answer()
    if callback.from_user is None or callback.message is None:
        return
    now = datetime.now(timezone.utc)
    events = [
        event
        for event in await db.get_user_subscriptions(callback.from_user.id)
        if db.from_utc_str(event["ends_at_utc"]) > now
    ]
    if not events:
        await callback.message.answer("😕 Нет активных событий, которые можно скачать.")
        return
    await callback.message.answer_document(
        BufferedInputFile(links.build_ics_multi(events), filename="my_events.ics"),
        caption=f"📅 Все ваши события ({len(events)}) в одном файле — откройте его в календаре.",
    )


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


# ---------- админ: список событий, правка и отмена ----------

EVENTS_PAGE_SIZE = 5  # блок события ~4 строки; 5 блоков гарантированно < 4096 символов


def _render_admin_events(
    events: list[dict],
    page: int = 0,
) -> tuple[str, InlineKeyboardMarkup | None]:
    if not events:
        return "📅 <b>Будущих событий нет.</b>\nОтправьте событие в формате шаблона, чтобы создать.", None

    page_count = max(1, -(-len(events) // EVENTS_PAGE_SIZE))
    page = max(0, min(page, page_count - 1))  # список мог уменьшиться между отрисовками
    chunk = events[page * EVENTS_PAGE_SIZE : (page + 1) * EVENTS_PAGE_SIZE]

    header = f"📅 <b>Будущие события ({len(events)})</b>"
    if page_count > 1:
        header += f" — стр. {page + 1}/{page_count}"
    lines = [header, ""]
    keyboard_rows: list[list[InlineKeyboardButton]] = []
    for offset, event in enumerate(chunk):
        index = page * EVENTS_PAGE_SIZE + offset + 1
        tz = db.event_tz(event)
        starts_local = db.from_utc_str(event["starts_at_utc"]).astimezone(tz)
        lines.append(
            f"{index}. 📌 <b>{html.escape(event['title'])}</b>"
            f"\n    🕒 {starts_local:%d.%m.%Y %H:%M} ({html.escape(tz.key)})"
            f"\n    👥 Подписались: <b>{event['subscribers']}</b>"
        )
        if event["location"]:
            lines.append(f"    📍 {html.escape(event['location'])}")
        lines.append("")
        keyboard_rows.append(
            [
                InlineKeyboardButton(
                    text=f"✏️ Изменить: {event['title'][:16]}",
                    callback_data=f"edit:{event['id']}",
                ),
                InlineKeyboardButton(
                    text=f"❌ Отменить: {event['title'][:16]}",
                    callback_data=f"cancel:{event['id']}",
                ),
            ]
        )
    if page_count > 1:
        nav_row: list[InlineKeyboardButton] = []
        if page > 0:
            nav_row.append(InlineKeyboardButton(text="← Назад", callback_data=f"evpage:{page - 1}"))
        if page < page_count - 1:
            nav_row.append(InlineKeyboardButton(text="Вперёд →", callback_data=f"evpage:{page + 1}"))
        keyboard_rows.append(nav_row)
    return "\n".join(lines).rstrip(), InlineKeyboardMarkup(inline_keyboard=keyboard_rows)


async def show_admin_events(target: Message | CallbackQuery, page: int = 0) -> None:
    # События общие: любой организатор видит все будущие события.
    events = await db.list_upcoming_events_with_counts(db.utcnow_str())
    text, markup = _render_admin_events(events, page)
    if isinstance(target, CallbackQuery):
        if target.message:
            try:
                await target.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
            except Exception:
                pass
    else:
        await target.answer(text, parse_mode=ParseMode.HTML, reply_markup=markup)


@router.callback_query(F.data.startswith("evpage:"))
async def cb_events_page(callback: CallbackQuery) -> None:
    """Пагинация админ-панели: «← Назад» / «Вперёд →»."""
    if not _is_admin(callback.from_user.id if callback.from_user else None):
        await callback.answer("Недействительная команда.", show_alert=True)
        return
    raw = callback.data.split(":", 1)[1] if callback.data else "0"
    try:
        page = int(raw)
    except ValueError:
        page = 0
    await show_admin_events(callback, page)
    await callback.answer()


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
    tz = db.event_tz(event)
    starts_local = db.from_utc_str(event["starts_at_utc"]).astimezone(tz)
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
                f"🕒 {starts_local:%d.%m.%Y %H:%M} ({html.escape(tz.key)})\n"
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
        tz = db.event_tz(event)
        starts_local = db.from_utc_str(event["starts_at_utc"]).astimezone(tz)
        cancel_text = (
            "❌ <b>Событие отменено</b>\n\n"
            f"📌 <b>{html.escape(event['title'])}</b>\n"
            f"🕒 {starts_local:%d.%m.%Y %H:%M} ({html.escape(tz.key)})\n\n"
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
        "📝 <b>Формат строки события</b> — поля через | : "
        "<code>ГГГГ-ММ-ДД ЧЧ:ММ | длительность | Название | Описание | Локация | ЧасовойПояс</code>\n",
        f"• Дата и время начала — обязательны, в часовом поясе бота ({html.escape(config.DEFAULT_TZ.key)});",
        "• Длительность в минутах — необязательна, по умолчанию 60;",
        "• Название — обязательно;",
        "• Описание и локация — необязательны;",
        "• Часовой пояс (шестое поле, например Europe/Berlin) — необязателен, "
        "по умолчанию берётся часовой пояс бота.\n",
        "Примеры:\n"
        "<code>2027-01-15 19:00 | 90 | Разбор проекта | Обсуждаем архитектуру | Онлайн</code>\n"
        "<code>2027-01-15 19:00 | Разбор проекта</code> — минимум: дата/время и название "
        "(длительность по умолчанию 60 мин).\n",
        "Подписчики получают напоминания за 60 и за 15 минут до начала "
        "и сообщение в момент старта.",
        "",
        f"{MY_MENU_TEXT} или /my — ваши подписки, выгрузка всех в .ics.\n"
        "🔒 /privacy — политика обработки данных.",
    ]
    is_admin = message.from_user is not None and _is_admin(message.from_user.id)
    if not _organizers:
        lines.append(
            "⚙️ Бот ещё не привязан ни к одному организатору — создание событий "
            "закрыто. Владельцу: возьмите код из ORGANIZER_CODE в .env на сервере "
            "и отправьте <code>/register код</code>. Дальнейших организаторов "
            "добавит уже зарегистрированный командой /invite."
        )
    elif is_admin:
        lines.append(
            f"{EVENTS_MENU_TEXT} или /events — список событий, счётчик подписчиков, "
            f"правка и отмена.\n{WIZARD_MENU_TEXT} — пошаговое создание события: "
            "сначала обязательные поля (дата/время и название), потом необязательные — "
            "с кнопками «Сохранить» и «Пропустить вопрос».\n\n"
            "👥 <b>Организаторы</b>\n"
            "• /invite — одноразовый код-приглашение для нового организатора (24 часа);\n"
            "• /invites — активные коды-приглашения;\n"
            "• /revoke код — отозвать приглашение;\n"
            "• /organizers — список организаторов; владелец может убрать приглашённых."
        )
    # Клавиатура меню возвращается и через /help — если пользователь очистил
    # историю, у него есть путь вернуть кнопки без /start.
    await message.answer("\n".join(lines), reply_markup=_user_menu_keyboard(is_admin))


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
    if message.from_user.id in _organizers:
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
                "Создавать события может только организатор бота — подробности: /whoami",
                parse_mode=ParseMode.HTML,
            )


def _not_admin_message(user_id: int) -> str:
    if not _organizers:
        return (
            "⛔️ Бот ещё не привязан ни к одному организатору, поэтому создавать события "
            "сейчас нельзя.\n\n"
            "Если вы владелец этого бота — зарегистрируйтесь: возьмите код из "
            "ORGANIZER_CODE в .env на сервере и отправьте <code>/register код</code>. "
            "Подробности: /help.\n\n"
            "💡 Либо разверните своего бота — это бесплатно и занимает пару минут:\n"
            f"📦 Репозиторий: <a href=\"{html.escape(REPO_URL, quote=True)}\">event-reminder-bot</a>\n"
            "📖 Инструкция: README → раздел «🚀 Быстрый запуск своего бота»\n\n"
            "Кстати, подписаться на напоминания вы можете уже сейчас — "
            "отправьте мне код события или ссылку <code>ev_...</code>, либо нажмите /my."
        )
    return (
        "⛔️ Вы не являетесь организатором этого бота, поэтому создавать события "
        "в нём нельзя.\n\n"
        f"🆔 Ваш Telegram ID: <code>{user_id}</code>\n"
        "Новых организаторов добавляет действующий: попросите его отправить "
        "команду /invite и прислать вам одноразовый код, затем отправьте "
        "<code>/register код</code>.\n\n"
        "💡 Разверните своего бота — это бесплатно и занимает пару минут:\n"
        f"📦 Репозиторий: <a href=\"{html.escape(REPO_URL, quote=True)}\">event-reminder-bot</a>\n"
        "📖 Инструкция: README → раздел «🚀 Быстрый запуск своего бота»\n\n"
        "Кстати, подписаться на напоминания вы можете уже сейчас — "
        "отправьте мне код события или ссылку <code>ev_...</code>, либо нажмите /my."
    )


@router.message(Command("whoami"))
async def cmd_whoami(message: Message) -> None:
    if message.from_user is None:
        return
    if _is_admin(message.from_user.id):
        await message.answer(
            f"✅ Вы организатор этого бота.\nВаш ID: <code>{message.from_user.id}</code>",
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
    await load_organizers()
    if _organizers:
        logger.info("Загружены организаторы: user_id=%s", sorted(_organizers))
    else:
        logger.warning(
            "Организатор ещё не зарегистрирован: события создавать нельзя. "
            "Владелец должен отправить боту /register <код из ORGANIZER_CODE>."
        )

    # Прокси (если задан) — для всех запросов к Telegram API.
    session = (
        AiohttpSession(proxy=config.TELEGRAM_PROXY) if config.TELEGRAM_PROXY else None
    )
    bot = Bot(
        token=config.BOT_TOKEN,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    me = await bot.get_me()
    BOT_USERNAME = me.username or ""
    scheduler_module.BOT_USERNAME = BOT_USERNAME
    if config.TELEGRAM_PROXY:
        # Логируем без логина и пароля прокси.
        safe_proxy = urlsplit(config.TELEGRAM_PROXY)
        logger.info(
            "Подключение к Telegram API через прокси %s://%s%s",
            safe_proxy.scheme,
            safe_proxy.hostname,
            f":{safe_proxy.port}" if safe_proxy.port else "",
        )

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