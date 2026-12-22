import asyncio
import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from html import escape
import logging
import os
import re
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
    ReplyParameters,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
import aiosqlite

logging.basicConfig(level=logging.INFO)

# ==============================================================================
# 1. НАСТРОЙКИ — ВПИШИТЕ СЮДА ЗНАЧЕНИЯ ИЗ КОМАНДЫ /id
# ==============================================================================

# Токен бота от @BotFather. НЕ ХРАНИТЕ ТОКЕН В КОДЕ — задайте переменную окружения:
#   Windows (cmd):   set BOT_TOKEN=123456:AA...
#   Linux / macOS:   export BOT_TOKEN=123456:AA...
BOT_TOKEN = os.getenv("BOT_TOKEN", "9090926124:AAHqAhwYi_QwziQt33pk5ki5niPIXwNmH0g").strip()

# Имя файла базы данных (для теста: "test_outsourcing.db", для работы: "outsourcing.db")
DB_PATH = os.getenv("DB_PATH", "outsourcing.db")

# Часовой пояс (для сроков диагностики и напоминаний)
TIMEZONE_NAME = os.getenv("BOT_TZ", "Asia/Novosibirsk")
TZ = ZoneInfo(TIMEZONE_NAME)

# Кнопка «Тест (1 мин)» показывается только в тестовой базе
TEST_MODE = "test" in os.path.basename(DB_PATH).lower()

# Удалять сообщения сотрудников и временные подсказки бота после обработки
CLEAN_PROCESSED_MESSAGES = True

# Telegram ID сотрудников/админов, которым разрешено согласовывать ремонты.
# Пример: APPROVER_USER_IDS: set[int] = {123456789, 987654321}
# Если оставить пустым set(), кнопки согласования доступны ВСЕМ (только для первого теста!).
APPROVER_USER_IDS: set[int] = set()

# ID чата для сводок и кнопок согласования с клиентом (Общее / Контроль).
# Если 0 — карточки согласования приходят туда же, где аутсорсер заполнил сводку
# (тогда аутсорсер сможет сам себе согласовать ремонт — для боевой работы укажите чат!).
CONTROL_CHAT_ID = 0
# Ветка в чате согласования (None — без веток / общая)
CONTROL_THREAD_ID: int | None = None

# --- РОЛИ И ПРАВА (Telegram user_id, узнать можно командой /id) ---
# Пустой список = без ограничений для этой роли. Админы могут нажимать любые кнопки.
ADMIN_USER_IDS: set[int] = set()
# Логисты: отправка в аутсорс, «Привёз аутсорсеру», «Доставлено на точку», панель и /digest
LOGISTICS_USER_IDS: set[int] = set()
# Сотрудники каждого аутсорсера (сводка, «Готово») указываются ниже в OUTSOURCERS_GROUPS → "user_ids"
# Согласующие (клиентская сторона) — в APPROVER_USER_IDS выше.

# --- НАПОМИНАНИЯ, ЭСКАЛАЦИИ И УТРЕННЯЯ СВОДКА ---
# В тестовой базе (в имени файла есть "test") 1 час = 1 минута, ночного режима нет.
QUIET_HOURS: tuple[int, int] | None = (22, 10)  # с 21:00 до 09:00 напоминания не шлём; None — выключить
DIAG_REPEAT_HOURS = 4.0           # как часто повторять напоминание аутсорсеру о просроченной диагностике
DIAG_MAX_REMINDERS = 6            # максимум напоминаний по одному заказу
DIAG_ESCALATE_AFTER_HOURS = 2.0   # через сколько после срока сообщить в чат логистики
CLIENT_REMIND_AFTER_HOURS = 3.0   # через сколько напомнить, что нет решения клиента
CLIENT_REMIND_REPEAT_HOURS = 6.0  # как часто повторять это напоминание
DIGEST_HOUR = 13                   # время утренней сводки и переотправки карточек «без решения клиента»
DIGEST_MINUTE = 0
DIGEST_MAX_PER_CATEGORY = 15      # сколько заказов показывать в каждой категории сводки
ALBUM_WAIT_SEC = 1.5              # сколько ждать остальные фото, когда прислали сразу несколько
MAX_PHOTOS = 10                   # максимум фото к одной сводке (Telegram: до 10 в альбоме)

# --- ГРУППА ЛОГИСТИКИ (форум с темами по точкам) ---
LOGISTICS_GROUP = {
    "chat_id": -1002272127813,  # chat_id группы логистики
    "threads": {
        "2552": 3,   # message_thread_id ветки точки 2552
        "2554": 5,   # message_thread_id ветки точки 2554
        "2555": 4,   # message_thread_id ветки точки 2555
        "2578": 2,   # message_thread_id ветки точки 2578
        "2867": 17017,  # message_thread_id ветки точки 2867 (2556)
    },
    "fallback_thread_id": None,  # запасная ветка (например # Общая), если для точки указан 0
}

# --- 4 АУТСОРСЕРА (впишите chat_id и message_thread_id веток по точкам) ---
# Аутсорсеры с chat_id = 0 считаются ненастроенными и скрыты из кнопок выбора.
OUTSOURCERS_GROUPS = {
    "gsmpro": {
        "title": "GSM-Pro/Pedant",
        "user_ids": set(),  # Telegram ID сотрудников аутсорсера (пусто = без ограничений)
        "chat_id": -1002221279394,  # chat_id группы GSM-Pro
        "has_topics": True,         # True = группа с темами
        "threads": {
            "2552": 4,
            "2554": 419,
            "2555": 3,
            "2578": 2,
            "2867": 10760,
        },
        "fallback_thread_id": None,
    },
    "doctormobile": {
        "title": "Doctor mobile",
        "user_ids": set(),
        "chat_id": -1004439178689,  # chat_id группы Doctor mobile
        "has_topics": True,
        "threads": {
            "2552": 2,
            "2554": 3,
            "2555": 4,
            "2578": 5,
            "2867": 6,
        },
        "fallback_thread_id": None,
    },
    "denis": {
        "title": "Денис (Ноутбуки/ТВ)",
        "user_ids": set(),
        "chat_id": -1004335119531,  # chat_id группы Дениса
        "has_topics": True,
        "threads": {
            "2552": 3,
            "2554": 5,
            "2555": 7,
            "2578": 11,
            "2867": 9,
        },
        "fallback_thread_id": None,
    },
    "alexander": {
        "title": "Александр.Ф.",
        "user_ids": set(),
        "chat_id": -1003503937121,  # chat_id группы Александра
        "has_topics": False,      # False = обычная группа без тем (threads не нужны)
    },
}

# Адреса и подписи для точек (определяются автоматически по первым 4 цифрам заказа).
# Если заказы бывают с префиксом 2556 — добавьте "2556" сюда и в threads выше.
POINTS: dict[str, str] = {
    "2552": "2552 (Красный проспект, 70)",
    "2554": "2554 (Фрунзе, 238)",
    "2555": "2555 (Военная, 5)",
    "2578": "2578 (Дуси Ковальчук, 260)",
    "2867": "2867 / 2556 (Проспект Дзержинского, 2/2)",
}

# ==============================================================================
# 2. ДАЛЬШЕ КОД МЕНЯТЬ НЕ НУЖНО — ОН САМ ПОДХВАТИТ ВАШИ НАСТРОЙКИ
# ==============================================================================


@dataclass(frozen=True)
class OutsourcerConfig:
    key: str
    title: str
    chat_id: int
    has_topics: bool
    point_threads: dict[str, int] = field(default_factory=dict)
    fallback_thread_id: int | None = None
    user_ids: frozenset[int] = field(default_factory=frozenset)


OUTSOURCERS: dict[str, OutsourcerConfig] = {
    key: OutsourcerConfig(
        key=key,
        title=raw["title"],
        chat_id=int(raw["chat_id"]),
        has_topics=bool(raw.get("has_topics", False)),
        point_threads={k: int(v) for k, v in raw.get("threads", {}).items()},
        fallback_thread_id=raw.get("fallback_thread_id"),
        user_ids=frozenset(int(x) for x in raw.get("user_ids", ())),
    )
    for key, raw in OUTSOURCERS_GROUPS.items()
}

LOGISTICS_CHAT_ID = int(LOGISTICS_GROUP["chat_id"])
LOGISTICS_POINT_THREADS: dict[str, int] = {k: int(v) for k, v in LOGISTICS_GROUP.get("threads", {}).items()}
LOGISTICS_FALLBACK_THREAD: int | None = LOGISTICS_GROUP.get("fallback_thread_id")

# Регулярки строятся из POINTS — добавили точку в POINTS, и она подхватилась везде.
_POINT_ALT = "|".join(re.escape(p) for p in POINTS)
ORDER_ID_RE = re.compile(rf"(?<![\w-])(?:{_POINT_ALT})-\d{{1,20}}(?!\w)")
ORDER_FULL_RE = re.compile(rf"(?:{_POINT_ALT})-\d{{1,20}}")
_DASHES_RE = re.compile(r"[\u2010-\u2015\u2212]")  # разные «длинные тире» с телефонной клавиатуры

# Цена с валютой: 3500р, 3500 р., 4000 ₽, 3 500 руб, 3500 рублей, 3500,50 р, 3.5к, 5 тыс
PRICE_RE = re.compile(
    r"(?i)(?<![\w.,-])(?:\d{1,3}(?:[ \u00a0]\d{3})+|\d+)(?:[.,]\d+)?\s*"
    r"(?:₽|руб(?:л(?:ь|я|ей))?\.?|тыс\.?|[рkк]\.?)(?!\w)"
)
# Число без валюты (3800) — считаем ценой, только если человек сам заполняет сводку.
# Не трогаем объёмы и характеристики: 512 Гб, 5000 мАч, 144 Гц и т.п.
BARE_PRICE_RE = re.compile(
    r"(?i)(?<![\w.,/-])\d{3,6}(?![\w-])"
    r"(?!\s*(?:гб|gb|мб|mb|тб|tb|гц|мгц|ghz|mhz|вт|w|мач|mah|мм|см|кг|дюйм|[\"″])(?![а-яёa-z]))"
)
# Срок: 2-3 дня, 1 день, 3-5 рабочих дней, неделя, месяц, пару дней, полдня, завтра, до пятницы, до 25.12
_ETA_UNIT = (
    r"(?:дн(?:я|ей|и)?|день|сут(?:ок|ки|ка)?|час(?:а|ов|ы)?|мин(?:ут[а-яё]*|\.)?|"
    r"недел(?:я|и|ю|ь)|месяц(?:а|ев)?|ч|д)"
)
ETA_RE = re.compile(
    r"(?i)(?<![\w])(?:"
    rf"\d{{1,3}}(?:\s*[-–—]\s*\d{{1,3}})?\s*(?:рабоч[а-яё]*\s+|раб\.\s*)?{_ETA_UNIT}"
    rf"|(?:пару|пара|несколько|пол)\s*{_ETA_UNIT}"
    r"|полчаса|недел[яюи]|месяц(?:а|ев)?|завтра|послезавтра|сегодня"
    r"|до\s+(?:конца\s+недели|\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?|понедельника|вторника|среды|четверга|пятницы|субботы|воскресенья)"
    r")(?![\w])"
)
# Слова-«хвосты», которые остаются в описании после вырезания цены и срока («… зч ждать»)
_DANGLING_RE = re.compile(
    r"(?i)(?:[\s,.;:—–-]+(?:ждать|ждём|ждем|около|примерно|срок|цена|стоимость|за|по|до|на|в|и))+[\s,.;:—–-]*$"
)
READY_RE = re.compile(r"\bготов(?:а|о|ы)?\b")
APPROVE_RE = re.compile(r"\bсогласован(?:а|о|ы)?\b")
REJECT_RE = re.compile(r"\bотказ\b")
NEGATION_RE = re.compile(r"(?i)\bне\s+(?:готов|согласован)")

STAGE_LABELS: dict[str, str] = {
    "in_logistics_to_out": "🚚 едет в аутсорс",
    "diag_wait": "⏳ на диагностике",
    "quote_sent": "🧾 ждёт согласования",
    "approved": "🛠 в ремонте (согласован)",
    "rejected": "❌ отказ",
    "clarification": "❓ нужны разъяснения",
    "ready": "📦 готов (ждёт возврат)",
    "done": "🏁 возвращён на точку",
}

DECISION_STAGES = ("quote_sent", "clarification")          # на этих этапах можно принимать решение
EDITABLE_QUOTE_STAGES = ("diag_wait", "quote_sent", "clarification", "approved", "rejected")
NO_REPAIR_STAGES = ("diag_wait", "quote_sent", "clarification")  # когда доступна кнопка «Без ремонта»
NO_REPAIR_REASONS = {
    "zch": "Нет запчастей",
    "norepair": "Не ремонтопригоден",
    "nofault": "Неисправность не подтвердилась",
}
# Служебные сообщения бота живут только пока актуальны (тип → этапы, на которых он нужен)
PING_KINDS_BY_STAGE: dict[str, tuple[str, ...]] = {
    "diag_wait": ("diag", "escalation"),
    "quote_sent": ("client",),
    "clarification": ("clarify", "clarify_wait"),
    "approved": ("decision",),
    "rejected": ("decision",),
}

router = Router()
scheduler = AsyncIOScheduler(timezone=TIMEZONE_NAME)

_order_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
_background_tasks: set[asyncio.Task] = set()


def order_lock(order_id: str) -> asyncio.Lock:
    """Блокировка на заказ: защита от двойных нажатий и гонок между обработчиками."""
    return _order_locks[order_id]


class SendOutStates(StatesGroup):
    choosing_outsourcer = State()
    choosing_diag_hours = State()
    waiting_order_numbers = State()


class QuoteStates(StatesGroup):
    waiting_work_scope = State()
    waiting_price = State()
    waiting_eta = State()


class ClarifyStates(StatesGroup):
    waiting_text = State()


class NoRepairStates(StatesGroup):
    waiting_reason = State()


# ------------------------------------------------------------------------------
# Вспомогательные функции
# ------------------------------------------------------------------------------


def now() -> datetime:
    return datetime.now(TZ)


def parse_dt(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=TZ)


def esc(value: object) -> str:
    """Экранирование пользовательского текста для HTML parse_mode."""
    return escape(str(value), quote=False)


def clip(value: str | None, limit: int) -> str:
    value = (value or "").strip()
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


def is_admin(user_id: int | None) -> bool:
    return bool(user_id and user_id in ADMIN_USER_IDS)


def is_approver(user_id: int | None) -> bool:
    if not APPROVER_USER_IDS:
        return True
    return bool(user_id and user_id in APPROVER_USER_IDS) or is_admin(user_id)


def is_listed_approver(user_id: int | None) -> bool:
    return bool(user_id and user_id in APPROVER_USER_IDS) or is_admin(user_id)


def can_logistics(user_id: int | None) -> bool:
    if not LOGISTICS_USER_IDS:
        return True
    return bool(user_id and user_id in LOGISTICS_USER_IDS) or is_admin(user_id)


def can_outsourcer(user_id: int | None, order: dict) -> bool:
    """Сотрудник того аутсорсера, у которого сейчас заказ."""
    cfg = OUTSOURCERS.get(order["outsourcer_key"])
    if not cfg or not cfg.user_ids:
        return True
    return bool(user_id and user_id in cfg.user_ids) or is_admin(user_id)


def can_use_panel(user_id: int | None) -> bool:
    staff = LOGISTICS_USER_IDS | APPROVER_USER_IDS | ADMIN_USER_IDS
    if not staff:
        return True
    return bool(user_id and user_id in staff)


def actor_name(user) -> str:
    """Как подписать человека в карточке и истории."""
    if user is None:
        return ""
    name = getattr(user, "full_name", None) or getattr(user, "username", None)
    return str(name) if name else str(getattr(user, "id", ""))


def uid_of(callback: CallbackQuery) -> int | None:
    return callback.from_user.id if callback.from_user else None


async def denied(callback: CallbackQuery, allowed: bool, who: str) -> bool:
    """True — доступа нет (пользователю уже показано сообщение)."""
    if allowed:
        return False
    await callback.answer(f"Эта кнопка — для {who}", show_alert=True)
    return True


def span(hours: float) -> timedelta:
    """Интервал в «рабочих» часах; в тестовой базе 1 час = 1 минута."""
    return timedelta(minutes=hours) if TEST_MODE else timedelta(hours=hours)


def is_quiet_time(moment: datetime) -> bool:
    if TEST_MODE or not QUIET_HOURS:
        return False
    start, end = QUIET_HOURS
    hour = moment.hour
    return (hour >= start or hour < end) if start > end else (start <= hour < end)


def fmt_age(delta: timedelta) -> str:
    minutes = max(int(delta.total_seconds() // 60), 0)
    days, rest = divmod(minutes, 1440)
    hours, mins = divmod(rest, 60)
    if days:
        return f"{days} д {hours} ч"
    if hours:
        return f"{hours} ч {mins} мин" if mins else f"{hours} ч"
    return f"{mins} мин"


def stage_since(order: dict) -> datetime:
    return parse_dt(order.get("stage_changed_at") or order["updated_at"])


def message_link(chat_id: int | None, message_id: int | None) -> str | None:
    """Ссылка на сообщение (работает для супергрупп)."""
    if not chat_id or not message_id:
        return None
    raw = str(chat_id)
    if raw.startswith("-100"):
        return f"https://t.me/c/{raw[4:]}/{message_id}"
    return None


def extract_message_content(message: Message) -> tuple[str, str | None]:
    text = (message.text or message.caption or "").strip()
    photo_id = message.photo[-1].file_id if message.photo else None
    return text, photo_id


@dataclass
class Content:
    text: str
    photos: list[str]
    message_ids: list[int]


_album_buffer: dict[tuple[int, str], list[tuple[int, str | None, str]]] = {}


async def read_content(message: Message) -> Content | None:
    """Текст и фото сообщения. Несколько фото, отправленные разом (альбом), Telegram присылает отдельными
    сообщениями — здесь они собираются в одно: первое сообщение обрабатывает весь альбом, остальные
    получают None (их обрабатывать не нужно)."""
    text, photo_id = extract_message_content(message)
    group_id = getattr(message, "media_group_id", None)
    if not group_id:
        return Content(text, [photo_id] if photo_id else [], [message.message_id])

    key = (message.chat.id, str(group_id))
    items = _album_buffer.get(key)
    if items is not None:  # альбом уже собирает другое сообщение
        items.append((message.message_id, photo_id, text))
        return None

    items = [(message.message_id, photo_id, text)]
    _album_buffer[key] = items
    await asyncio.sleep(ALBUM_WAIT_SEC)
    items = sorted(_album_buffer.pop(key, items), key=lambda item: item[0])
    return Content(
        text=next((t for _, _, t in items if t), ""),
        photos=[p for _, p, _ in items if p][:MAX_PHOTOS],
        message_ids=[m for m, _, _ in items],
    )


async def delete_ids(bot: Bot, chat_id: int, message_ids: list[int]) -> None:
    for message_id in message_ids:
        await safe_delete_by_id(bot, chat_id, message_id)


def photos_of(order: dict) -> list[str]:
    if order.get("photo_ids"):
        try:
            return list(json.loads(order["photo_ids"]))
        except ValueError:
            pass
    return [order["photo_file_id"]] if order.get("photo_file_id") else []


def thread_of(message: Message | None) -> int | None:
    """Ветка сообщения — только если это действительно форумная тема."""
    if message is not None and getattr(message, "is_topic_message", False):
        return message.message_thread_id
    return None


def configured_outsourcers() -> dict[str, OutsourcerConfig]:
    return {key: cfg for key, cfg in OUTSOURCERS.items() if cfg.chat_id}


def normalize_order_token(token: str) -> str:
    return _DASHES_RE.sub("-", token.strip())


async def safe_delete(message: Message | None) -> None:
    if not message or not CLEAN_PROCESSED_MESSAGES:
        return
    try:
        await message.delete()
    except Exception as exc:
        logging.debug("Не удалось удалить сообщение %s: %s", message.message_id, exc)


async def safe_delete_by_id(bot: Bot, chat_id: int | None, message_id: int | None) -> None:
    if not chat_id or not message_id or not CLEAN_PROCESSED_MESSAGES:
        return
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception as exc:
        logging.debug("Не удалось удалить сообщение %s в чате %s: %s", message_id, chat_id, exc)


async def remove_message(bot: Bot, chat_id: int | None, message_id: int | None) -> None:
    """Удаляет карточку/подсказку с кнопками (независимо от CLEAN_PROCESSED_MESSAGES).
    Если удалить нельзя — хотя бы убирает кнопки, чтобы не оставались «мёртвые»."""
    if not chat_id or not message_id:
        return
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
        return
    except Exception as exc:
        logging.debug("Не удалось удалить %s в %s: %s", message_id, chat_id, exc)
    try:
        await bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=None)
    except Exception:
        pass


async def drop_callback_message(bot: Bot, callback: CallbackQuery) -> None:
    if callback.message:
        await remove_message(bot, callback.message.chat.id, callback.message.message_id)


async def send_in_chat(
    bot: Bot,
    source: Message,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message:
    """Отправка в тот же чат/ветку, где находится source (работает и для «устаревших» сообщений)."""
    return await bot.send_message(
        chat_id=source.chat.id,
        message_thread_id=thread_of(source),
        text=text,
        reply_markup=reply_markup,
    )


async def temp_notice(bot: Bot, chat_id: int, thread_id: int | None, text: str, delay: float = 8.0) -> None:
    """Короткое уведомление, которое само удаляется."""
    try:
        sent = await bot.send_message(chat_id=chat_id, message_thread_id=thread_id, text=text)
    except Exception as exc:
        logging.debug("Не удалось отправить уведомление: %s", exc)
        return

    async def _cleanup() -> None:
        await asyncio.sleep(delay)
        await remove_message(bot, chat_id, sent.message_id)

    task = asyncio.create_task(_cleanup())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def notice(bot: Bot, source: Message, text: str, delay: float = 8.0) -> None:
    await temp_notice(bot, source.chat.id, thread_of(source), text, delay)


# ------------------------------------------------------------------------------
# Клавиатуры
# ------------------------------------------------------------------------------


def main_panel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🚚 Отправить в аутсорс", callback_data="menu:send_out")],
            [
                InlineKeyboardButton(text="📋 В работе", callback_data="menu:in_work"),
                InlineKeyboardButton(text="⏰ Просрочена диагностика", callback_data="menu:overdue"),
            ],
            [
                InlineKeyboardButton(text="📦 Ждут возврата", callback_data="menu:ready_return"),
                InlineKeyboardButton(text="🔎 Фильтры", callback_data="menu:filters"),
            ],
        ]
    )


def filters_menu_keyboard() -> InlineKeyboardMarkup:
    point_buttons = [
        InlineKeyboardButton(text=f"📍 {code}", callback_data=f"filter:point:{code}")
        for code in POINTS
    ]
    out_buttons = [
        InlineKeyboardButton(text=f"🛠 {cfg.title}", callback_data=f"filter:out:{key}")
        for key, cfg in configured_outsourcers().items()
    ]
    rows: list[list[InlineKeyboardButton]] = [
        point_buttons[i : i + 3] for i in range(0, len(point_buttons), 3)
    ]
    for btn in out_buttons:
        rows.append([btn])
    rows.append([InlineKeyboardButton(text="↩️ В меню", callback_data="menu:back_panel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def outsourcer_choice_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=cfg.title, callback_data=f"pick_out:{key}")]
        for key, cfg in configured_outsourcers().items()
    ]
    rows.append([InlineKeyboardButton(text="✖️ Отмена", callback_data="menu:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def reassign_outsourcer_keyboard(order_id: str) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=f"🔄 {cfg.title}", callback_data=f"reassign_pick:{order_id}:{key}")]
        for key, cfg in configured_outsourcers().items()
    ]
    rows.append([InlineKeyboardButton(text="✖️ Отмена", callback_data=f"reassign_cancel:{order_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def diag_hours_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(text="⏱ 2 часа", callback_data="pick_hrs:2"),
            InlineKeyboardButton(text="⏱ 4 часа", callback_data="pick_hrs:4"),
        ],
        [
            InlineKeyboardButton(text="⏱ 12 часов", callback_data="pick_hrs:12"),
            InlineKeyboardButton(text="⏱ 24 часа", callback_data="pick_hrs:24"),
        ],
    ]
    if TEST_MODE:
        rows.append([InlineKeyboardButton(text="🧪 Тест (1 мин)", callback_data="pick_hrs:0.02")])
    rows.append(
        [
            InlineKeyboardButton(text="↩️ Назад", callback_data="back:send_out_outsourcer"),
            InlineKeyboardButton(text="✖️ Отмена", callback_data="menu:cancel"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def enter_orders_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="↩️ Назад к сроку", callback_data="back:send_out_hours"),
                InlineKeyboardButton(text="✖️ Отмена", callback_data="menu:cancel"),
            ]
        ]
    )


def logistics_pickup_keyboard(order_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Привёз аутсорсеру", callback_data=f"delivered_out:{order_id}")],
            [
                InlineKeyboardButton(text="🔄 Сменить аутсорсера", callback_data=f"reassign_start:{order_id}"),
                InlineKeyboardButton(text="↩️ Отменить", callback_data=f"undo_pickup:{order_id}"),
            ],
        ]
    )


def undo_delivered_keyboard(order_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔄 Сменить аутсорсера", callback_data=f"reassign_start:{order_id}"),
                InlineKeyboardButton(text="↩️ Вернуть в доставку", callback_data=f"undo_delivered:{order_id}"),
            ],
        ]
    )


def decision_rows(order_id: str, no_repair: bool) -> list[list[InlineKeyboardButton]]:
    """Кнопки решения клиентской стороны."""
    if no_repair:
        return [
            [InlineKeyboardButton(text="✅ Подтвердить возврат без ремонта", callback_data=f"appr:{order_id}:norepair")],
            [InlineKeyboardButton(text="❓ Требуются разъяснения", callback_data=f"appr:{order_id}:clarification")],
        ]
    return [
        [
            InlineKeyboardButton(text="✅ Согласован", callback_data=f"appr:{order_id}:approved"),
            InlineKeyboardButton(text="❌ Отказ", callback_data=f"appr:{order_id}:rejected"),
        ],
        [InlineKeyboardButton(text="❓ Требуются разъяснения", callback_data=f"appr:{order_id}:clarification")],
    ]


def service_order_keyboard(
    order_id: str, stage: str, merged: bool = False, no_repair: bool = False
) -> InlineKeyboardMarkup | None:
    """Кнопки карточки у аутсорсера зависят от этапа.
    merged=True — согласование идёт в этом же чате: кнопки решения клиента добавляются на ту же карточку."""
    if stage == "done":
        return None
    if stage == "ready":
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="↩️ Вернуть в работу", callback_data=f"undo_ready:{order_id}")],
            ]
        )
    rows: list[list[InlineKeyboardButton]] = []
    if merged:
        if stage in DECISION_STAGES:
            rows.extend(decision_rows(order_id, no_repair))
        elif stage in ("approved", "rejected"):
            rows.append(
                [InlineKeyboardButton(text="↩️ Ошибка, изменить решение", callback_data=f"reopen_appr:{order_id}")]
            )
    rows.append(
        [
            InlineKeyboardButton(text="📋 Сводка / Изменить", callback_data=f"quote:{order_id}"),
            InlineKeyboardButton(text="📦 Готово", callback_data=f"ready:{order_id}"),
        ]
    )
    last_row: list[InlineKeyboardButton] = []
    if stage in NO_REPAIR_STAGES:
        last_row.append(InlineKeyboardButton(text="🚫 Без ремонта", callback_data=f"norep:{order_id}"))
    last_row.append(InlineKeyboardButton(text="🔄 Сменить аутсорсера", callback_data=f"reassign_start:{order_id}"))
    rows.append(last_row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def no_repair_reasons_keyboard(order_id: str) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=text, callback_data=f"norep_r:{order_id}:{code}")]
        for code, text in NO_REPAIR_REASONS.items()
    ]
    rows.append([InlineKeyboardButton(text="✏️ Другая причина", callback_data=f"norep_r:{order_id}:other")])
    rows.append([InlineKeyboardButton(text="✖️ Отмена", callback_data=f"norep_cancel:{order_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def approval_keyboard(order_id: str, no_repair: bool = False) -> InlineKeyboardMarkup:
    rows = decision_rows(order_id, no_repair)
    rows.append([InlineKeyboardButton(text="✏️ Изменить сводку", callback_data=f"quote:{order_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def reopen_approval_keyboard(order_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="↩️ Ошибка, изменить решение", callback_data=f"reopen_appr:{order_id}")],
        ]
    )


def control_keyboard(order_id: str, stage: str, no_repair: bool = False) -> InlineKeyboardMarkup | None:
    if stage in DECISION_STAGES:
        return approval_keyboard(order_id, no_repair)
    if stage in ("approved", "rejected"):
        return reopen_approval_keyboard(order_id)
    return None


def force_ready_keyboard(order_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⚠️ Всё равно в логистику", callback_data=f"force_ready:{order_id}"),
                InlineKeyboardButton(text="↩️ Назад", callback_data=f"cancel_ready:{order_id}"),
            ]
        ]
    )


def logistics_return_keyboard(order_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🏁 Доставлено на точку", callback_data=f"returned:{order_id}")],
            [InlineKeyboardButton(text="↩️ Ошибка готовности (вернуть)", callback_data=f"undo_ready:{order_id}")],
        ]
    )


def reopen_returned_keyboard(order_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="↩️ Ошибка, вернуть на доставку", callback_data=f"undo_returned:{order_id}")],
        ]
    )


# ------------------------------------------------------------------------------
# Разбор текста
# ------------------------------------------------------------------------------


def extract_point_code(order_id: str) -> str | None:
    normalized = order_id.strip()
    if not ORDER_FULL_RE.fullmatch(normalized):
        return None
    return normalized.split("-", maxsplit=1)[0]


def find_order_id_in_message(message: Message) -> str | None:
    for candidate in (message.text, message.caption):
        if candidate:
            m = ORDER_ID_RE.search(candidate)
            if m:
                return m.group(0)
    if message.reply_to_message:
        for candidate in (message.reply_to_message.text, message.reply_to_message.caption):
            if candidate:
                m = ORDER_ID_RE.search(candidate)
                if m:
                    return m.group(0)
    return None


def normalize_price(value: str) -> str:
    """«3800» → «3800 ₽» (если валюта не указана)."""
    v = value.strip()
    return f"{v} ₽" if re.fullmatch(r"\d[\d\s.,]*", v) else v


def quote_has_signal(text: str, allow_bare_price: bool = False) -> bool:
    return bool(
        PRICE_RE.search(text) or ETA_RE.search(text) or (allow_bare_price and BARE_PRICE_RE.search(text))
    )


def _overlap(a: re.Match, b: re.Match) -> bool:
    return a.start() < b.end() and b.start() < a.end()


def parse_one_line_quote(raw_text: str, allow_bare_price: bool = False) -> tuple[str, str, str]:
    text = raw_text.strip()
    price_match = PRICE_RE.search(text)
    eta_match = ETA_RE.search(text)
    if price_match and eta_match and _overlap(price_match, eta_match):
        eta_match = None  # совпадения пересеклись — срок не считаем, чтобы не испортить текст

    if not price_match and allow_bare_price:
        for m in reversed(list(BARE_PRICE_RE.finditer(text))):  # цена обычно ближе к концу строки
            if eta_match and _overlap(m, eta_match):
                continue
            price_match = m
            break

    price = normalize_price(price_match.group(0)) if price_match else "не указана"
    repair_eta = eta_match.group(0).strip() if eta_match else "не указан"

    work_part = text
    for m in sorted([x for x in (price_match, eta_match) if x is not None], key=lambda item: item.start(), reverse=True):
        work_part = work_part[: m.start()] + work_part[m.end():]
    work_scope = re.sub(r"[\s,|/]+", " ", work_part).strip(" ,.-;")
    work_scope = _DANGLING_RE.sub("", work_scope).strip(" ,.-;") or text
    return work_scope, price, repair_eta


# ------------------------------------------------------------------------------
# Маршрутизация в чаты
# ------------------------------------------------------------------------------


def resolve_outsourcer_thread_id(outsourcer: OutsourcerConfig, point_code: str | None) -> int | None:
    if not outsourcer.has_topics:
        return None
    if point_code and outsourcer.point_threads.get(point_code):
        return outsourcer.point_threads[point_code]
    return outsourcer.fallback_thread_id


def order_outsourcer_chat_id(order: dict) -> int:
    cfg = OUTSOURCERS.get(order["outsourcer_key"])
    return cfg.chat_id if cfg else 0


def approval_chat_ids(order: dict) -> set[int]:
    """Чаты, где разрешено согласовывать заказ текстом."""
    if CONTROL_CHAT_ID:
        return {CONTROL_CHAT_ID}
    ids = {order.get("control_chat_id"), order_outsourcer_chat_id(order)}
    return {i for i in ids if i}


def is_merged(order: dict) -> bool:
    """Согласование идёт в чате самого аутсорсера: одна карточка с кнопками решения."""
    cfg = OUTSOURCERS.get(order["outsourcer_key"])
    return bool(cfg and cfg.chat_id and (not CONTROL_CHAT_ID or CONTROL_CHAT_ID == cfg.chat_id))


def approval_target(order: dict) -> tuple[int, int | None, int | None]:
    """(chat_id, thread_id, message_id карточки), где сотрудники принимают решение клиента."""
    if is_merged(order):
        cfg = OUTSOURCERS[order["outsourcer_key"]]
        return cfg.chat_id, resolve_outsourcer_thread_id(cfg, order["point_code"]), order.get("outsourcer_msg_id")
    return CONTROL_CHAT_ID, CONTROL_THREAD_ID, order.get("control_msg_id")


async def safe_send_or_edit(
    bot: Bot,
    chat_id: int,
    text: str,
    thread_id: int | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
    photo_file_id: str | None = None,
    edit_message_id: int | None = None,
    edit_is_photo: bool = False,
    force_new: bool = False,
    label: str = "чат",
) -> tuple[int | None, bool]:
    """Обновляет существующую карточку или отправляет новую.
    Возвращает (message_id, это_фото). Если старую карточку отредактировать нельзя
    (удалена и т.п.) — отправляет новую, а не «теряет» заказ."""
    if not chat_id:
        logging.warning("Пропущена отправка в %s: chat_id не задан. Текст:\n%s", label, text)
        return edit_message_id, edit_is_photo

    try:
        if edit_message_id and not photo_file_id and not force_new:
            try:
                if edit_is_photo:
                    await bot.edit_message_caption(
                        chat_id=chat_id,
                        message_id=edit_message_id,
                        caption=text,
                        reply_markup=reply_markup,
                    )
                else:
                    await bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=edit_message_id,
                        text=text,
                        reply_markup=reply_markup,
                    )
                return edit_message_id, edit_is_photo
            except TelegramBadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    return edit_message_id, edit_is_photo
                logging.warning(
                    "Не удалось отредактировать карточку (%s, msg=%s): %s — отправляю новую",
                    label, edit_message_id, exc,
                )

        if photo_file_id:
            sent = await bot.send_photo(
                chat_id=chat_id,
                message_thread_id=thread_id if thread_id else None,
                photo=photo_file_id,
                caption=text,
                reply_markup=reply_markup,
            )
            new_id, is_photo = sent.message_id, True
        else:
            sent = await bot.send_message(
                chat_id=chat_id,
                message_thread_id=thread_id if thread_id else None,
                text=text,
                reply_markup=reply_markup,
            )
            new_id, is_photo = sent.message_id, False
    except Exception as exc:
        logging.error("Ошибка отправки/обновления в %s (chat_id=%s, thread_id=%s): %s", label, chat_id, thread_id, exc)
        return edit_message_id, edit_is_photo

    # Новая карточка отправлена успешно — только теперь убираем старую (без дублей)
    if edit_message_id and edit_message_id != new_id:
        await remove_message(bot, chat_id, edit_message_id)
    return new_id, is_photo


async def send_to_outsourcer(
    bot: Bot,
    outsourcer_key: str,
    point_code: str | None,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    photo_file_id: str | None = None,
    edit_message_id: int | None = None,
    edit_is_photo: bool = False,
    force_new: bool = False,
) -> tuple[int | None, bool]:
    cfg = OUTSOURCERS.get(outsourcer_key)
    if not cfg:
        return edit_message_id, edit_is_photo
    thread_id = resolve_outsourcer_thread_id(cfg, point_code)
    return await safe_send_or_edit(
        bot=bot,
        chat_id=cfg.chat_id,
        thread_id=thread_id,
        text=text,
        reply_markup=reply_markup,
        photo_file_id=photo_file_id,
        edit_message_id=edit_message_id,
        edit_is_photo=edit_is_photo,
        force_new=force_new,
        label=f"аутсорсер {cfg.title}",
    )


async def send_to_logistics(
    bot: Bot,
    point_code: str,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    edit_message_id: int | None = None,
    force_new: bool = False,
) -> tuple[int | None, bool]:
    thread_id = LOGISTICS_POINT_THREADS.get(point_code) or LOGISTICS_FALLBACK_THREAD
    return await safe_send_or_edit(
        bot=bot,
        chat_id=LOGISTICS_CHAT_ID,
        thread_id=thread_id,
        text=text,
        reply_markup=reply_markup,
        edit_message_id=edit_message_id,
        force_new=force_new,
        label=f"логистика (точка {point_code})",
    )


async def send_album(
    bot: Bot, chat_id: int, thread_id: int | None, photo_ids: list[str], reply_to: int | None
) -> list[int]:
    """Остальные фото заказа — альбомом под карточкой."""
    if not chat_id or not photo_ids:
        return []
    reply_params = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True) if reply_to else None
    thread = thread_id if thread_id else None
    try:
        if len(photo_ids) == 1:
            sent = await bot.send_photo(
                chat_id=chat_id, message_thread_id=thread, photo=photo_ids[0],
                caption="📎 Фото к карточке выше", reply_parameters=reply_params,
            )
            return [sent.message_id]
        media = [InputMediaPhoto(media=fid) for fid in photo_ids]
        media[0] = InputMediaPhoto(media=photo_ids[0], caption="📎 Фото к карточке выше")
        sent_list = await bot.send_media_group(
            chat_id=chat_id, message_thread_id=thread, media=media, reply_parameters=reply_params,
        )
        return [m.message_id for m in sent_list]
    except Exception as exc:
        logging.warning("Не удалось отправить фото-альбом в чат %s: %s", chat_id, exc)
        return []


async def remove_album(bot: Bot, order: dict) -> None:
    try:
        refs = json.loads(order.get("album_refs") or "[]")
    except ValueError:
        refs = []
    for chat_id, message_id in refs:
        await remove_message(bot, chat_id, message_id)
    if refs:
        await update_order_fields(order["order_id"], album_refs=None)


async def sync_album(bot: Bot, order_id: str) -> None:
    """Пересоздаёт альбом с остальными фото под актуальной карточкой (у аутсорсера и в чате согласования)."""
    order = await get_order(order_id)
    if not order:
        return
    await remove_album(bot, order)
    extra = photos_of(order)[1:]
    refs: list[list[int]] = []
    if extra:
        cfg = OUTSOURCERS.get(order["outsourcer_key"])
        targets: list[tuple[int, int | None, int | None]] = []
        if cfg and cfg.chat_id:
            targets.append(
                (cfg.chat_id, resolve_outsourcer_thread_id(cfg, order["point_code"]), order.get("outsourcer_msg_id"))
            )
        if not is_merged(order):
            chat_id, thread_id, reply_to = approval_target(order)
            if chat_id:
                targets.append((chat_id, thread_id, reply_to))
        for chat_id, thread_id, reply_to in targets:
            for message_id in await send_album(bot, chat_id, thread_id, extra, reply_to):
                refs.append([chat_id, message_id])
    await update_order_fields(order_id, album_refs=json.dumps(refs) if refs else None)


async def send_ping(
    bot: Bot,
    chat_id: int | None,
    thread_id: int | None,
    text: str,
    reply_to: int | None = None,
    order_id: str | None = None,
    kind: str | None = None,
) -> int | None:
    """Короткое уведомление (ответом на карточку). Правка карточки уведомления не даёт.
    Если указаны order_id и kind — сообщение запоминается и удаляется, когда теряет актуальность."""
    if not chat_id:
        return None
    reply_params = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True) if reply_to else None
    try:
        sent = await bot.send_message(
            chat_id=chat_id,
            message_thread_id=thread_id if thread_id else None,
            reply_parameters=reply_params,
            text=text,
        )
    except Exception as exc:
        logging.warning("Не удалось отправить уведомление в чат %s: %s", chat_id, exc)
        return None
    if order_id and kind:
        await add_ping(order_id, kind, chat_id, sent.message_id)
    return sent.message_id


async def ping_outsourcer(bot: Bot, order: dict, text: str, kind: str | None = None) -> int | None:
    """Уведомление аутсорсеру ответом на его карточку (без номера заказа — чтобы не плодить дубли в поиске)."""
    cfg = OUTSOURCERS.get(order["outsourcer_key"])
    if not cfg or not cfg.chat_id:
        return None
    return await send_ping(
        bot,
        cfg.chat_id,
        resolve_outsourcer_thread_id(cfg, order["point_code"]),
        text,
        reply_to=order.get("outsourcer_msg_id"),
        order_id=order["order_id"],
        kind=kind,
    )


# ------------------------------------------------------------------------------
# База данных
# ------------------------------------------------------------------------------


async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                order_id TEXT PRIMARY KEY,
                point_code TEXT NOT NULL,
                outsourcer_key TEXT NOT NULL,
                stage TEXT NOT NULL DEFAULT 'in_logistics_to_out',
                diag_hours REAL NOT NULL DEFAULT 4.0,
                diag_deadline TEXT,
                work_scope TEXT,
                price TEXT,
                repair_eta TEXT,
                clarification_note TEXT,
                photo_file_id TEXT,
                logistics_msg_id INTEGER,
                outsourcer_msg_id INTEGER,
                outsourcer_msg_is_photo INTEGER NOT NULL DEFAULT 0,
                control_msg_id INTEGER,
                control_msg_is_photo INTEGER NOT NULL DEFAULT 0,
                control_chat_id INTEGER,
                control_thread_id INTEGER,
                stage_before_ready TEXT,
                stage_changed_at TEXT,
                client_remind_at TEXT,
                diag_remind_count INTEGER NOT NULL DEFAULT 0,
                diag_last_remind_at TEXT,
                diag_escalated INTEGER NOT NULL DEFAULT 0,
                no_repair INTEGER NOT NULL DEFAULT 0,
                decision_note TEXT,
                photo_ids TEXT,
                album_refs TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS digests (
                key TEXT PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                sent_at TEXT NOT NULL
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS pings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        # Журнал действий — НИКОГДА не удаляется (история заказов нужна и через год)
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id TEXT NOT NULL,
                at TEXT NOT NULL,
                actor TEXT,
                text TEXT NOT NULL
            )
            """
        )
        await db.execute("CREATE INDEX IF NOT EXISTS idx_events_order ON events(order_id)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_pings_order ON pings(order_id)")
        cur = await db.execute("PRAGMA table_info(orders)")
        cols = {row[1] for row in await cur.fetchall()}
        migrations = {
            "diag_hours": "ALTER TABLE orders ADD COLUMN diag_hours REAL NOT NULL DEFAULT 4.0",
            "photo_file_id": "ALTER TABLE orders ADD COLUMN photo_file_id TEXT",
            "logistics_msg_id": "ALTER TABLE orders ADD COLUMN logistics_msg_id INTEGER",
            "outsourcer_msg_id": "ALTER TABLE orders ADD COLUMN outsourcer_msg_id INTEGER",
            "outsourcer_msg_is_photo": "ALTER TABLE orders ADD COLUMN outsourcer_msg_is_photo INTEGER NOT NULL DEFAULT 0",
            "control_msg_id": "ALTER TABLE orders ADD COLUMN control_msg_id INTEGER",
            "control_msg_is_photo": "ALTER TABLE orders ADD COLUMN control_msg_is_photo INTEGER NOT NULL DEFAULT 0",
            "control_chat_id": "ALTER TABLE orders ADD COLUMN control_chat_id INTEGER",
            "control_thread_id": "ALTER TABLE orders ADD COLUMN control_thread_id INTEGER",
            "stage_before_ready": "ALTER TABLE orders ADD COLUMN stage_before_ready TEXT",
            "stage_changed_at": "ALTER TABLE orders ADD COLUMN stage_changed_at TEXT",
            "client_remind_at": "ALTER TABLE orders ADD COLUMN client_remind_at TEXT",
            "diag_remind_count": "ALTER TABLE orders ADD COLUMN diag_remind_count INTEGER NOT NULL DEFAULT 0",
            "diag_last_remind_at": "ALTER TABLE orders ADD COLUMN diag_last_remind_at TEXT",
            "diag_escalated": "ALTER TABLE orders ADD COLUMN diag_escalated INTEGER NOT NULL DEFAULT 0",
            "no_repair": "ALTER TABLE orders ADD COLUMN no_repair INTEGER NOT NULL DEFAULT 0",
            "decision_note": "ALTER TABLE orders ADD COLUMN decision_note TEXT",
            "photo_ids": "ALTER TABLE orders ADD COLUMN photo_ids TEXT",
            "album_refs": "ALTER TABLE orders ADD COLUMN album_refs TEXT",
        }
        for col_name, sql in migrations.items():
            if col_name not in cols:
                await db.execute(sql)
        await db.commit()


async def create_order(order_id: str, point_code: str, outsourcer_key: str, diag_hours: float) -> None:
    """Создаёт заказ с чистого листа (для закрытого заказа — новый цикл без старых сообщений/цен)."""
    now_str = now().isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM orders WHERE order_id = ?", (order_id,))
        await db.execute(
            """
            INSERT INTO orders (order_id, point_code, outsourcer_key, stage, diag_hours, stage_changed_at, updated_at)
            VALUES (?, ?, ?, 'in_logistics_to_out', ?, ?, ?)
            """,
            (order_id, point_code, outsourcer_key, diag_hours, now_str, now_str),
        )
        await db.commit()


async def get_order(order_id: str) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,))
        row = await cur.fetchone()
        return dict(row) if row else None


async def update_order_fields(order_id: str, **fields) -> None:
    if not fields:
        return
    fields["updated_at"] = now().isoformat()
    if "stage" in fields:  # смена этапа запускает отсчёт заново
        fields.setdefault("stage_changed_at", fields["updated_at"])
        fields.setdefault("client_remind_at", None)
        if fields["stage"] == "diag_wait":
            fields.setdefault("diag_remind_count", 0)
            fields.setdefault("diag_last_remind_at", None)
            fields.setdefault("diag_escalated", 0)
    assignments = ", ".join(f"{k} = ?" for k in fields)
    values = list(fields.values()) + [order_id]
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(f"UPDATE orders SET {assignments} WHERE order_id = ?", values)
        await db.commit()


async def add_ping(order_id: str, kind: str, chat_id: int, message_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO pings (order_id, kind, chat_id, message_id, created_at) VALUES (?, ?, ?, ?, ?)",
            (order_id, kind, chat_id, message_id, now().isoformat()),
        )
        await db.commit()


async def clear_pings(
    bot: Bot,
    order_id: str,
    only_kinds: tuple[str, ...] | None = None,
    keep_kinds: tuple[str, ...] = (),
) -> None:
    """Удаляет служебные сообщения бота по заказу, которые потеряли актуальность."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT id, kind, chat_id, message_id FROM pings WHERE order_id = ?", (order_id,))
        rows = [dict(r) for r in await cur.fetchall()]
    victims = [
        r for r in rows
        if (only_kinds is None or r["kind"] in only_kinds) and r["kind"] not in keep_kinds
    ]
    if not victims:
        return
    for r in victims:
        await remove_message(bot, r["chat_id"], r["message_id"])
    async with aiosqlite.connect(DB_PATH) as db:
        for r in victims:
            await db.execute("DELETE FROM pings WHERE id = ?", (r["id"],))
        await db.commit()


async def log_event(order_id: str, actor: str | None, text: str) -> None:
    """Запись в журнал действий (кто, когда, что)."""
    try:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "INSERT INTO events (order_id, at, actor, text) VALUES (?, ?, ?, ?)",
                (order_id, now().isoformat(), actor or "", text),
            )
            await db.commit()
    except Exception:
        logging.exception("Не удалось записать событие %s", order_id)


async def get_events(order_id: str) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT at, actor, text FROM events WHERE order_id = ? ORDER BY id", (order_id,))
        return [dict(r) for r in await cur.fetchall()]


async def calc_diag_deadline(outsourcer_key: str, diag_hours: float, exclude_order_id: str | None = None) -> datetime:
    """Срок диагностики со ступенчатым сдвигом, если у аутсорсера уже есть заказы на диагностике."""
    query = "SELECT COUNT(*) FROM orders WHERE outsourcer_key = ? AND stage = 'diag_wait'"
    params: list[object] = [outsourcer_key]
    if exclude_order_id:
        query += " AND order_id != ?"
        params.append(exclude_order_id)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(query, params)
        active_diag_count = (await cur.fetchone())[0]
    step_delta = timedelta(seconds=20) if diag_hours < 0.1 else timedelta(minutes=12)
    return now() + timedelta(hours=diag_hours) + active_diag_count * step_delta


# ------------------------------------------------------------------------------
# Фоновый контроль: напоминания и эскалации
# ------------------------------------------------------------------------------


async def _check_diag(bot: Bot, order_id: str) -> None:
    """Просроченная диагностика: повторные напоминания аутсорсеру и эскалация в чат логистики."""
    async with order_lock(order_id):
        order = await get_order(order_id)
        if not order or order["stage"] != "diag_wait" or not order.get("diag_deadline"):
            return
        t = now()
        deadline = parse_dt(order["diag_deadline"])
        if t < deadline or is_quiet_time(t):
            return

        overdue = t - deadline
        count = int(order.get("diag_remind_count") or 0)
        last = parse_dt(order["diag_last_remind_at"]) if order.get("diag_last_remind_at") else None
        updates: dict[str, object] = {}

        if count == 0 or (last and count < DIAG_MAX_REMINDERS and t - last >= span(DIAG_REPEAT_HOURS)):
            if count == 0:
                text = (
                    "⏰ <b>Напоминание по диагностике</b>\n"
                    "Срок диагностики подошёл. Нажмите <b>«📋 Сводка / Изменить»</b> на карточке выше."
                )
            else:
                text = (
                    f"⏰ <b>Диагностика просрочена на {fmt_age(overdue)}</b>\n"
                    "Пришлите сводку: <b>«📋 Сводка / Изменить»</b> на карточке выше."
                )
            await clear_pings(bot, order_id, only_kinds=("diag",))  # предыдущее напоминание не копим
            if await ping_outsourcer(bot, order, text, kind="diag"):
                updates.update(diag_remind_count=count + 1, diag_last_remind_at=t.isoformat())

        if not order.get("diag_escalated") and overdue >= span(DIAG_ESCALATE_AFTER_HOURS):
            cfg = OUTSOURCERS.get(order["outsourcer_key"])
            title = esc(cfg.title if cfg else order["outsourcer_key"])
            thread = LOGISTICS_POINT_THREADS.get(order["point_code"]) or LOGISTICS_FALLBACK_THREAD
            sent = await send_ping(
                bot,
                LOGISTICS_CHAT_ID,
                thread,
                f"⚠️ <b>Аутсорсер {title} не прислал сводку</b> по заказу <code>{order['order_id']}</code> — "
                f"просрочка {fmt_age(overdue)}. Свяжитесь с ним.",
                reply_to=order.get("logistics_msg_id"),
                order_id=order_id,
                kind="escalation",
            )
            if sent:
                updates["diag_escalated"] = 1
                await log_event(order_id, "бот", f"Эскалация: диагностика просрочена на {fmt_age(overdue)}")

        if updates:
            await update_order_fields(order_id, **updates)


async def _check_client(bot: Bot, order_id: str) -> None:
    """Заказ ждёт решения клиента (или разъяснений от аутсорсера) — напоминаем."""
    async with order_lock(order_id):
        order = await get_order(order_id)
        if not order or order["stage"] not in DECISION_STAGES:
            return
        t = now()
        if is_quiet_time(t):
            return

        since = stage_since(order)
        last = parse_dt(order["client_remind_at"]) if order.get("client_remind_at") else None
        wait = span(CLIENT_REMIND_REPEAT_HOURS) if last else span(CLIENT_REMIND_AFTER_HOURS)
        if t - (last or since) < wait:
            return

        waited = fmt_age(t - since)
        if order["stage"] == "quote_sent":
            chat_id, thread_id, reply_to = approval_target(order)
            await clear_pings(bot, order_id, only_kinds=("client",))
            if order.get("no_repair"):
                hint = "Нажмите <b>«Подтвердить возврат без ремонта»</b> на карточке выше."
            else:
                hint = "Нажмите <b>«Согласован»</b> или <b>«Отказ»</b> на карточке выше."
            ok = await send_ping(
                bot,
                chat_id,
                thread_id,
                f"⏳ <b>Ждём решение клиента</b> — уже {waited}.\n{hint}",
                reply_to=reply_to,
                order_id=order_id,
                kind="client",
            )
        else:
            await clear_pings(bot, order_id, only_kinds=("clarify_wait",))
            ok = await ping_outsourcer(
                bot,
                order,
                f"❓ <b>Ждём ваши разъяснения</b> — уже {waited}.\n"
                "Нажмите <b>«📋 Сводка / Изменить»</b> на карточке выше.",
                kind="clarify_wait",
            )
        if ok:
            await update_order_fields(order_id, client_remind_at=t.isoformat())


async def watchdog_tick(bot: Bot) -> None:
    """Периодическая проверка всех заказов, которые чего-то ждут."""
    try:
        async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute(
                "SELECT order_id, stage FROM orders WHERE stage IN ('diag_wait', 'quote_sent', 'clarification')"
            )
            rows = await cur.fetchall()
        for order_id, stage in rows:
            try:
                if stage == "diag_wait":
                    await _check_diag(bot, order_id)
                else:
                    await _check_client(bot, order_id)
            except Exception:
                logging.exception("Ошибка проверки заказа %s", order_id)
    except Exception:
        logging.exception("Ошибка фонового контроля")


# ------------------------------------------------------------------------------
# Тексты карточек и синхронизация
# ------------------------------------------------------------------------------


def build_logistics_text(order: dict) -> str:
    cfg = OUTSOURCERS.get(order["outsourcer_key"])
    oname = esc(cfg.title if cfg else order["outsourcer_key"])
    point_label = esc(POINTS.get(order["point_code"], order["point_code"]))
    diag_hours = float(order.get("diag_hours") or 4.0)
    stage = order["stage"]

    if stage == "in_logistics_to_out":
        return (
            f"🚚 <b>Заявка логисту: отвезти в аутсорс</b>\n"
            f"Заказ: <code>{order['order_id']}</code>\n"
            f"Забрать с точки: <b>{point_label}</b>\n"
            f"Отвезти: <b>{oname}</b>\n"
            f"Срок диагностики после доставки: <b>{diag_hours:g} ч</b>\n\n"
            f"<i>Нажмите кнопку ниже, когда передадите устройство аутсорсеру:</i>"
        )
    if stage == "ready":
        return (
            f"📦 <b>Заявка логисту: забрать готовый заказ на точку</b>\n"
            f"Заказ: <code>{order['order_id']}</code>\n"
            f"Забрать у: <b>{oname}</b>\n"
            f"Отвезти на точку: <b>{point_label}</b>"
        )
    if stage == "done":
        return (
            f"🏁 <b>Заказ <code>{order['order_id']}</code> возвращён на точку {point_label}</b>\n"
            f"Аутсорсер: <b>{oname}</b>\n"
            f"Цикл аутсорса закрыт."
        )

    st_label = STAGE_LABELS.get(stage, stage)
    dl_text = ""
    if order.get("diag_deadline") and stage == "diag_wait":
        dl_text = f"\nКонтроль диагностики: <b>{parse_dt(order['diag_deadline']).strftime('%d.%m %H:%M')}</b>"
    return (
        f"✅ <b>Доставлено аутсорсеру ({oname})</b>\n"
        f"Заказ: <code>{order['order_id']}</code> | Точка: <b>{point_label}</b>\n"
        f"Текущий этап: <i>{st_label}</i>{dl_text}"
    )


def build_logistics_markup(order: dict) -> InlineKeyboardMarkup | None:
    oid = order["order_id"]
    stage = order["stage"]
    if stage == "in_logistics_to_out":
        return logistics_pickup_keyboard(oid)
    if stage == "ready":
        return logistics_return_keyboard(oid)
    if stage == "done":
        return reopen_returned_keyboard(oid)
    if stage == "diag_wait":
        return undo_delivered_keyboard(oid)
    return None  # в ремонте/согласовании кнопки логисту не нужны (нельзя случайно «вернуть в доставку»)


def build_outsourcer_card_text(order: dict, status_line: str | None = None) -> str:
    cfg = OUTSOURCERS.get(order["outsourcer_key"])
    oname = esc(cfg.title if cfg else order["outsourcer_key"])
    point_label = esc(POINTS.get(order["point_code"], order["point_code"]))
    st_label = esc(status_line) if status_line else STAGE_LABELS.get(order["stage"], order["stage"])

    lines = [
        f"🧾 <b>Карточка заказа <code>{order['order_id']}</code></b>",
        f"Аутсорсер: <b>{oname}</b>",
        f"Точка: <b>{point_label}</b>",
    ]
    if order.get("diag_deadline") and order["stage"] == "diag_wait":
        lines.append(
            f"Контроль диагностики: <b>{parse_dt(order['diag_deadline']).strftime('%d.%m %H:%M')}</b>"
        )
    if order.get("no_repair"):
        lines.append(f"🚫 <b>Без ремонта:</b> {esc(order.get('work_scope') or '—')}")
    elif order.get("work_scope") or order.get("price") or order.get("repair_eta"):
        lines.append(f"Что сделать: {esc(order.get('work_scope') or '—')}")
        lines.append(f"Стоимость работ: <b>{esc(order.get('price') or '—')}</b>")
        lines.append(f"Срок ремонта: <b>{esc(order.get('repair_eta') or '—')}</b>")
    if order.get("clarification_note"):
        lines.append(f"Разъяснения: <i>{esc(order['clarification_note'])}</i>")
    photo_count = len(photos_of(order))
    if photo_count > 1:
        lines.append(f"📎 Фото: {photo_count} (остальные ниже)")
    lines.append(f"Статус: <i>{st_label}</i>")
    if order.get("decision_note"):
        lines.append(f"🧑‍💼 <i>{esc(order['decision_note'])}</i>")
    return "\n".join(lines)


async def sync_logistics_card(bot: Bot, order_id: str, force_new: bool = False) -> None:
    order = await get_order(order_id)
    if not order:
        return
    msg_id, _ = await send_to_logistics(
        bot=bot,
        point_code=order["point_code"],
        text=build_logistics_text(order),
        reply_markup=build_logistics_markup(order),
        edit_message_id=order.get("logistics_msg_id"),
        force_new=force_new,
    )
    if msg_id and msg_id != order.get("logistics_msg_id"):
        await update_order_fields(order_id, logistics_msg_id=msg_id)


async def sync_order_cards(
    bot: Bot,
    order_id: str,
    status_line: str | None = None,
    fallback_chat_id: int | None = None,
    fallback_thread_id: int | None = None,
    update_control: bool = True,
    new_photo_file_id: str | None = None,
    new_control_photo_file_id: str | None = None,
    new_logistics_card: bool = False,
    resend_approval: bool = False,
    refresh_album: bool = False,
) -> None:
    """Единая точка обновления всех карточек заказа. Кнопки выбираются по этапу заказа."""
    order = await get_order(order_id)
    if not order:
        return

    stage = order["stage"]
    text = build_outsourcer_card_text(order, status_line)
    updates: dict[str, object] = {}

    # Если согласование идёт в чате самого аутсорсера — отдельная карточка не нужна:
    # кнопки согласования добавляются на единственную карточку заказа.
    out_cfg = OUTSOURCERS.get(order["outsourcer_key"])
    merged = is_merged(order)
    # Переотправка карточки согласования (чтобы поднять её вниз чата): новое сообщение, старое удаляется
    resend_out = resend_approval and merged
    out_photo = new_photo_file_id or (
        order.get("photo_file_id") if resend_out and order.get("outsourcer_msg_is_photo") else None
    )

    # --- Карточка у аутсорсера (всегда одна, обновляется на месте) ---
    out_msg_id, out_is_photo = await send_to_outsourcer(
        bot=bot,
        outsourcer_key=order["outsourcer_key"],
        point_code=order["point_code"],
        text=text,
        reply_markup=service_order_keyboard(order_id, stage, merged, bool(order.get("no_repair"))),
        photo_file_id=out_photo,
        edit_message_id=order.get("outsourcer_msg_id"),
        edit_is_photo=bool(order.get("outsourcer_msg_is_photo")),
        force_new=resend_out,
    )
    if out_msg_id and (
        out_msg_id != order.get("outsourcer_msg_id")
        or int(out_is_photo) != int(order.get("outsourcer_msg_is_photo") or 0)
    ):
        updates["outsourcer_msg_id"] = out_msg_id
        updates["outsourcer_msg_is_photo"] = int(out_is_photo)

    # --- Карточка согласования (Общее / Контроль) — только если это ДРУГОЙ чат ---
    if merged:
        if order.get("control_msg_id"):  # убираем дубль, оставшийся от прежней схемы
            await remove_message(bot, order.get("control_chat_id") or out_cfg.chat_id, order["control_msg_id"])
            updates.update(control_msg_id=None, control_msg_is_photo=0, control_chat_id=None, control_thread_id=None)
    elif update_control:
        if CONTROL_CHAT_ID:
            target_chat, target_thread = CONTROL_CHAT_ID, CONTROL_THREAD_ID
        elif order.get("control_chat_id"):
            target_chat, target_thread = order["control_chat_id"], order.get("control_thread_id")
        else:
            target_chat, target_thread = fallback_chat_id or 0, fallback_thread_id

        edit_ctrl_id = order.get("control_msg_id")
        # Карточка лежит в другом чате — редактировать её по этому message_id нельзя (id у чатов свои)
        if order.get("control_chat_id") and order["control_chat_id"] != target_chat:
            edit_ctrl_id = None

        ctrl_photo = new_control_photo_file_id or (
            order.get("photo_file_id") if resend_approval and order.get("control_msg_is_photo") else None
        )
        ctrl_id, ctrl_is_photo = await safe_send_or_edit(
            bot=bot,
            chat_id=target_chat,
            thread_id=target_thread,
            text=f"🔔 <b>Согласование:</b>\n{text}",
            reply_markup=control_keyboard(order_id, stage, bool(order.get("no_repair"))),
            photo_file_id=ctrl_photo,
            edit_message_id=edit_ctrl_id,
            edit_is_photo=bool(order.get("control_msg_is_photo")),
            force_new=resend_approval,
            label="чат согласования",
        )
        if ctrl_id and target_chat:
            updates["control_msg_id"] = ctrl_id
            updates["control_msg_is_photo"] = int(ctrl_is_photo)
            updates["control_chat_id"] = target_chat
            updates["control_thread_id"] = target_thread

    if updates:
        await update_order_fields(order_id, **updates)

    if refresh_album:
        await sync_album(bot, order_id)

    await sync_logistics_card(bot, order_id, force_new=new_logistics_card)
    # Служебные сообщения, которые к этому этапу уже не относятся, удаляем
    await clear_pings(bot, order_id, keep_kinds=PING_KINDS_BY_STAGE.get(stage, ()))


def format_orders_rows(rows: list, title: str, max_len: int = 3800) -> str:
    current = now()
    lines = [title]
    total = len(title)
    shown = 0
    for r in rows:
        cfg = OUTSOURCERS.get(r["outsourcer_key"])
        oname = esc(cfg.title if cfg else r["outsourcer_key"])
        st = STAGE_LABELS.get(r["stage"], r["stage"])
        extra = ""
        if r["diag_deadline"]:
            dl = parse_dt(r["diag_deadline"])
            overdue_mark = " ❗ПРОСРОЧЕНО" if (r["stage"] == "diag_wait" and dl <= current) else ""
            extra = f" | до {dl.strftime('%d.%m %H:%M')}{overdue_mark}"
        line = f"• <code>{r['order_id']}</code> → {oname} | {st}{extra}"
        if total + len(line) + 1 > max_len:
            lines.append(f"… и ещё {len(rows) - shown}")
            break
        lines.append(line)
        total += len(line) + 1
        shown += 1
    return "\n".join(lines)


# ------------------------------------------------------------------------------
# Команды и меню
# ------------------------------------------------------------------------------


@router.message(Command("start", "help", "panel"))
async def cmd_panel(message: Message) -> None:
    if not can_use_panel(message.from_user.id if message.from_user else None):
        return
    await message.answer(
        "<b>Пульт управления аутсорсом и логистикой</b>\n"
        "Закрепите это сообщение в нужной ветке, чтобы управлять заказами кнопками.\n\n"
        "• <code>/id</code> — показать ID текущего чата, ветки и вашего пользователя",
        reply_markup=main_panel_keyboard(),
    )


@router.message(Command("id"))
async def cmd_get_ids(message: Message) -> None:
    user_id = message.from_user.id if message.from_user else None
    await message.answer(
        f"chat_id: <code>{message.chat.id}</code>\n"
        f"message_thread_id: <code>{message.message_thread_id}</code>\n"
        f"user_id: <code>{user_id}</code>"
    )


@router.callback_query(F.data == "menu:back_panel")
async def cb_back_panel(callback: CallbackQuery) -> None:
    await callback.message.edit_text(
        "<b>Пульт управления аутсорсом и логистикой</b>\n"
        "Выберите действие или фильтр:",
        reply_markup=main_panel_keyboard(),
    )
    await callback.answer()


@router.callback_query(F.data == "menu:cancel")
async def cb_menu_cancel(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await drop_callback_message(bot, callback)
    await callback.answer("Отменено")


@router.callback_query(F.data == "menu:filters")
async def cb_open_filters(callback: CallbackQuery) -> None:
    await callback.message.edit_text(
        "🔎 <b>Выберите фильтр по точке или аутсорсеру:</b>",
        reply_markup=filters_menu_keyboard(),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("filter:"))
async def cb_apply_filter(callback: CallbackQuery, bot: Bot) -> None:
    _, kind, value = callback.data.split(":", maxsplit=2)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        if kind == "point":
            cur = await db.execute(
                "SELECT order_id, point_code, outsourcer_key, stage, diag_deadline FROM orders WHERE stage != 'done' AND point_code = ? ORDER BY updated_at DESC",
                (value,),
            )
            title = f"📍 <b>Заказы точки {esc(POINTS.get(value, value))}:</b>"
        else:
            cur = await db.execute(
                "SELECT order_id, point_code, outsourcer_key, stage, diag_deadline FROM orders WHERE stage != 'done' AND outsourcer_key = ? ORDER BY updated_at DESC",
                (value,),
            )
            cfg = OUTSOURCERS.get(value)
            title = f"🛠 <b>Заказы аутсорсера {esc(cfg.title if cfg else value)}:</b>"
        rows = await cur.fetchall()

    if not rows:
        await callback.answer("По выбранному фильтру заказов нет", show_alert=True)
        return

    await send_in_chat(bot, callback.message, format_orders_rows(rows, title), main_panel_keyboard())
    await callback.answer()


@router.callback_query(F.data.in_({"menu:in_work", "menu:overdue", "menu:ready_return"}))
async def cb_list_orders(callback: CallbackQuery, bot: Bot) -> None:
    mode = callback.data
    cols = "order_id, point_code, outsourcer_key, stage, diag_deadline"
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        if mode == "menu:overdue":
            cur = await db.execute(
                f"SELECT {cols} FROM orders WHERE stage = 'diag_wait' AND diag_deadline IS NOT NULL"
            )
            current = now()
            rows = [r for r in await cur.fetchall() if parse_dt(r["diag_deadline"]) <= current]
            rows.sort(key=lambda r: parse_dt(r["diag_deadline"]))
            title = "⏰ <b>Просрочена диагностика:</b>"
        elif mode == "menu:ready_return":
            cur = await db.execute(f"SELECT {cols} FROM orders WHERE stage = 'ready' ORDER BY updated_at DESC")
            rows = await cur.fetchall()
            title = "📦 <b>Ждут возврата на точку:</b>"
        else:
            cur = await db.execute(f"SELECT {cols} FROM orders WHERE stage != 'done' ORDER BY updated_at DESC")
            rows = await cur.fetchall()
            title = "📊 <b>Все активные заказы:</b>"

    if not rows:
        await callback.answer("Список пуст", show_alert=True)
        return

    await send_in_chat(bot, callback.message, format_orders_rows(rows, title), main_panel_keyboard())
    await callback.answer()


# ------------------------------------------------------------------------------
# Отправка в аутсорс (логистика)
# ------------------------------------------------------------------------------


@router.callback_query(F.data == "back:send_out_outsourcer")
async def cb_back_to_outsourcer(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(SendOutStates.choosing_outsourcer)
    await callback.message.edit_text(
        "Шаг 1/3. Выберите <b>аутсорсера</b>, куда поедет заказ:",
        reply_markup=outsourcer_choice_keyboard(),
    )
    await callback.answer()


@router.callback_query(F.data == "back:send_out_hours")
async def cb_back_to_hours(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    out_key = data.get("outsourcer_key", "")
    cfg = OUTSOURCERS.get(out_key)
    title = esc(cfg.title if cfg else out_key)
    await state.set_state(SendOutStates.choosing_diag_hours)
    await callback.message.edit_text(
        f"Аутсорсер: <b>{title}</b>\n"
        f"Шаг 2/3. Выберите <b>срок диагностики</b>:",
        reply_markup=diag_hours_keyboard(),
    )
    await callback.answer()


@router.callback_query(F.data == "menu:send_out")
async def cb_start_send_out(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if await denied(callback, can_logistics(uid_of(callback)), "логистов"):
        return
    await state.set_state(SendOutStates.choosing_outsourcer)
    sent = await send_in_chat(
        bot,
        callback.message,
        "Шаг 1/3. Выберите <b>аутсорсера</b>, куда поедет заказ:",
        outsourcer_choice_keyboard(),
    )
    await state.update_data(prompt_msg_id=sent.message_id)
    await callback.answer()


@router.callback_query(SendOutStates.choosing_outsourcer, F.data.startswith("pick_out:"))
async def cb_pick_outsourcer(callback: CallbackQuery, state: FSMContext) -> None:
    out_key = callback.data.split(":", maxsplit=1)[1]
    cfg = configured_outsourcers().get(out_key)
    if not cfg:
        await callback.answer("Аутсорсер не найден или не настроен", show_alert=True)
        return

    await state.update_data(outsourcer_key=out_key, prompt_msg_id=callback.message.message_id)
    await state.set_state(SendOutStates.choosing_diag_hours)
    await callback.message.edit_text(
        f"Аутсорсер: <b>{esc(cfg.title)}</b>\n"
        f"Шаг 2/3. Выберите <b>срок диагностики</b> (отсчёт начнётся, когда логист нажмёт «Привёз аутсорсеру»):",
        reply_markup=diag_hours_keyboard(),
    )
    await callback.answer()


@router.callback_query(SendOutStates.choosing_diag_hours, F.data.startswith("pick_hrs:"))
async def cb_pick_diag_hours(callback: CallbackQuery, state: FSMContext) -> None:
    hours = float(callback.data.split(":", maxsplit=1)[1])
    await state.update_data(diag_hours=hours, prompt_msg_id=callback.message.message_id)
    await state.set_state(SendOutStates.waiting_order_numbers)
    await callback.message.edit_text(
        f"Срок диагностики: <b>{hours:g} ч</b>\n"
        f"Шаг 3/3. Впишите <b>номер заказа</b> (например: <code>2552-02021</code> или несколько через запятую/пробел):",
        reply_markup=enter_orders_keyboard(),
    )
    await callback.answer()


@router.message(SendOutStates.waiting_order_numbers)
async def step_enter_order_numbers(message: Message, state: FSMContext, bot: Bot) -> None:
    raw_text, _ = extract_message_content(message)
    tokens = [normalize_order_token(t) for t in re.split(r"[\s,;]+", raw_text) if t.strip()]
    if not tokens:
        await safe_delete(message)
        return

    invalid_ids = [t for t in tokens if extract_point_code(t) is None]
    if invalid_ids:
        await safe_delete(message)
        await notice(
            bot,
            message,
            f"⚠️ Не распознал: <code>{esc(', '.join(invalid_ids[:5]))}</code>\n"
            f"Формат: <code>2552-02021</code> (первые 4 цифры — код точки).",
        )
        return

    tokens = list(dict.fromkeys(tokens))  # убираем дубли, сохраняя порядок
    data = await state.get_data()
    out_key = data.get("outsourcer_key")
    if not out_key or "diag_hours" not in data:
        await state.clear()
        await safe_delete(message)
        await notice(bot, message, "⚠️ Сессия устарела. Нажмите «🚚 Отправить в аутсорс» заново.")
        return

    diag_hours = float(data["diag_hours"])
    prompt_msg_id = data.get("prompt_msg_id")
    actor = actor_name(message.from_user)
    await state.clear()
    await safe_delete(message)
    await safe_delete_by_id(bot, message.chat.id, prompt_msg_id)

    out_cfg = OUTSOURCERS.get(out_key)
    out_title = out_cfg.title if out_cfg else out_key
    skipped: list[str] = []
    for oid in tokens:
        async with order_lock(oid):
            existing = await get_order(oid)
            if existing and existing["stage"] != "done":
                skipped.append(oid)  # заказ уже в работе — не затираем его состояние
                continue
            if existing:  # прошлый цикл закрыт: чистим старые карточки и начинаем заново (журнал остаётся)
                await clear_pings(bot, oid)
                await remove_message(bot, LOGISTICS_CHAT_ID, existing.get("logistics_msg_id"))
                await remove_album(bot, existing)
                await remove_message(bot, order_outsourcer_chat_id(existing), existing.get("outsourcer_msg_id"))
            await create_order(
                order_id=oid,
                point_code=extract_point_code(oid) or "",
                outsourcer_key=out_key,
                diag_hours=diag_hours,
            )
            await log_event(oid, actor, f"Заявка в аутсорс: {out_title}, срок диагностики {diag_hours:g} ч")
            await sync_logistics_card(bot, oid)

    if skipped:
        await notice(
            bot,
            message,
            f"ℹ️ Уже в работе, пропустил: <code>{esc(', '.join(skipped))}</code>",
            delay=12,
        )


@router.callback_query(F.data.startswith("reassign_start:"))
async def cb_reassign_start(callback: CallbackQuery, bot: Bot) -> None:
    order_id = callback.data.split(":", maxsplit=1)[1]
    order = await get_order(order_id)
    if not order:
        await callback.answer("Заказ не найден", show_alert=True)
        return
    if order["stage"] == "done":
        await callback.answer("Заказ уже закрыт", show_alert=True)
        return

    uid = uid_of(callback)
    if await denied(callback, can_logistics(uid) or can_outsourcer(uid, order), "логистов и аутсорсера этого заказа"):
        return

    await send_in_chat(bot, callback.message, "🔄 Выберите нового аутсорсера:", reassign_outsourcer_keyboard(order_id))
    await callback.answer()


@router.callback_query(F.data.startswith("reassign_cancel:"))
async def cb_reassign_cancel(callback: CallbackQuery, bot: Bot) -> None:
    await drop_callback_message(bot, callback)
    await callback.answer("Отменено")


@router.callback_query(F.data.startswith("reassign_pick:"))
async def cb_reassign_pick(callback: CallbackQuery, bot: Bot) -> None:
    _, order_id, new_out_key = callback.data.split(":", maxsplit=2)
    new_cfg = configured_outsourcers().get(new_out_key)

    async with order_lock(order_id):
        order = await get_order(order_id)
        if not order or not new_cfg:
            await callback.answer("Заказ или аутсорсер не найден", show_alert=True)
            return
        if order["stage"] == "done":
            await callback.answer("Заказ уже закрыт", show_alert=True)
            return
        uid = uid_of(callback)
        if await denied(callback, can_logistics(uid) or can_outsourcer(uid, order), "логистов и аутсорсера этого заказа"):
            return
        old_out_key = order["outsourcer_key"]
        if old_out_key == new_out_key:
            await callback.answer("Заказ уже у этого аутсорсера", show_alert=True)
            return

        old_chat_id = order_outsourcer_chat_id(order)
        old_msg_id = order.get("outsourcer_msg_id")
        old_cfg = OUTSOURCERS.get(old_out_key)
        diag_hours = float(order.get("diag_hours") or 4.0)
        was_delivered = order["stage"] != "in_logistics_to_out"

        # Карточка и служебные сообщения у старого аутсорсера больше не нужны
        await clear_pings(bot, order_id)
        await remove_message(bot, old_chat_id, old_msg_id)

        new_deadline: datetime | None = None
        if order["stage"] == "diag_wait":
            new_deadline = await calc_diag_deadline(new_out_key, diag_hours, exclude_order_id=order_id)

        await update_order_fields(
            order_id,
            outsourcer_key=new_out_key,
            diag_deadline=new_deadline.isoformat() if new_deadline else None,
            outsourcer_msg_id=None,
            outsourcer_msg_is_photo=0,
            diag_remind_count=0,
            diag_last_remind_at=None,
            diag_escalated=0,
        )
        await log_event(
            order_id,
            actor_name(callback.from_user),
            f"Смена аутсорсера: {old_cfg.title if old_cfg else old_out_key} → {new_cfg.title}",
        )

        if was_delivered:
            await sync_order_cards(
                bot=bot,
                order_id=order_id,
                status_line=STAGE_LABELS.get(order["stage"], order["stage"]),
                update_control=bool(order.get("control_msg_id")),
                new_photo_file_id=order.get("photo_file_id"),  # фото уезжает вместе с карточкой
                refresh_album=True,
            )
        else:
            await sync_logistics_card(bot, order_id)

    await drop_callback_message(bot, callback)
    await callback.answer(f"Аутсорсер изменён на {new_cfg.title}")


@router.callback_query(F.data.startswith("undo_pickup:"))
async def cb_undo_pickup(callback: CallbackQuery, bot: Bot) -> None:
    if await denied(callback, can_logistics(uid_of(callback)), "логистов"):
        return
    order_id = callback.data.split(":", maxsplit=1)[1]
    async with order_lock(order_id):
        order = await get_order(order_id)
        if order and order["stage"] == "in_logistics_to_out":
            await log_event(order_id, actor_name(callback.from_user), "Заявка отменена до передачи аутсорсеру")
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute("DELETE FROM orders WHERE order_id = ?", (order_id,))
                await db.commit()
            await drop_callback_message(bot, callback)
            await callback.answer("Заявка отменена")
            return
    await callback.answer("Заявку уже нельзя отменить — заказ передан аутсорсеру", show_alert=True)


@router.callback_query(F.data.startswith("delivered_out:"))
async def cb_delivered_to_outsourcer(callback: CallbackQuery, bot: Bot) -> None:
    if await denied(callback, can_logistics(uid_of(callback)), "логистов"):
        return
    order_id = callback.data.split(":", maxsplit=1)[1]
    async with order_lock(order_id):
        order = await get_order(order_id)
        if not order:
            await callback.answer("Заказ не найден в базе", show_alert=True)
            return

        if order["stage"] != "in_logistics_to_out":
            await callback.answer(
                f"Заказ уже на этапе: {STAGE_LABELS.get(order['stage'], order['stage'])}", show_alert=True
            )
            return

        diag_hours = float(order.get("diag_hours") or 4.0)
        deadline = await calc_diag_deadline(order["outsourcer_key"], diag_hours)

        await update_order_fields(order_id, stage="diag_wait", diag_deadline=deadline.isoformat())
        await log_event(
            order_id,
            actor_name(callback.from_user),
            f"Передано аутсорсеру, контроль диагностики до {deadline.strftime('%d.%m %H:%M')}",
        )

        await sync_order_cards(
            bot=bot,
            order_id=order_id,
            status_line="на диагностике",
            update_control=False,
        )
    await callback.answer("Передано аутсорсеру")


@router.callback_query(F.data.startswith("undo_delivered:"))
async def cb_undo_delivered(callback: CallbackQuery, bot: Bot) -> None:
    if await denied(callback, can_logistics(uid_of(callback)), "логистов"):
        return
    order_id = callback.data.split(":", maxsplit=1)[1]
    async with order_lock(order_id):
        order = await get_order(order_id)
        if not order:
            await callback.answer("Заказ не найден", show_alert=True)
            return
        if order["stage"] != "diag_wait":
            await callback.answer("Вернуть в доставку можно только заказ на диагностике", show_alert=True)
            return

        await clear_pings(bot, order_id)
        await remove_album(bot, order)
        await remove_message(bot, order_outsourcer_chat_id(order), order.get("outsourcer_msg_id"))

        await update_order_fields(
            order_id,
            stage="in_logistics_to_out",
            diag_deadline=None,
            outsourcer_msg_id=None,
            outsourcer_msg_is_photo=0,
        )
        await log_event(order_id, actor_name(callback.from_user), "Возвращено в доставку (передача отменена)")
        await sync_logistics_card(bot, order_id)
    await callback.answer("Возвращено в доставку")


# ------------------------------------------------------------------------------
# Сводка (аутсорсер)
# ------------------------------------------------------------------------------


async def publish_quote_summary(
    bot: Bot,
    notify_message: Message,
    order_id: str,
    work_scope: str,
    price: str,
    repair_eta: str,
    photo_ids: list[str] | None = None,
    actor: str = "",
    no_repair: bool = False,
) -> bool:
    async with order_lock(order_id):
        order = await get_order(order_id)
        if not order or order["stage"] not in EDITABLE_QUOTE_STAGES:
            return False

        scope = clip(work_scope, 350)
        price_text = None if no_repair else clip(normalize_price(price), 60)
        eta_text = None if no_repair else clip(repair_eta, 60)
        photos = (photo_ids or [])[:MAX_PHOTOS]

        await clear_pings(bot, order_id)  # новая сводка — прежние напоминания не актуальны
        fields: dict[str, object] = dict(
            work_scope=scope,
            price=price_text,
            repair_eta=eta_text,
            no_repair=int(no_repair),
            decision_note=None,
            stage="quote_sent",
        )
        if photos:  # новые фото заменяют прежние
            fields["photo_file_id"] = photos[0]
            fields["photo_ids"] = json.dumps(photos)
        await update_order_fields(order_id, **fields)

        if no_repair:
            await log_event(order_id, actor, f"Без ремонта: {scope}" + (f" (фото: {len(photos)})" if photos else ""))
            status_line = "возврат без ремонта — ждёт подтверждения"
        else:
            await log_event(
                order_id, actor,
                f"Сводка: {scope} · {price_text} · {eta_text}" + (f" (фото: {len(photos)})" if photos else ""),
            )
            status_line = "ожидает согласования с клиентом"

        await sync_order_cards(
            bot=bot,
            order_id=order_id,
            status_line=status_line,
            fallback_chat_id=notify_message.chat.id,
            fallback_thread_id=thread_of(notify_message),
            update_control=True,
            new_photo_file_id=photos[0] if photos else None,
            new_control_photo_file_id=photos[0] if photos else None,
            refresh_album=bool(photos),
        )
    return True


@router.callback_query(F.data.startswith("quote:"))
async def cb_quote_start(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    order_id = callback.data.split(":", maxsplit=1)[1]
    order = await get_order(order_id)
    if not order:
        await callback.answer("Заказ не найден", show_alert=True)
        return
    if order["stage"] not in EDITABLE_QUOTE_STAGES:
        await callback.answer(
            f"На этапе «{STAGE_LABELS.get(order['stage'], order['stage'])}» сводку менять нельзя", show_alert=True
        )
        return

    uid = uid_of(callback)
    if await denied(callback, can_outsourcer(uid, order) or is_listed_approver(uid), "сотрудников аутсорсера и согласующих"):
        return

    sent = await send_in_chat(
        bot,
        callback.message,
        "Напишите <b>что нужно сделать, стоимость и срок</b> одной строкой "
        "(можно приложить фото с подписью, например: <code>замена памяти 3500р 2-3 дня</code>) "
        "или начните с перечня работ:",
        InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✖️ Отмена", callback_data="menu:cancel")]]),
    )
    await state.set_state(QuoteStates.waiting_work_scope)
    await state.update_data(order_id=order_id, prompt_msg_id=sent.message_id)
    await callback.answer()


@router.message(QuoteStates.waiting_work_scope)
async def step_work_scope(message: Message, state: FSMContext, bot: Bot) -> None:
    content = await read_content(message)
    if content is None:  # остальные фото альбома соберёт первое сообщение
        return
    raw, photos = content.text, content.photos
    if not raw and not photos:
        return  # стикер/голосовое и т.п. — ждём нормальный ответ
    data = await state.get_data()
    order_id = data["order_id"]
    prompt_msg_id = data.get("prompt_msg_id")

    await delete_ids(bot, message.chat.id, content.message_ids)
    await safe_delete_by_id(bot, message.chat.id, prompt_msg_id)

    if quote_has_signal(raw, allow_bare_price=True) or (photos and raw):
        work_scope, price, repair_eta = parse_one_line_quote(raw or "диагностика по фото", allow_bare_price=True)
        await state.clear()
        ok = await publish_quote_summary(
            bot, message, order_id, work_scope, price, repair_eta,
            photo_ids=photos, actor=actor_name(message.from_user),
        )
        if not ok:
            await notice(bot, message, "⚠️ На текущем этапе заказа сводку менять нельзя.")
        return

    sent = await send_in_chat(bot, message, "Укажите <b>стоимость работ</b> (например: <code>4000 ₽</code>):")
    await state.update_data(work_scope=raw or "по фото", photo_ids=photos, prompt_msg_id=sent.message_id)
    await state.set_state(QuoteStates.waiting_price)


@router.message(QuoteStates.waiting_price)
async def step_price(message: Message, state: FSMContext, bot: Bot) -> None:
    content = await read_content(message)
    if content is None:
        return
    raw, photos = content.text, content.photos
    if not raw and not photos:
        return
    data = await state.get_data()
    await delete_ids(bot, message.chat.id, content.message_ids)
    await safe_delete_by_id(bot, message.chat.id, data.get("prompt_msg_id"))
    sent = await send_in_chat(bot, message, "Укажите <b>срок ремонта</b> (например: <code>2 дня</code>):")
    all_photos = (list(data.get("photo_ids") or []) + photos)[:MAX_PHOTOS]
    await state.update_data(
        price=normalize_price(raw) if raw else "не указана",
        photo_ids=all_photos,
        prompt_msg_id=sent.message_id,
    )
    await state.set_state(QuoteStates.waiting_eta)


@router.message(QuoteStates.waiting_eta)
async def step_eta(message: Message, state: FSMContext, bot: Bot) -> None:
    content = await read_content(message)
    if content is None:
        return
    raw, photos = content.text, content.photos
    if not raw and not photos:
        return
    data = await state.get_data()
    order_id = data["order_id"]
    work_scope = data["work_scope"]
    price = data["price"]
    repair_eta = raw or "не указан"
    all_photos = (list(data.get("photo_ids") or []) + photos)[:MAX_PHOTOS]
    await state.clear()
    await delete_ids(bot, message.chat.id, content.message_ids)
    await safe_delete_by_id(bot, message.chat.id, data.get("prompt_msg_id"))
    ok = await publish_quote_summary(
        bot, message, order_id, work_scope, price, repair_eta,
        photo_ids=all_photos, actor=actor_name(message.from_user),
    )
    if not ok:
        await notice(bot, message, "⚠️ На текущем этапе заказа сводку менять нельзя.")


# ------------------------------------------------------------------------------
# Без ремонта
# ------------------------------------------------------------------------------


@router.callback_query(F.data.startswith("norep:"))
async def cb_no_repair_start(callback: CallbackQuery, bot: Bot) -> None:
    order_id = callback.data.split(":", maxsplit=1)[1]
    order = await get_order(order_id)
    if not order:
        await callback.answer("Заказ не найден", show_alert=True)
        return
    if order["stage"] not in NO_REPAIR_STAGES:
        await callback.answer("На этом этапе отметить «без ремонта» нельзя", show_alert=True)
        return
    if await denied(callback, can_outsourcer(uid_of(callback), order), "сотрудников аутсорсера"):
        return

    await send_in_chat(bot, callback.message, "🚫 Почему ремонт не нужен? Выберите причину:", no_repair_reasons_keyboard(order_id))
    await callback.answer()


@router.callback_query(F.data.startswith("norep_cancel:"))
async def cb_no_repair_cancel(callback: CallbackQuery, bot: Bot) -> None:
    await drop_callback_message(bot, callback)
    await callback.answer("Отменено")


@router.callback_query(F.data.startswith("norep_r:"))
async def cb_no_repair_pick(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    _, order_id, code = callback.data.split(":", maxsplit=2)
    order = await get_order(order_id)
    if not order:
        await callback.answer("Заказ не найден", show_alert=True)
        return
    if order["stage"] not in NO_REPAIR_STAGES:
        await callback.answer("На этом этапе отметить «без ремонта» нельзя", show_alert=True)
        return
    if await denied(callback, can_outsourcer(uid_of(callback), order), "сотрудников аутсорсера"):
        return

    if code == "other":
        await drop_callback_message(bot, callback)
        sent = await send_in_chat(
            bot,
            callback.message,
            "Напишите причину, по которой ремонт не нужен (можно с фото):",
            InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✖️ Отмена", callback_data="menu:cancel")]]),
        )
        await state.set_state(NoRepairStates.waiting_reason)
        await state.update_data(order_id=order_id, prompt_msg_id=sent.message_id)
        await callback.answer()
        return

    reason = NO_REPAIR_REASONS.get(code)
    if not reason:
        await callback.answer("Неизвестная причина", show_alert=True)
        return
    await drop_callback_message(bot, callback)
    ok = await publish_quote_summary(
        bot, callback.message, order_id, reason, "", "",
        actor=actor_name(callback.from_user), no_repair=True,
    )
    await callback.answer("Отправлено на подтверждение" if ok else "Сейчас это сделать нельзя", show_alert=not ok)


@router.message(NoRepairStates.waiting_reason)
async def step_no_repair_reason(message: Message, state: FSMContext, bot: Bot) -> None:
    content = await read_content(message)
    if content is None:
        return
    if not content.text and not content.photos:
        return
    data = await state.get_data()
    order_id = data.get("order_id")
    await state.clear()
    await delete_ids(bot, message.chat.id, content.message_ids)
    await safe_delete_by_id(bot, message.chat.id, data.get("prompt_msg_id"))
    if not order_id:
        return
    ok = await publish_quote_summary(
        bot, message, order_id, content.text or "см. фото", "", "",
        photo_ids=content.photos, actor=actor_name(message.from_user), no_repair=True,
    )
    if not ok:
        await notice(bot, message, "⚠️ На текущем этапе заказа это сделать нельзя.")


# ------------------------------------------------------------------------------
# Согласование
# ------------------------------------------------------------------------------


async def apply_approval_decision(
    bot: Bot,
    notify_message: Message,
    state: FSMContext,
    order_id: str,
    decision: str,
    actor: str = "",
) -> str:
    """Возвращает: ok / not_found / bad_stage."""
    order = await get_order(order_id)
    if not order:
        return "not_found"
    if order["stage"] not in DECISION_STAGES:
        return "bad_stage"

    if decision == "clarification":
        # Этап меняем только когда придёт текст разъяснения (иначе при «Отмена» заказ «зависнет»)
        sent = await send_in_chat(
            bot,
            notify_message,
            f"Напишите (или пришлите фото с подписью), какие <b>разъяснения</b> нужны по <code>{order_id}</code>:",
            InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✖️ Отмена", callback_data="menu:cancel")]]),
        )
        await state.set_state(ClarifyStates.waiting_text)
        await state.update_data(order_id=order_id, prompt_msg_id=sent.message_id)
        return "ok"

    if decision not in ("approved", "rejected", "norepair"):
        return "bad_stage"
    # Для «без ремонта» работает только кнопка подтверждения возврата (и наоборот)
    if (decision == "norepair") != bool(order.get("no_repair")):
        return "bad_stage"

    async with order_lock(order_id):
        order = await get_order(order_id)
        if not order:
            return "not_found"
        if order["stage"] not in DECISION_STAGES:
            return "bad_stage"

        stamp = now().strftime("%d.%m %H:%M")
        who = f"{actor} · {stamp}" if actor else stamp
        if decision == "approved":
            new_stage, event = "approved", "Согласован"
            note = f"Согласовал: {who}"
            status_line = "согласован — можно выполнять ремонт"
            ping_text = "✅ <b>Ремонт согласован</b> — можно приступать."
        elif decision == "rejected":
            new_stage, event = "rejected", "Отказ клиента от ремонта"
            note = f"Отказ зафиксировал: {who}"
            status_line = "отказ — ремонт не требуется, готовим к возврату"
            ping_text = "❌ <b>Клиент отказался от ремонта</b> — подготовьте устройство к возврату."
        else:
            new_stage, event = "rejected", "Возврат без ремонта подтверждён"
            note = f"Возврат без ремонта подтвердил: {who}"
            status_line = "возврат без ремонта подтверждён"
            ping_text = "✅ <b>Возврат без ремонта подтверждён</b> — подготовьте устройство к возврату."

        await update_order_fields(order_id, stage=new_stage, decision_note=note)
        await log_event(order_id, actor, event)

        await sync_order_cards(
            bot=bot,
            order_id=order_id,
            status_line=status_line,
            fallback_chat_id=notify_message.chat.id,
            fallback_thread_id=thread_of(notify_message),
            update_control=True,
        )
        fresh = await get_order(order_id)
        if fresh:
            await ping_outsourcer(bot, fresh, ping_text, kind="decision")
    return "ok"


@router.callback_query(F.data.startswith("appr:"))
async def cb_approval(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not is_approver(callback.from_user.id if callback.from_user else None):
        await callback.answer("Недостаточно прав для согласования", show_alert=True)
        return

    _, order_id, decision = callback.data.split(":", maxsplit=2)
    result = await apply_approval_decision(
        bot, callback.message, state, order_id, decision, actor=actor_name(callback.from_user)
    )
    if result == "not_found":
        await callback.answer("Заказ не найден", show_alert=True)
    elif result == "bad_stage":
        await callback.answer("Решение уже принято или заказ на другом этапе. Карточка могла устареть.", show_alert=True)
    else:
        await callback.answer("Статус обновлён")


@router.callback_query(F.data.startswith("reopen_appr:"))
async def cb_reopen_approval(callback: CallbackQuery, bot: Bot) -> None:
    if not is_approver(callback.from_user.id if callback.from_user else None):
        await callback.answer("Недостаточно прав для изменения решения", show_alert=True)
        return

    order_id = callback.data.split(":", maxsplit=1)[1]
    async with order_lock(order_id):
        order = await get_order(order_id)
        if not order:
            await callback.answer("Заказ не найден", show_alert=True)
            return
        if order["stage"] not in ("approved", "rejected"):
            await callback.answer("Решение уже нельзя изменить — заказ на другом этапе", show_alert=True)
            return

        await update_order_fields(order_id, stage="quote_sent", decision_note=None)
        await log_event(order_id, actor_name(callback.from_user), "Решение отменено, ждёт согласования заново")
        await sync_order_cards(
            bot=bot,
            order_id=order_id,
            status_line="возврат без ремонта — ждёт подтверждения" if order.get("no_repair") else "ожидает согласования с клиентом",
            fallback_chat_id=callback.message.chat.id,
            fallback_thread_id=thread_of(callback.message),
            update_control=True,
        )
    await callback.answer("Можно выбрать заново")


@router.message(ClarifyStates.waiting_text)
async def process_clarification(message: Message, state: FSMContext, bot: Bot) -> None:
    content = await read_content(message)
    if content is None:
        return
    note, photos = content.text, content.photos
    if not note and not photos:
        return
    data = await state.get_data()
    order_id = data.get("order_id")
    await state.clear()
    await delete_ids(bot, message.chat.id, content.message_ids)
    await safe_delete_by_id(bot, message.chat.id, data.get("prompt_msg_id"))
    if not order_id:
        return

    note = clip(note, 200) or "см. фото"
    async with order_lock(order_id):
        order = await get_order(order_id)
        if not order or order["stage"] not in DECISION_STAGES:
            return

        await clear_pings(bot, order_id)
        fields: dict[str, object] = dict(clarification_note=note, stage="clarification")
        if photos:
            fields["photo_file_id"] = photos[0]
            fields["photo_ids"] = json.dumps(photos)
        await update_order_fields(order_id, **fields)
        await log_event(order_id, actor_name(message.from_user), f"Запрошены разъяснения: {note}")
        await sync_order_cards(
            bot=bot,
            order_id=order_id,
            status_line="требуются разъяснения",
            fallback_chat_id=message.chat.id,
            fallback_thread_id=thread_of(message),
            update_control=True,
            new_photo_file_id=photos[0] if photos else None,
            new_control_photo_file_id=photos[0] if photos else None,
            refresh_album=bool(photos),
        )
        fresh = await get_order(order_id)
        if fresh:
            await ping_outsourcer(bot, fresh, f"❓ <b>Нужны разъяснения:</b> {esc(note)}", kind="clarify")


# ------------------------------------------------------------------------------
# Готово → логистика → возврат на точку
# ------------------------------------------------------------------------------


async def notify_logistics_ready(bot: Bot, order_id: str, actor: str = "") -> str:
    """Переводит заказ в «готов» и отправляет логистам НОВОЕ сообщение (с уведомлением).
    Возвращает: ok / not_found / bad_stage."""
    async with order_lock(order_id):
        order = await get_order(order_id)
        if not order:
            return "not_found"
        if order["stage"] in ("in_logistics_to_out", "ready", "done"):
            return "bad_stage"

        await update_order_fields(order_id, stage="ready", stage_before_ready=order["stage"])
        await log_event(order_id, actor, "Готово — передано логистам на возврат")
        await sync_order_cards(
            bot=bot,
            order_id=order_id,
            status_line="готов — ждёт возврата на точку",
            update_control=bool(order.get("control_msg_id")),
            new_logistics_card=True,  # новое сообщение, иначе у логистов не сработает уведомление
        )
    return "ok"


async def request_ready(bot: Bot, source: Message, order_id: str, actor: str = "") -> str:
    """Общая логика «Готово»: для несогласованного заказа сначала просит подтверждение."""
    order = await get_order(order_id)
    if not order:
        return "not_found"
    if order["stage"] in ("in_logistics_to_out", "ready", "done"):
        return "bad_stage"
    if order["stage"] not in ("approved", "rejected"):
        await send_in_chat(
            bot,
            source,
            f"⚠️ Заказ <code>{order_id}</code> ещё не согласован. Всё равно передать в логистику на возврат?",
            force_ready_keyboard(order_id),
        )
        return "confirm"
    return await notify_logistics_ready(bot, order_id, actor=actor)


@router.callback_query(F.data.startswith("ready:"))
async def cb_ready(callback: CallbackQuery, bot: Bot) -> None:
    order_id = callback.data.split(":", maxsplit=1)[1]
    order = await get_order(order_id)
    if order and await denied(callback, can_outsourcer(uid_of(callback), order), "сотрудников аутсорсера"):
        return
    result = await request_ready(bot, callback.message, order_id, actor=actor_name(callback.from_user))
    if result == "not_found":
        await callback.answer("Заказ не найден", show_alert=True)
    elif result == "bad_stage":
        await callback.answer("Заказ уже передан в логистику или ещё не у аутсорсера", show_alert=True)
    elif result == "confirm":
        await callback.answer("Требуется подтверждение")
    else:
        await callback.answer("Передано в логистику")


@router.callback_query(F.data.startswith("force_ready:"))
async def cb_force_ready(callback: CallbackQuery, bot: Bot) -> None:
    order_id = callback.data.split(":", maxsplit=1)[1]
    order = await get_order(order_id)
    if order and await denied(callback, can_outsourcer(uid_of(callback), order), "сотрудников аутсорсера"):
        return
    result = await notify_logistics_ready(bot, order_id, actor=actor_name(callback.from_user))
    await drop_callback_message(bot, callback)
    if result == "not_found":
        await callback.answer("Заказ не найден", show_alert=True)
    elif result == "bad_stage":
        await callback.answer("Заказ уже передан в логистику", show_alert=True)
    else:
        await callback.answer("Передано в логистику")


@router.callback_query(F.data.startswith("cancel_ready:"))
async def cb_cancel_ready(callback: CallbackQuery, bot: Bot) -> None:
    await drop_callback_message(bot, callback)
    await callback.answer("Отменено")


@router.callback_query(F.data.startswith("undo_ready:"))
async def cb_undo_ready(callback: CallbackQuery, bot: Bot) -> None:
    order_id = callback.data.split(":", maxsplit=1)[1]
    async with order_lock(order_id):
        order = await get_order(order_id)
        if not order:
            await callback.answer("Заказ не найден", show_alert=True)
            return
        if order["stage"] != "ready":
            await callback.answer("Заказ не на этапе «готов»", show_alert=True)
            return

        uid = uid_of(callback)
        if await denied(callback, can_logistics(uid) or can_outsourcer(uid, order), "логистов и аутсорсера этого заказа"):
            return

        restore_stage = order.get("stage_before_ready")
        if restore_stage not in EDITABLE_QUOTE_STAGES:
            restore_stage = "approved"

        await update_order_fields(order_id, stage=restore_stage)
        await log_event(order_id, actor_name(callback.from_user), "Возвращён в работу (готовность отменена)")
        await sync_order_cards(
            bot=bot,
            order_id=order_id,
            status_line=f"возвращён в работу — {STAGE_LABELS.get(restore_stage, restore_stage)}",
            update_control=bool(order.get("control_msg_id")),
        )
    await callback.answer("Возвращено в работу")


@router.callback_query(F.data.startswith("returned:"))
async def cb_returned_to_point(callback: CallbackQuery, bot: Bot) -> None:
    if await denied(callback, can_logistics(uid_of(callback)), "логистов"):
        return
    order_id = callback.data.split(":", maxsplit=1)[1]
    async with order_lock(order_id):
        order = await get_order(order_id)
        if not order:
            await callback.answer("Заказ не найден", show_alert=True)
            return
        if order["stage"] != "ready":
            await callback.answer("Заказ не на этапе «готов»", show_alert=True)
            return

        await update_order_fields(order_id, stage="done")
        await log_event(order_id, actor_name(callback.from_user), "Возвращён на точку, заказ закрыт")
        await sync_order_cards(
            bot=bot,
            order_id=order_id,
            status_line="закрыт (возвращён на точку)",
            update_control=bool(order.get("control_msg_id")),
        )
    await callback.answer("Заказ закрыт")


@router.callback_query(F.data.startswith("undo_returned:"))
async def cb_undo_returned(callback: CallbackQuery, bot: Bot) -> None:
    if await denied(callback, can_logistics(uid_of(callback)), "логистов"):
        return
    order_id = callback.data.split(":", maxsplit=1)[1]
    async with order_lock(order_id):
        order = await get_order(order_id)
        if not order:
            await callback.answer("Заказ не найден", show_alert=True)
            return
        if order["stage"] != "done":
            await callback.answer("Заказ не закрыт", show_alert=True)
            return

        await update_order_fields(order_id, stage="ready")
        await log_event(order_id, actor_name(callback.from_user), "Закрытие отменено, снова ждёт возврата на точку")
        await sync_order_cards(
            bot=bot,
            order_id=order_id,
            status_line="готов — ждёт возврата на точку",
            update_control=bool(order.get("control_msg_id")),
            new_logistics_card=True,
        )
    await callback.answer("Возвращено в доставку")


# ------------------------------------------------------------------------------
# Свободный текст в чатах аутсорсеров / согласования
# ------------------------------------------------------------------------------


@router.message(F.text | F.caption | F.photo)
async def free_text_order_handler(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.from_user and message.from_user.is_bot:
        return
    text, photo_id = extract_message_content(message)
    if text.startswith("/"):
        return

    order_id = find_order_id_in_message(message)
    if not order_id:
        return
    order = await get_order(order_id)
    if not order:
        return

    lower = text.lower()
    chat_id = message.chat.id
    in_outsourcer_chat = chat_id == order_outsourcer_chat_id(order)
    user_id = message.from_user.id if message.from_user else None
    actor = actor_name(message.from_user)
    # Вопросы («когда будет готов?») и отрицания («не согласован») — не команды
    is_plain = "?" not in text and not NEGATION_RE.search(text)

    if text and is_plain and in_outsourcer_chat and READY_RE.search(lower) and can_outsourcer(user_id, order):
        await safe_delete(message)
        await request_ready(bot, message, order_id, actor=actor)
        return

    if not message.reply_to_message:
        return

    if text and is_plain and chat_id in approval_chat_ids(order):
        if APPROVE_RE.search(lower):
            if is_approver(user_id):
                await safe_delete(message)
                decision = "norepair" if order.get("no_repair") else "approved"
                await apply_approval_decision(bot, message, state, order_id, decision, actor=actor)
            return
        if REJECT_RE.search(lower):
            if is_approver(user_id) and not order.get("no_repair"):
                await safe_delete(message)
                await apply_approval_decision(bot, message, state, order_id, "rejected", actor=actor)
            return

    if in_outsourcer_chat and order["stage"] in EDITABLE_QUOTE_STAGES and can_outsourcer(user_id, order):
        content = await read_content(message)  # альбом собирается целиком
        if content is None:
            return
        if quote_has_signal(content.text) or (content.photos and content.text):
            work_scope, price, repair_eta = parse_one_line_quote(content.text)
            await delete_ids(bot, chat_id, content.message_ids)
            await publish_quote_summary(
                bot, message, order_id, work_scope, price, repair_eta, photo_ids=content.photos, actor=actor
            )


# Должен стоять ПОСЛЕДНИМ среди callback-обработчиков: ловит нажатия на устаревшие кнопки
# (например, после перезапуска бота состояния диалога сбрасываются).
@router.callback_query()
async def cb_unknown(callback: CallbackQuery) -> None:
    await callback.answer("Кнопка устарела. Откройте меню заново: /panel", show_alert=True)


# ------------------------------------------------------------------------------
# Утренняя сводка для логистов и переотправка карточек «без решения клиента»
# ------------------------------------------------------------------------------


def _order_tag(order: dict, chat_id: int | None, message_id: int | None) -> str:
    link = message_link(chat_id, message_id)
    return f'<a href="{link}">{order["order_id"]}</a>' if link else f"<code>{order['order_id']}</code>"


def build_digest_text(orders: list[dict], show_points: bool) -> str | None:
    t = now()

    def point(o: dict) -> str:
        return f" · {o['point_code']}" if show_points else ""

    def oname(o: dict) -> str:
        cfg = OUTSOURCERS.get(o["outsourcer_key"])
        return esc(cfg.title if cfg else o["outsourcer_key"])

    def logistics_tag(o: dict) -> str:
        return _order_tag(o, LOGISTICS_CHAT_ID, o.get("logistics_msg_id"))

    def approval_tag(o: dict) -> str:
        chat_id, _, msg_id = approval_target(o)
        return _order_tag(o, chat_id, msg_id)

    undelivered = [o for o in orders if o["stage"] == "in_logistics_to_out"]
    ready = [o for o in orders if o["stage"] == "ready"]
    overdue = [
        o for o in orders
        if o["stage"] == "diag_wait" and o.get("diag_deadline") and parse_dt(o["diag_deadline"]) <= t
    ]
    client = [o for o in orders if o["stage"] == "quote_sent"]
    clarify = [o for o in orders if o["stage"] == "clarification"]

    categories = [
        ("🚚 <b>Не доставлено аутсорсеру</b>", undelivered,
         lambda o: f"• {logistics_tag(o)} → {oname(o)}{point(o)} · ждёт {fmt_age(t - stage_since(o))}"),
        ("📦 <b>Готово — ждёт возврата на точку</b>", ready,
         lambda o: f"• {logistics_tag(o)} ← {oname(o)}{point(o)} · ждёт {fmt_age(t - stage_since(o))}"),
        ("⏰ <b>Просрочена диагностика</b>", overdue,
         lambda o: f"• {logistics_tag(o)} · {oname(o)}{point(o)} · просрочка {fmt_age(t - parse_dt(o['diag_deadline']))}"),
        ("🧾 <b>Без решения клиента</b>", client,
         lambda o: f"• {approval_tag(o)} · {oname(o)}{point(o)} · ждёт {fmt_age(t - stage_since(o))}"),
        ("❓ <b>Ждут разъяснений от аутсорсера</b>", clarify,
         lambda o: f"• {approval_tag(o)} · {oname(o)}{point(o)} · ждёт {fmt_age(t - stage_since(o))}"),
    ]

    blocks: list[str] = []
    for title, items, fmt in categories:
        if not items:
            continue
        items = sorted(items, key=stage_since)
        lines = [f"{title} — {len(items)}"]
        lines += [fmt(o) for o in items[:DIGEST_MAX_PER_CATEGORY]]
        if len(items) > DIGEST_MAX_PER_CATEGORY:
            lines.append(f"… и ещё {len(items) - DIGEST_MAX_PER_CATEGORY}")
        blocks.append("\n".join(lines))

    if not blocks:
        return None
    header = f"🗓 <b>Сводка на {t.strftime('%d.%m')}</b>"
    return header + "\n\n" + "\n\n".join(blocks)


async def send_logistics_digests(bot: Bot) -> None:
    """Удаляет вчерашние сводки и отправляет свежие — по одной на ветку логистики."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM orders WHERE stage != 'done'")
        orders = [dict(r) for r in await cur.fetchall()]
        cur = await db.execute("SELECT * FROM digests")
        old = [dict(r) for r in await cur.fetchall()]

    for d in old:
        await remove_message(bot, d["chat_id"], d["message_id"])
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM digests")
        await db.commit()

    groups: dict[int, list[dict]] = defaultdict(list)
    for o in orders:
        thread = LOGISTICS_POINT_THREADS.get(o["point_code"]) or LOGISTICS_FALLBACK_THREAD or 0
        groups[thread].append(o)

    for thread, items in groups.items():
        text = build_digest_text(items, show_points=len({o["point_code"] for o in items}) > 1)
        if not text:
            continue
        try:
            sent = await bot.send_message(
                chat_id=LOGISTICS_CHAT_ID,
                message_thread_id=thread or None,
                text=text,
            )
        except Exception as exc:
            logging.warning("Не удалось отправить сводку (ветка %s): %s", thread, exc)
            continue
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "INSERT OR REPLACE INTO digests (key, chat_id, message_id, sent_at) VALUES (?, ?, ?, ?)",
                (f"{LOGISTICS_CHAT_ID}:{thread}", LOGISTICS_CHAT_ID, sent.message_id, now().isoformat()),
            )
            await db.commit()


async def resend_pending_approval_cards(bot: Bot) -> None:
    """Каждое утро поднимает карточки «без решения клиента» вниз чата: старое сообщение удаляется."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT order_id FROM orders WHERE stage = 'quote_sent' ORDER BY COALESCE(stage_changed_at, updated_at)"
        )
        order_ids = [row[0] for row in await cur.fetchall()]

    for order_id in order_ids:
        async with order_lock(order_id):
            order = await get_order(order_id)
            if not order or order["stage"] != "quote_sent":
                continue
            waited = fmt_age(now() - stage_since(order))
            await clear_pings(bot, order_id)  # старые «ждём клиента» отвечают на карточку, которой не станет
            await sync_order_cards(
                bot=bot,
                order_id=order_id,
                status_line=f"ожидает согласования с клиентом (уже {waited})",
                update_control=True,
                resend_approval=True,
                refresh_album=True,
            )
        await asyncio.sleep(0.5)  # не упираемся в лимиты Telegram


async def run_daily_digest(bot: Bot, resend_cards: bool = True) -> None:
    try:
        await send_logistics_digests(bot)
    except Exception:
        logging.exception("Ошибка утренней сводки")
    if resend_cards:
        try:
            await resend_pending_approval_cards(bot)
        except Exception:
            logging.exception("Ошибка переотправки карточек согласования")


@router.message(Command("digest"))
async def cmd_digest(message: Message, bot: Bot) -> None:
    """Показать сводку прямо сейчас (удобно для проверки)."""
    if not can_logistics(message.from_user.id if message.from_user else None):
        return
    await safe_delete(message)
    await run_daily_digest(bot, resend_cards=False)


# ------------------------------------------------------------------------------
# История заказа: /order 2552-02021
# ------------------------------------------------------------------------------


def build_order_history_text(order: dict | None, events: list[dict], max_len: int = 3800) -> str:
    order_id = order["order_id"] if order else (events[0].get("order_id", "") if events else "")
    lines: list[str] = []
    if order:
        cfg = OUTSOURCERS.get(order["outsourcer_key"])
        lines.append(f"📜 <b>Заказ <code>{order['order_id']}</code></b>")
        lines.append(f"Точка: {esc(POINTS.get(order['point_code'], order['point_code']))}")
        lines.append(f"Аутсорсер: {esc(cfg.title if cfg else order['outsourcer_key'])}")
        lines.append(f"Этап: {STAGE_LABELS.get(order['stage'], order['stage'])}")
        if order.get("no_repair"):
            lines.append(f"🚫 Без ремонта: {esc(order.get('work_scope') or '—')}")
        elif order.get("work_scope"):
            lines.append(
                f"Работы: {esc(order['work_scope'])} · {esc(order.get('price') or '—')} · {esc(order.get('repair_eta') or '—')}"
            )
    else:
        lines.append("📜 <b>Заказ в базе не найден, показываю только историю</b>")

    head = "\n".join(lines)
    rows = []
    for e in events:
        who = f" · {esc(e['actor'])}" if e.get("actor") else ""
        rows.append(f"{parse_dt(e['at']).strftime('%d.%m.%y %H:%M')}{who} — {esc(e['text'])}")

    budget = max_len - len(head) - 40
    kept: list[str] = []
    for row in reversed(rows):  # если истории много — показываем самые свежие записи
        if budget - len(row) - 1 < 0:
            kept.append("… более ранние записи не поместились")
            break
        kept.append(row)
        budget -= len(row) + 1
    kept.reverse()
    body = "\n".join(kept) if kept else "История пуста"
    return f"{head}\n\n<b>История:</b>\n{body}"


@router.message(Command("order"))
async def cmd_order(message: Message, bot: Bot) -> None:
    if not can_use_panel(message.from_user.id if message.from_user else None):
        return
    parts = (message.text or "").split(maxsplit=1)
    arg = normalize_order_token(parts[1]) if len(parts) > 1 else ""
    await safe_delete(message)
    found = ORDER_ID_RE.search(arg)
    if not found:
        await notice(bot, message, "Формат: <code>/order 2552-02021</code>")
        return
    order_id = found.group(0)
    order = await get_order(order_id)
    events = await get_events(order_id)
    if not order and not events:
        await notice(bot, message, f"Заказ <code>{order_id}</code> не найден")
        return
    for e in events:
        e["order_id"] = order_id
    await send_in_chat(bot, message, build_order_history_text(order, events))


# ------------------------------------------------------------------------------
# Запуск
# ------------------------------------------------------------------------------


def validate_config() -> None:
    """Подсказки по настройке при старте."""
    if not LOGISTICS_CHAT_ID:
        logging.warning("НАСТРОЙКА: не задан chat_id группы логистики")
    for code in POINTS:
        if not LOGISTICS_POINT_THREADS.get(code) and not LOGISTICS_FALLBACK_THREAD:
            logging.warning("НАСТРОЙКА: у логистики нет ветки для точки %s — сообщения пойдут в General", code)
    for cfg in OUTSOURCERS.values():
        if not cfg.chat_id:
            logging.warning("НАСТРОЙКА: аутсорсер «%s» не настроен (chat_id=0) — скрыт из выбора", cfg.title)
            continue
        if cfg.has_topics:
            for code in POINTS:
                if not cfg.point_threads.get(code) and not cfg.fallback_thread_id:
                    logging.warning(
                        "НАСТРОЙКА: у аутсорсера «%s» нет ветки для точки %s — сообщения пойдут в General",
                        cfg.title, code,
                    )
    if not CONTROL_CHAT_ID:
        logging.warning("НАСТРОЙКА: CONTROL_CHAT_ID=0 — согласование происходит в чате аутсорсера")
    if not APPROVER_USER_IDS:
        logging.warning("НАСТРОЙКА: APPROVER_USER_IDS пуст — согласовывать может любой участник чата")
    if not LOGISTICS_USER_IDS:
        logging.warning("НАСТРОЙКА: LOGISTICS_USER_IDS пуст — кнопки логистики доступны всем в чате")
    for cfg in configured_outsourcers().values():
        if not cfg.user_ids:
            logging.warning("НАСТРОЙКА: у аутсорсера «%s» не заданы user_ids — его кнопки доступны всем в чате", cfg.title)


async def main() -> None:
    if not BOT_TOKEN:
        print("ОШИБКА: задайте токен бота в переменной окружения BOT_TOKEN!")
        return

    await init_db()
    validate_config()
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True))
    dp = Dispatcher()
    dp.include_router(router)

    try:
        scheduler.add_job(
            watchdog_tick, "interval", seconds=20 if TEST_MODE else 60, args=[bot],
            id="watchdog", max_instances=1, coalesce=True, misfire_grace_time=60, replace_existing=True,
        )
        scheduler.add_job(
            run_daily_digest, "cron", hour=DIGEST_HOUR, minute=DIGEST_MINUTE, args=[bot],
            id="daily_digest", coalesce=True, misfire_grace_time=3600, replace_existing=True,
        )
        scheduler.start()
        print("Бот запущен! В группе логистики отправьте /panel, чтобы вывести стартовую кнопку.")
        await dp.start_polling(bot)
    finally:
        if scheduler.running:
            scheduler.shutdown(wait=False)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
