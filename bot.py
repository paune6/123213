import asyncio
import csv
import html
import io
import json
import logging
import os
import re
import secrets
import sqlite3

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from dotenv import load_dotenv

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest
)
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    BotCommand,
    BufferedInputFile
)

# ============================================
# МИЛЛЕР STARS — НАСТРОЙКИ
# ============================================

BASE_DIR = Path(__file__).resolve().parent

load_dotenv(BASE_DIR / ".env")

TOKEN = os.getenv("BOT_TOKEN")

ADMIN_ID = 7987319415

SUPPORT = os.getenv(
    "SUPPORT_USERNAME", ""
).lstrip("@")

# Реквизиты для оплаты
SBER_PHONE = "+7 909 338 45 56"
SBER_PHONE_RAW = "79093384556"

# Цены Stars (в копейках)
# Для пакетов используются цены, заданные вручную.
# Для произвольного количества 50–199 действует 1,40 ₽/шт.; от 200 — 1,35 ₽/шт.
STAR_PACKAGE_PRICES = {
    50: 7000,     # 70,00 ₽
    100: 13700,   # 137,00 ₽
    150: 20300,   # 203,00 ₽
    200: 27000,   # 270,00 ₽
}
STAR_PRICE_PER_STAR = 135  # 1,35 ₽ за звезду для остальных количеств
STAR_PAYMENT_FEE = 130    # +1,30 ₽ к сумме перевода
STAR_COST = 140           # текущая себестоимость: 1,40 ₽ за звезду
MIN_STARS = 50
MAX_STARS = 100000

# Premium: цена продажи и себестоимость (копейки)
PREMIUM = {
    3: 115000,
    6: 150000,
    12: 255000
}

PREMIUM_COST = {
    3: 100000,   # себестоимость 3 мес — 1 000 ₽
    6: 130000,   # 1 300 ₽
    12: 220000   # 2 200 ₽
}

# Конкурс завершается 5 января 2027 года в 18:00 по Москве.
MOSCOW_TZ = timezone(timedelta(hours=3))
CONTEST_END = datetime(2027, 1, 5, 18, 0, tzinfo=MOSCOW_TZ)
CONTEST_END_TEXT = "5 января 2027 года, 18:00 МСК"

if not TOKEN:
    raise ValueError(
        "Не указан BOT_TOKEN в файле .env"
    )

bot = Bot(
    token=TOKEN,
    default=DefaultBotProperties(
        parse_mode=ParseMode.HTML
    )
)

dp = Dispatcher()

dp.message.filter(
    F.chat.type == "private"
)

dp.callback_query.filter(
    F.message.chat.type == "private"
)

# ============================================
# БАЗА ДАННЫХ
# ============================================

db = sqlite3.connect(
    BASE_DIR / "miller_stars.db"
)

db.row_factory = sqlite3.Row

db.execute("PRAGMA journal_mode=WAL")

db.execute("""
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT UNIQUE NOT NULL,
    user_id INTEGER NOT NULL,
    username TEXT NOT NULL,
    product TEXT NOT NULL,
    recipient TEXT NOT NULL,
    amount INTEGER NOT NULL,
    payment_amount INTEGER NOT NULL DEFAULT 0,
    comment TEXT UNIQUE NOT NULL,
    status TEXT NOT NULL DEFAULT 'waiting',
    admin_notified INTEGER DEFAULT 0,
    user_notified INTEGER DEFAULT 0,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
)
""")

# Один билет на один успешно завершённый заказ. order_code защищён от дублей.
db.execute("""
CREATE TABLE IF NOT EXISTS contest_tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    order_code TEXT NOT NULL UNIQUE,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
)
""")

# Здесь хранятся фото и подпись конкурсного поста.
db.execute("""
CREATE TABLE IF NOT EXISTS contest_settings (
    setting_key TEXT PRIMARY KEY,
    setting_value TEXT NOT NULL
)
""")

# Заявки на разработку ботов и сайтов.
db.execute("""
CREATE TABLE IF NOT EXISTS development_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    username TEXT NOT NULL,
    full_name TEXT NOT NULL,
    request_type TEXT NOT NULL,
    description TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'new',
    admin_message_id INTEGER,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS development_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id INTEGER NOT NULL,
    sender TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(request_id) REFERENCES development_requests(id)
)
""")

db.execute("CREATE INDEX IF NOT EXISTS idx_dev_requests_status ON development_requests(status, updated_at)")
db.execute("CREATE INDEX IF NOT EXISTS idx_dev_messages_request ON development_messages(request_id, id)")

db.commit()


# ============================================
# МИГРАЦИЯ / ПЕРЕСОЗДАНИЕ СТАРОЙ БД
# ============================================

def migrate_orders_table():
    existing = {
        row["name"]
        for row in db.execute(
            "PRAGMA table_info(orders)"
        ).fetchall()
    }

    needed = {
        "comment": "TEXT",
        "payment_amount": "INTEGER NOT NULL DEFAULT 0",
        "admin_notified": "INTEGER DEFAULT 0",
        "user_notified": "INTEGER DEFAULT 0",
        "created_at": "TEXT DEFAULT CURRENT_TIMESTAMP",
    }

    for column, definition in needed.items():
        if column not in existing:
            try:
                db.execute(
                    f"ALTER TABLE orders "
                    f"ADD COLUMN {column} {definition}"
                )
            except sqlite3.OperationalError:
                pass

    db.commit()


def rebuild_orders_table():
    columns = {
        row["name"]
        for row in db.execute(
            "PRAGMA table_info(orders)"
        ).fetchall()
    }

    if "request_id" not in columns:
        return

    logging.info(
        "Пересоздаём таблицу orders (убираем request_id)"
    )

    db.execute("ALTER TABLE orders RENAME TO orders_old")

    db.execute("""
    CREATE TABLE orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT UNIQUE NOT NULL,
        user_id INTEGER NOT NULL,
        username TEXT NOT NULL,
        product TEXT NOT NULL,
        recipient TEXT NOT NULL,
        amount INTEGER NOT NULL,
        payment_amount INTEGER NOT NULL DEFAULT 0,
        comment TEXT UNIQUE NOT NULL,
        status TEXT NOT NULL DEFAULT 'waiting',
        admin_notified INTEGER DEFAULT 0,
        user_notified INTEGER DEFAULT 0,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """)

    old_cols = {
        row["name"]
        for row in db.execute(
            "PRAGMA table_info(orders_old)"
        ).fetchall()
    }

    comment_expr = "comment" if "comment" in old_cols else "NULL"
    status_expr = "status" if "status" in old_cols else "'error'"
    admin_expr = "admin_notified" if "admin_notified" in old_cols else "0"
    user_expr = "user_notified" if "user_notified" in old_cols else "0"
    payment_expr = "payment_amount" if "payment_amount" in old_cols else "amount"
    created_expr = (
        "created_at" if "created_at" in old_cols
        else "CURRENT_TIMESTAMP"
    )

    db.execute(f"""
        INSERT INTO orders (
            code, user_id, username, product, recipient,
            amount, payment_amount, comment, status,
            admin_notified, user_notified, created_at
        )
        SELECT
            code, user_id, username, product, recipient,
            amount, {payment_expr}, {comment_expr}, {status_expr},
            {admin_expr}, {user_expr}, {created_expr}
        FROM orders_old
    """)

    db.execute("DROP TABLE orders_old")
    db.commit()


migrate_orders_table()
rebuild_orders_table()

# ============================================
# PREMIUM ЭМОДЗИ
# ============================================

EMOJI_FILE = BASE_DIR / "premium_emoji.json"

EMOJI_NAMES = {
    "💫": "Логотип",
    "⭐": "Stars",
    "💎": "Premium",
    "🔥": "Выгода",
    "💰": "Цена",
    "👤": "Профиль",
    "📦": "Заказы",
    "🎁": "Подарок",
    "✅": "Успешно",
    "❌": "Отмена",
    "⏳": "Ожидание",
    "💬": "Поддержка",
    "💙": "Сердце",
    "🔔": "Уведомление",
    "👑": "Админ",
    "📊": "Статистика",
    "⚡": "Скорость",
    "🚀": "Ускорение",
    "📖": "Информация",
    "🧾": "Заказ",
    "💳": "Оплата",
    "🏠": "Меню",
    "📅": "Дата",
    "🔐": "Безопасность",
    "👋": "Приветствие",
    "🎨": "Оформление",
    "🆔": "ID",
    "✏️": "Изменить",
    "🔄": "Проверка",
    "🌟": "Звезда"
}

# Дополнительные иконки для всех разделов бота
EMOJI_NAMES.update({'⚠️': 'Внимание', '✍️': 'Описание', '➕': 'Плюс', '🌐': 'Сайт', '🎟': 'Билеты', '👥': 'Пользователи', '💵': 'Деньги', '📄': 'Документ', '📉': 'Расходы', '📋': 'Список', '📌': 'Метка', '📢': 'Рассылка', '📤': 'Отправка', '📱': 'Телефон', '🔎': 'Поиск', '🔗': 'Ссылка', '🗑': 'Удаление', '🛠': 'В работе', '🤖': 'Бот', '🧩': 'Заявка'})



def load_emojis():
    try:
        data = json.loads(
            EMOJI_FILE.read_text(
                encoding="utf-8"
            )
        )

        if isinstance(data, dict):
            return {
                key: str(value)
                for key, value in data.items()
                if key in EMOJI_NAMES
                and str(value).isdigit()
            }

    except (OSError, json.JSONDecodeError):
        pass

    return {}


EMOJIS = load_emojis()


def save_emojis():
    EMOJI_FILE.write_text(
        json.dumps(
            EMOJIS,
            ensure_ascii=False,
            indent=4
        ),
        encoding="utf-8"
    )


def design(text):
    for emoji, emoji_id in EMOJIS.items():

        custom = (
            f'<tg-emoji emoji-id="{emoji_id}">'
            f'{emoji}</tg-emoji>'
        )

        text = text.replace(emoji, custom)

    return text


def plain_keyboard(markup):
    if markup is None:
        return None

    rows = []

    for row in markup.inline_keyboard:
        new_row = []

        for button in row:
            data = button.model_dump(
                exclude_none=True
            )

            data.pop("icon_custom_emoji_id", None)
            data.pop("style", None)

            new_row.append(
                InlineKeyboardButton(**data)
            )

        rows.append(new_row)

    return InlineKeyboardMarkup(
        inline_keyboard=rows
    )


async def send(chat_id, text, markup=None):
    try:
        return await bot.send_message(
            chat_id,
            design(text),
            reply_markup=markup
        )

    except TelegramBadRequest:
        return await bot.send_message(
            chat_id,
            text,
            reply_markup=plain_keyboard(markup)
        )


async def edit(call, text, markup=None):
    try:
        await call.message.edit_text(
            design(text),
            reply_markup=markup
        )

    except TelegramBadRequest as error:

        if "message is not modified" in str(error):
            return

        try:
            await call.message.edit_text(
                text,
                reply_markup=plain_keyboard(markup)
            )

        except TelegramBadRequest:
            await send(
                call.from_user.id,
                text,
                markup
            )


# ============================================
# СОСТОЯНИЯ
# ============================================

class Order(StatesGroup):
    amount = State()
    recipient = State()
    confirm = State()


class Payment(StatesGroup):
    screenshot = State()


class EmojiSetup(StatesGroup):
    bulk = State()
    waiting = State()


class AdminStates(StatesGroup):
    broadcast = State()
    find_order = State()
    contest_post = State()
    dev_reply = State()


class DevelopmentStates(StatesGroup):
    description = State()
    followup = State()


# ============================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ============================================

def esc(value):
    return html.escape(str(value))


def money(value):
    rubles, remainder = divmod(value, 100)

    result = f"{rubles:,}".replace(",", " ")

    if remainder:
        result += f",{remainder:02d}"

    return result


def star_price(count):
    """Цена Stars: пакеты по прайсу; нестандартные количества — по тарифу."""
    if count in STAR_PACKAGE_PRICES:
        return STAR_PACKAGE_PRICES[count]
    if count < 200:
        return count * 140  # 1,40 ₽/шт. для нестандартного количества до 199
    return count * STAR_PRICE_PER_STAR


def star_payment_amount(count):
    """Сумма перевода: цена Stars плюс фиксированная доплата 1,30 ₽."""
    return star_price(count) + STAR_PAYMENT_FEE


def contest_is_active():
    """Проверяет, не завершился ли конкурс по московскому времени."""
    return datetime.now(MOSCOW_TZ) <= CONTEST_END


def contest_ticket_count(user_id):
    return db.execute(
        "SELECT COUNT(*) FROM contest_tickets WHERE user_id=?",
        (user_id,)
    ).fetchone()[0]


def get_contest_post():
    rows = db.execute(
        "SELECT setting_key, setting_value FROM contest_settings"
    ).fetchall()
    settings = {row["setting_key"]: row["setting_value"] for row in rows}
    photo_id = settings.get("photo_file_id")
    caption = settings.get("caption")
    if not photo_id or not caption:
        return None
    return photo_id, caption


def save_contest_post(photo_id, caption):
    db.execute(
        """
        INSERT INTO contest_settings(setting_key, setting_value)
        VALUES ('photo_file_id', ?)
        ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value
        """,
        (photo_id,)
    )
    db.execute(
        """
        INSERT INTO contest_settings(setting_key, setting_value)
        VALUES ('caption', ?)
        ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value
        """,
        (caption,)
    )
    db.commit()


def generate_code():
    for _ in range(100):

        code = str(
            secrets.randbelow(900000) + 100000
        )

        exists = db.execute(
            "SELECT 1 FROM orders WHERE code=?",
            (code,)
        ).fetchone()

        if not exists:
            return code

    raise RuntimeError(
        "Не удалось создать номер заказа"
    )


def generate_comment():
    for _ in range(100):

        comment = str(
            secrets.randbelow(9000) + 1000
        )

        exists = db.execute(
            "SELECT 1 FROM orders WHERE comment=?",
            (comment,)
        ).fetchone()

        if not exists:
            return comment

    raise RuntimeError(
        "Не удалось создать комментарий"
    )


def btn(text, data, emoji=None):

    options = {
        "text": text,
        "callback_data": data
    }

    if emoji:

        emoji_id = EMOJIS.get(emoji)

        if (
            emoji_id
            and "icon_custom_emoji_id"
            in InlineKeyboardButton.model_fields
        ):
            options["icon_custom_emoji_id"] = emoji_id

        else:
            options["text"] = f"{emoji} {text}"

    return InlineKeyboardButton(**options)


def kb(rows):
    return InlineKeyboardMarkup(
        inline_keyboard=rows
    )


def main_kb():
    return kb([
        [
            btn("Купить звёзды", "stars", "⭐"),
            btn("Premium", "premium", "💎")
        ],
        [
            btn("Мой профиль", "profile", "👤"),
            btn("Мои заказы", "orders", "📦")
        ],
        [
            btn("Мои билеты", "my_tickets", "🎟")
        ],
        [
            btn("Купить бота", "buy_bot", "🤖"),
            btn("Купить сайт", "buy_site", "🌐")
        ],
        [
            btn("Поддержка", "support", "💬"),
            btn("О сервисе", "info", "📖")
        ]
    ])


def back_kb():
    return kb([
        [
            btn("Главное меню", "home", "🏠")
        ]
    ])


def admin_order_kb(code):
    return kb([
        [
            btn(
                "Завершить заказ",
                f"done:{code}",
                "✅"
            )
        ],
        [
            btn(
                "Отклонить",
                f"reject:{code}",
                "❌"
            )
        ]
    ])


def welcome(name):
    if contest_is_active():
        contest_notice = (
            f"🎁 <b>Розыгрыш до {CONTEST_END_TEXT}!</b>\n"
            "За каждый успешно завершённый заказ начисляется 1 билет."
        )
    else:
        contest_notice = "🎁 Розыгрыш завершён. Спасибо за участие!"

    return (
        "💫 <b>Миллер Stars</b>\n\n"

        f"👋 Привет, <b>{esc(name)}</b>!\n\n"

        "Добро пожаловать в магазин "
        "Telegram Stars и Premium.\n\n"

        f"{contest_notice}\n\n"

        "<blockquote>"
        "⭐ <b>Telegram Stars</b>\n"
        "От 70 ₽ за 50 звёзд (к переводу 71,30 ₽)\n\n"

        "💎 <b>Telegram Premium</b>\n"
        "От 1 150 ₽ за подписку"
        "</blockquote>\n\n"

        "🎁 Для себя и в подарок друзьям.\n\n"

        "💳 Оплата переводом на Сбер.\n\n"

        "<b>Выберите интересующий раздел ↓</b>"
    )


# ============================================
# ГЛАВНОЕ МЕНЮ
# ============================================

@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):

    await state.clear()

    db.execute(
        """
        INSERT INTO users(user_id, username)
        VALUES (?, ?)
        ON CONFLICT(user_id)
        DO UPDATE SET username=excluded.username
        """,
        (
            message.from_user.id,
            message.from_user.username
        )
    )

    db.commit()

    await send(
        message.chat.id,
        welcome(message.from_user.first_name),
        main_kb()
    )


@dp.callback_query(F.data == "home")
async def home(call: CallbackQuery, state: FSMContext):

    await state.clear()
    await call.answer()

    await edit(
        call,
        welcome(call.from_user.first_name),
        main_kb()
    )


@dp.callback_query(F.data == "my_tickets")
async def my_tickets(call: CallbackQuery, state: FSMContext):

    await state.clear()
    await call.answer()

    count = contest_ticket_count(call.from_user.id)

    if contest_is_active():
        contest_status = (
            f"🎁 Конкурс идёт до <b>{CONTEST_END_TEXT}</b>.\n"
            "За каждый успешно завершённый заказ начисляется 1 билет."
        )
    else:
        contest_status = "⏰ Приём билетов завершён. Ожидайте итоги розыгрыша."

    await edit(
        call,
        "🎟 <b>Мои билеты</b>\n\n"
        f"У вас билетов: <b>{count}</b>\n\n"
        f"{contest_status}",
        back_kb()
    )


# ============================================
# TELEGRAM STARS
# ============================================

@dp.callback_query(F.data == "stars")
async def stars(call: CallbackQuery, state: FSMContext):

    await state.clear()
    await call.answer()

    amounts = [
        50, 100,
        150, 200,
        250, 500,
        1000, 2500,
        5000, 10000
    ]

    rows = []

    for i in range(0, len(amounts), 2):
        rows.append([
            btn(
                f"{n} ⭐ · {money(star_price(n))} ₽ → {money(star_payment_amount(n))} ₽",
                f"star:{n}",
                "⭐"
            )
            for n in amounts[i:i + 2]
        ])

    rows.append([
        btn(
            "Своё количество",
            "custom",
            "✏️"
        )
    ])

    rows.append([
        btn("Главное меню", "home", "🏠")
    ])

    await edit(
        call,

        "⭐ <b>Telegram Stars</b>\n\n"

        "Откройте новые возможности Telegram.\n\n"

        "<blockquote>"
        "🎁 Подарки друзьям\n"
        "💙 Поддержка авторов\n"
        "🚀 Цифровые товары"
        "</blockquote>\n\n"

        "💰 <b>Прайс:</b>\n"
        "50 ⭐ — 70 ₽ (к переводу 71,30 ₽)\n"
        "100 ⭐ — 137 ₽ (к переводу 138,30 ₽)\n"
        "150 ⭐ — 203 ₽ (к переводу 204,30 ₽)\n"
        "200 ⭐ — 270 ₽ (к переводу 271,30 ₽)\n"
        "От 200 ⭐ — 1,35 ₽ за звезду\n\n"
        "➕ К сумме перевода добавляется 1,30 ₽.\n"
        "📦 Минимум: <b>50 звёзд</b>\n\n"

        "<i>Выберите количество звёзд ↓</i>",

        kb(rows)
    )


@dp.callback_query(F.data.startswith("star:"))
async def select_star(
    call: CallbackQuery,
    state: FSMContext
):

    raw = call.data.split(":")[1]

    if not raw.isdigit():
        await call.answer("Ошибка количества")
        return

    count = int(raw)

    if not MIN_STARS <= count <= MAX_STARS:
        await call.answer("Неверное количество")
        return

    await state.clear()
    await call.answer()

    await state.update_data(
        product=f"{count} Telegram Stars ⭐",
        amount=star_price(count),
        payment_amount=star_payment_amount(count)
    )

    await ask_recipient(
        call.from_user.id,
        state
    )


@dp.callback_query(F.data == "custom")
async def custom(call: CallbackQuery, state: FSMContext):

    await state.clear()
    await call.answer()
    await state.set_state(Order.amount)

    await edit(
        call,

        "✏️ <b>Своё количество</b>\n\n"

        "<blockquote>"
        "⭐ Минимум: 50\n"
        "⭐ Максимум: 100 000\n"
        "💰 Нестандартное количество 50–199: 1,40 ₽/шт.\n"
        "От 200: 1,35 ₽/шт.\n"
        "➕ К переводу добавляется 1,30 ₽."
        "</blockquote>\n\n"

        "Введите количество звёзд.\n\n"
        "Например: <code>350</code>",

        back_kb()
    )


# ============================================
# TELEGRAM PREMIUM
# ============================================

@dp.callback_query(F.data == "premium")
async def premium(call: CallbackQuery, state: FSMContext):

    await state.clear()
    await call.answer()

    await edit(
        call,

        "💎 <b>Telegram Premium</b>\n\n"

        "Откройте больше возможностей Telegram.\n\n"

        "<blockquote>"
        "⚡ Ускоренная загрузка файлов\n"
        "🚀 Увеличенные лимиты\n"
        "🎨 Эксклюзивные стикеры\n"
        "💎 Значок Premium\n"
        "🎁 Дополнительные возможности"
        "</blockquote>\n\n"

        "🔥 <b>Выгодное предложение</b>\n"
        "12 месяцев — 212,50 ₽ в месяц.\n\n"

        "<i>Выберите срок подписки ↓</i>",

        kb([
            [
                btn(
                    "3 месяца · 1 150 ₽",
                    "prem:3",
                    "💎"
                )
            ],
            [
                btn(
                    "6 месяцев · 1 500 ₽",
                    "prem:6",
                    "💎"
                )
            ],
            [
                btn(
                    "12 месяцев · 2 550 ₽",
                    "prem:12",
                    "🔥"
                )
            ],
            [
                btn(
                    "Главное меню",
                    "home",
                    "🏠"
                )
            ]
        ])
    )


@dp.callback_query(F.data.startswith("prem:"))
async def select_premium(
    call: CallbackQuery,
    state: FSMContext
):

    raw = call.data.split(":")[1]

    if raw not in {"3", "6", "12"}:
        await call.answer("Ошибка подписки")
        return

    months = int(raw)

    await state.clear()
    await call.answer()

    await state.update_data(
        product=f"Telegram Premium · {months} мес. 💎",
        amount=PREMIUM[months]
    )

    await ask_recipient(
        call.from_user.id,
        state
    )


# ============================================
# ВЫБОР ПОЛУЧАТЕЛЯ
# ============================================

async def ask_recipient(chat_id, state):

    await state.set_state(Order.recipient)

    data = await state.get_data()

    await send(
        chat_id,

        "🎁 <b>Получатель заказа</b>\n\n"

        "<blockquote>"
        f"📦 {esc(data['product'])}\n"
        f"💰 Цена: {money(data['amount'])} ₽\n"
        f"💳 К переводу: {money(data.get('payment_amount', data['amount']))} ₽"
        "</blockquote>\n\n"

        "Кому отправить покупку?\n\n"

        "Введите <b>@username</b> получателя "
        "или нажмите кнопку ниже.\n\n"

        "<i>Пример: @username</i>",

        kb([
            [
                btn("Купить себе", "myself", "👤")
            ],
            [
                btn("Отменить", "home", "❌")
            ]
        ])
    )


@dp.callback_query(
    Order.recipient,
    F.data == "myself"
)
async def myself(call: CallbackQuery, state: FSMContext):

    username = call.from_user.username

    if not username:

        await call.answer(
            "Установите username в Telegram.",
            show_alert=True
        )
        return

    await call.answer()

    await state.update_data(
        recipient=f"@{username}"
    )

    await show_confirm(
        call.from_user.id,
        state
    )


# ============================================
# ОФОРМЛЕНИЕ ЗАКАЗА
# ============================================

async def show_confirm(chat_id, state):

    await state.set_state(Order.confirm)

    data = await state.get_data()

    await send(
        chat_id,

        "🧾 <b>Оформление заказа</b>\n\n"

        "Проверьте данные перед оплатой.\n\n"

        "<blockquote>"
        "📦 <b>Товар</b>\n"
        f"{esc(data['product'])}\n\n"

        "👤 <b>Получатель</b>\n"
        f"{esc(data['recipient'])}\n\n"

        "💰 <b>Стоимость</b>\n"
        f"{money(data['amount'])} ₽\n"
        "💳 <b>К переводу</b>\n"
        f"{money(data.get('payment_amount', data['amount']))} ₽"
        "</blockquote>\n\n"

        "💳 <b>Способ оплаты</b>\n"
        "Перевод на карту Сбербанка.\n\n"

        "После нажатия кнопки бот выдаст "
        "реквизиты и уникальный комментарий "
        "к переводу.",

        kb([
            [
                btn(
                    "Перейти к оплате",
                    "pay_sber",
                    "💳"
                )
            ],
            [
                btn(
                    "Изменить получателя",
                    "change_user",
                    "✏️"
                )
            ],
            [
                btn("Отменить", "home", "❌")
            ]
        ])
    )


@dp.callback_query(
    Order.confirm,
    F.data == "change_user"
)
async def change_user(
    call: CallbackQuery,
    state: FSMContext
):

    await call.answer()

    await ask_recipient(
        call.from_user.id,
        state
    )


# ============================================
# ОПЛАТА ПЕРЕВОДОМ НА СБЕР
# ============================================

def payment_text(order):

    return (
        "💳 <b>Оплата переводом на Сбер</b>\n\n"

        f"🧾 Номер заказа: <code>#{order['code']}</code>\n\n"

        "<blockquote>"
        f"📦 {esc(order['product'])}\n"
        f"👤 {esc(order['recipient'])}\n"
        f"💰 Цена: {money(order['amount'])} ₽\n"
        f"💳 Перевести: {money(order['payment_amount'] or order['amount'])} ₽"
        "</blockquote>\n\n"

        "📱 <b>Номер получателя</b>\n"
        f"<code>{SBER_PHONE}</code>\n\n"

        "💬 <b>Комментарий к переводу</b>\n"
        f"<code>{order['comment']}</code>\n\n"

        "⚠️ <b>Важно:</b> обязательно укажите "
        "комментарий <b>ровно этими цифрами</b> — "
        "по нему администратор найдёт ваш платёж.\n\n"

        "После перевода отправьте <b>скриншот</b> "
        "чека в этот чат."
    )


def payment_kb():
    return kb([
        [
            btn(
                "Отправить скриншот",
                "send_screenshot",
                "📤"
            )
        ],
        [
            btn(
                "Главное меню",
                "home",
                "🏠"
            )
        ]
    ])


@dp.callback_query(F.data == "pay_sber")
async def pay_sber(
    call: CallbackQuery,
    state: FSMContext
):

    data = await state.get_data()

    if not data.get("product") or not data.get("amount"):
        await call.answer(
            "Заявка устарела. Начните заново.",
            show_alert=True
        )
        return

    user_id = call.from_user.id

    active = db.execute(
        """
        SELECT COUNT(*) FROM orders
        WHERE user_id=?
        AND status IN ('waiting', 'processing')
        """,
        (user_id,)
    ).fetchone()[0]

    if active >= 3:
        await call.answer(
            "У вас уже есть 3 активных заказа.",
            show_alert=True
        )
        return

    code = generate_code()
    comment = generate_comment()

    username = (
        f"@{call.from_user.username}"
        if call.from_user.username
        else "Без username"
    )

    db.execute(
        """
        INSERT INTO orders (
            code,
            user_id,
            username,
            product,
            recipient,
            amount,
            payment_amount,
            comment,
            status
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'waiting')
        """,
        (
            code,
            user_id,
            username,
            data["product"],
            data["recipient"],
            data["amount"],
            data.get("payment_amount", data["amount"]),
            comment
        )
    )

    db.commit()

    order = db.execute(
        "SELECT * FROM orders WHERE code=?",
        (code,)
    ).fetchone()

    await state.clear()
    await call.answer()

    await edit(
        call,
        payment_text(order),
        payment_kb()
    )


# ============================================
# ПРИЁМ СКРИНШОТА
# ============================================

@dp.callback_query(F.data == "send_screenshot")
async def ask_screenshot(
    call: CallbackQuery,
    state: FSMContext
):

    await call.answer()
    await state.set_state(Payment.screenshot)

    await send(
        call.from_user.id,

        "📤 <b>Отправьте скриншот перевода</b>\n\n"

        "Пришлите скриншот чека <b>одним "
        "сообщением</b> (фото или документ).\n\n"

        "⚠️ Без скриншота заказ не будет "
        "передан администратору.",

        kb([
            [
                btn("Отменить", "home", "❌")
            ]
        ])
    )


@dp.message(Payment.screenshot, F.photo | F.document)
async def receive_screenshot(
    message: Message,
    state: FSMContext
):

    user_id = message.from_user.id

    order = db.execute(
        """
        SELECT * FROM orders
        WHERE user_id=? AND status='waiting'
        ORDER BY id DESC LIMIT 1
        """,
        (user_id,)
    ).fetchone()

    if not order:

        await state.clear()

        await send(
            message.chat.id,
            "❌ Активный заказ не найден. "
            "Оформите заказ заново.",
            back_kb()
        )
        return

    await state.clear()

    admin_caption = (
        f"💬 Комментарий: <code>{order['comment']}</code>\n"
        f"🧾 Заказ: <code>#{order['code']}</code>\n"
        f"💰 К переводу: {money(order['payment_amount'] or order['amount'])} ₽"
    )

    try:

        if message.photo:
            await bot.send_photo(
                ADMIN_ID,
                message.photo[-1].file_id,
                caption=admin_caption,
                reply_markup=admin_order_kb(order["code"])
            )
        else:
            await bot.send_document(
                ADMIN_ID,
                message.document.file_id,
                caption=admin_caption,
                reply_markup=admin_order_kb(order["code"])
            )

    except TelegramAPIError:

        logging.exception(
            "Не удалось отправить скриншот админу"
        )

        await send(
            message.chat.id,
            "❌ Не удалось отправить скриншот. "
            "Попробуйте ещё раз.",
            back_kb()
        )
        return

    db.execute(
        """
        UPDATE orders
        SET status='processing',
            admin_notified=1
        WHERE code=?
        """,
        (order["code"],)
    )

    db.commit()

    await send(
        message.chat.id,

        "✅ <b>Скриншот получен!</b>\n\n"

        f"🧾 Заказ: <code>#{order['code']}</code>\n"
        f"💬 Комментарий: <code>{order['comment']}</code>\n\n"

        "⏳ Администратор проверит перевод "
        "и выдаст заказ.\n\n"

        "🔔 Ожидайте уведомления.",

        kb([
            [
                btn("Мои заказы", "orders", "📦")
            ],
            [
                btn("Главное меню", "home", "🏠")
            ]
        ])
    )


@dp.message(Payment.screenshot)
async def screenshot_invalid(message: Message):
    await send(
        message.chat.id,

        "❌ <b>Нужен скриншот</b>\n\n"

        "Отправьте фото или документ "
        "с чеком перевода.",

        kb([
            [
                btn("Отменить", "home", "❌")
            ]
        ])
    )


# ============================================
# АДМИН: ПОДТВЕРЖДЕНИЕ ЗАКАЗА
# ============================================

def admin_order_text(order):

    return (
        "🔔 <b>Заказ ожидает проверки</b>\n\n"

        f"🧾 Заказ <code>#{order['code']}</code>\n\n"

        "<blockquote>"
        f"👤 Покупатель: {esc(order['username'])}\n"
        f"🆔 <code>{order['user_id']}</code>\n\n"

        f"📦 {esc(order['product'])}\n"
        f"🎁 {esc(order['recipient'])}\n"
        f"💰 Цена: {money(order['amount'])} ₽\n"
        f"💳 К переводу: {money(order['payment_amount'] or order['amount'])} ₽\n"
        f"💬 Комментарий: <code>{order['comment']}</code>"
        "</blockquote>\n\n"

        "Проверьте поступление перевода "
        "и нажмите кнопку ниже."
    )


@dp.callback_query(
    F.data.startswith("done:")
    | F.data.startswith("reject:")
)
async def process_order(call: CallbackQuery):

    if call.from_user.id != ADMIN_ID:

        await call.answer(
            "Нет доступа",
            show_alert=True
        )
        return

    action, code = call.data.split(":", 1)

    order = db.execute(
        "SELECT * FROM orders WHERE code=?",
        (code,)
    ).fetchone()

    if not order or order["status"] != "processing":

        await call.answer(
            "Заказ уже обработан.",
            show_alert=True
        )
        return

    if action == "done":

        status = "done"
        label = "✅ Заказ завершён"

    else:

        status = "rejected"
        label = "❌ Заказ отклонён"

    result = db.execute(
        """
        UPDATE orders
        SET status=?
        WHERE code=? AND status='processing'
        """,
        (status, code)
    )

    ticket_added = False
    if result.rowcount == 1 and status == "done" and contest_is_active():
        ticket_result = db.execute(
            """
            INSERT OR IGNORE INTO contest_tickets(user_id, order_code)
            VALUES (?, ?)
            """,
            (order["user_id"], code)
        )
        ticket_added = ticket_result.rowcount == 1

    db.commit()

    if result.rowcount != 1:

        await call.answer("Уже обработано")
        return

    await call.answer("Статус обновлён!")

    await edit(
        call,

        f"<b>{label}</b>\n\n"

        f"🧾 #{code}\n"
        f"📦 {esc(order['product'])}\n"
        f"👤 {esc(order['recipient'])}\n"
        f"💰 Цена: {money(order['amount'])} ₽\n"
        f"💳 К переводу: {money(order['payment_amount'] or order['amount'])} ₽\n"
        f"💬 {order['comment']}"
    )

    try:

        ticket_notice = ""
        if ticket_added:
            ticket_total = contest_ticket_count(order["user_id"])
            ticket_notice = (
                "\n\n🎟 Вам начислен <b>1 билет</b> в розыгрыше!\n"
                f"Всего у вас билетов: <b>{ticket_total}</b>."
            )

        await send(
            order["user_id"],

            f"<b>{label}</b>\n\n"

            f"🧾 Номер: <code>#{code}</code>\n\n"

            "<blockquote>"
            f"📦 {esc(order['product'])}\n"
            f"🎁 {esc(order['recipient'])}"
            "</blockquote>\n\n"

            "💙 Спасибо, что выбрали Миллер Stars!"
            f"{ticket_notice}",

            kb([
                [btn("Мои билеты", "my_tickets", "🎟")],
                [btn("Главное меню", "home", "🏠")]
            ])
        )

    except TelegramAPIError:

        await send(
            ADMIN_ID,
            "❌ Не удалось уведомить пользователя."
        )


# ============================================
# ЗАКАЗ РАЗРАБОТКИ БОТА ИЛИ САЙТА
# ============================================

def dev_type_label(request_type):
    return "Разработка Telegram-бота 🤖" if request_type == "bot" else "Разработка сайта 🌐"


def dev_status_label(status):
    return {
        "new": "🆕 Новая",
        "in_progress": "🛠 В работе",
        "answered": "💬 Есть ответ",
        "closed": "✅ Закрыта",
    }.get(status, "Неизвестно")


def dev_request_keyboard(request_id, status="new"):
    rows = []
    if status != "closed":
        rows.append([btn("Ответить", f"dev_reply:{request_id}", "💬")])
        if status != "in_progress":
            rows.append([btn("Взять в работу", f"dev_work:{request_id}", "🛠")])
        rows.append([btn("Закрыть заявку", f"dev_close:{request_id}", "✅")])
    rows.append([btn("Открыть заявку", f"dev_view:{request_id}", "📄")])
    rows.append([btn("Все заявки", "admin_dev_requests", "📋")])
    return kb(rows)


def dev_user_keyboard(request_id, closed=False):
    rows = []
    if not closed:
        rows.append([btn("Ответить / уточнить детали", f"dev_followup:{request_id}", "💬")])
    rows.append([btn("Главное меню", "home", "🏠")])
    return kb(rows)


def get_dev_request(request_id):
    return db.execute(
        "SELECT * FROM development_requests WHERE id=?",
        (request_id,)
    ).fetchone()


def dev_admin_text(request):
    # Первоначальная идея отображается отдельно, поэтому она не потеряется
    # даже после длинной переписки.
    history = db.execute(
        """
        SELECT sender, message, created_at
        FROM development_messages
        WHERE request_id=?
          AND id <> (SELECT MIN(id) FROM development_messages WHERE request_id=?)
        ORDER BY id DESC LIMIT 6
        """,
        (request["id"], request["id"])
    ).fetchall()
    history = list(reversed(history))

    description = request["description"]
    if len(description) > 1200:
        description = description[:1200] + "…"

    text = (
        f"🧩 <b>Заявка DEV-{request['id']:05d}</b>\n\n"
        f"📌 Тип: <b>{dev_type_label(request['request_type'])}</b>\n"
        f"📊 Статус: <b>{dev_status_label(request['status'])}</b>\n"
        f"👤 Клиент: <b>{esc(request['full_name'])}</b>\n"
        f"🔗 Username: {esc(request['username'])}\n"
        f"🆔 ID: <code>{request['user_id']}</code>\n"
        f"📅 Создана: {esc(request['created_at'])}\n\n"
        f"<b>Первоначальная идея:</b>\n{esc(description)}\n"
    )
    for item in history:
        who = "Клиент" if item["sender"] == "user" else "Администратор"
        message_text = item["message"]
        if len(message_text) > 350:
            message_text = message_text[:350] + "…"
        text += f"\n<b>{who}:</b> {esc(message_text)}\n"
    return text


@dp.callback_query(F.data.in_({"buy_bot", "buy_site"}))
async def start_development_request(call: CallbackQuery, state: FSMContext):
    await state.clear()
    request_type = "bot" if call.data == "buy_bot" else "site"
    await state.update_data(dev_request_type=request_type)
    await state.set_state(DevelopmentStates.description)
    await call.answer()

    await edit(
        call,
        f"{dev_type_label(request_type)}\n\n"
        "Опишите вашу идею: для чего нужен проект, какие функции должны быть, "
        "как он должен выглядеть и какие есть пожелания.\n\n"
        "После отправки заявки администратор лично свяжется с вами и обсудит "
        "возможности, сроки разработки и стоимость.\n\n"
        "✍️ Напишите описание одним сообщением.",
        back_kb()
    )


@dp.message(DevelopmentStates.description)
async def submit_development_request(message: Message, state: FSMContext):
    description = (message.text or "").strip()
    if not description:
        await send(message.chat.id, "Отправьте описание текстом, пожалуйста.", back_kb())
        return
    if len(description) > 3500:
        await send(message.chat.id, "Описание слишком длинное. Уместите его в одно сообщение до 3500 символов.", back_kb())
        return

    data = await state.get_data()
    request_type = data.get("dev_request_type", "bot")
    user = message.from_user
    username = f"@{user.username}" if user.username else "Не указан"
    full_name = user.full_name or "Без имени"

    cursor = db.execute(
        """
        INSERT INTO development_requests
            (user_id, username, full_name, request_type, description, status)
        VALUES (?, ?, ?, ?, ?, 'new')
        """,
        (user.id, username, full_name, request_type, description)
    )
    request_id = cursor.lastrowid
    db.execute(
        "INSERT INTO development_messages(request_id, sender, message) VALUES (?, 'user', ?)",
        (request_id, description)
    )
    db.commit()
    await state.clear()

    request = get_dev_request(request_id)
    try:
        admin_message = await send(
            ADMIN_ID,
            dev_admin_text(request),
            dev_request_keyboard(request_id, "new")
        )
        db.execute(
            "UPDATE development_requests SET admin_message_id=? WHERE id=?",
            (admin_message.message_id, request_id)
        )
        db.commit()
        admin_notice = "Администратор получил вашу заявку."
    except TelegramAPIError:
        logging.exception("Не удалось отправить заявку DEV-%05d администратору", request_id)
        admin_notice = "Заявка сохранена, но уведомление администратору не отправилось. Попробуйте позже обратиться в поддержку."

    await send(
        message.chat.id,
        "✅ <b>Заявка отправлена!</b>\n\n"
        f"Номер: <code>DEV-{request_id:05d}</code>\n"
        f"Тип: {dev_type_label(request_type)}\n\n"
        f"{admin_notice}\n"
        "Он уточнит детали, сроки и стоимость разработки. Ответ придёт сюда, в этот чат.",
        dev_user_keyboard(request_id)
    )


@dp.callback_query(F.data.startswith("dev_followup:"))
async def start_development_followup(call: CallbackQuery, state: FSMContext):
    try:
        request_id = int(call.data.split(":", 1)[1])
    except ValueError:
        await call.answer("Некорректная заявка", show_alert=True)
        return
    request = get_dev_request(request_id)
    if not request or request["user_id"] != call.from_user.id:
        await call.answer("Заявка не найдена", show_alert=True)
        return
    if request["status"] == "closed":
        await call.answer("Заявка уже закрыта", show_alert=True)
        return

    await state.clear()
    await state.update_data(dev_request_id=request_id)
    await state.set_state(DevelopmentStates.followup)
    await call.answer()
    await edit(
        call,
        f"💬 <b>Сообщение по заявке DEV-{request_id:05d}</b>\n\n"
        "Напишите уточнение или ответ на сообщение администратора. "
        "Я передам его администратору.",
        back_kb()
    )


@dp.message(DevelopmentStates.followup)
async def send_development_followup(message: Message, state: FSMContext):
    text_value = (message.text or "").strip()
    if not text_value:
        await send(message.chat.id, "Отправьте сообщение текстом, пожалуйста.", back_kb())
        return
    if len(text_value) > 3000:
        await send(message.chat.id, "Сообщение слишком длинное. Ограничение — 3000 символов.", back_kb())
        return

    data = await state.get_data()
    request_id = data.get("dev_request_id")
    request = get_dev_request(request_id) if request_id else None
    if not request or request["user_id"] != message.from_user.id or request["status"] == "closed":
        await state.clear()
        await send(message.chat.id, "Эта заявка уже недоступна. Начните новое обращение через меню.", main_kb())
        return

    db.execute(
        "INSERT INTO development_messages(request_id, sender, message) VALUES (?, 'user', ?)",
        (request_id, text_value)
    )
    db.execute(
        "UPDATE development_requests SET status='new', updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (request_id,)
    )
    db.commit()
    await state.clear()

    request = get_dev_request(request_id)
    try:
        admin_message = await send(
            ADMIN_ID,
            "🔔 <b>Новое сообщение от клиента</b>\n\n" + dev_admin_text(request),
            dev_request_keyboard(request_id, "new")
        )
        db.execute(
            "UPDATE development_requests SET admin_message_id=? WHERE id=?",
            (admin_message.message_id, request_id)
        )
        db.commit()
        notice = "Сообщение передано администратору."
    except TelegramAPIError:
        logging.exception("Не удалось передать сообщение по DEV-%05d", request_id)
        notice = "Сообщение сохранено, но уведомление администратору не отправилось."

    await send(message.chat.id, f"✅ {notice}", dev_user_keyboard(request_id))


@dp.callback_query(F.data == "admin_dev_requests")
async def admin_development_requests(call: CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    await call.answer()
    rows = db.execute(
        "SELECT * FROM development_requests ORDER BY updated_at DESC, id DESC LIMIT 15"
    ).fetchall()
    text = "🧩 <b>Заявки на разработку</b>\n\n"
    if not rows:
        text += "Пока заявок нет."
    buttons = [
        [btn("Новые сообщения / заявки", "dev_filter:new", "🆕"), btn("В работе", "dev_filter:active", "🛠")],
        [btn("Закрытые", "dev_filter:closed", "✅"), btn("Все", "dev_filter:all", "📋")]
    ]
    for request in rows:
        kind = "Бот" if request["request_type"] == "bot" else "Сайт"
        text += f"• DEV-{request['id']:05d} — {kind} — {dev_status_label(request['status'])}\n"
        buttons.append([btn(f"Открыть DEV-{request['id']:05d}", f"dev_view:{request['id']}", "📄")])
    buttons.append([btn("Назад в админ-панель", "admin_menu", "⬅️")])
    await edit(call, text, kb(buttons))


@dp.callback_query(F.data.startswith("dev_filter:"))
async def filter_development_requests(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа", show_alert=True)
        return
    filter_name = call.data.split(":", 1)[1]
    if filter_name == "new":
        where, params, label = "status='new'", (), "Новые заявки и сообщения"
    elif filter_name == "active":
        where, params, label = "status IN ('in_progress', 'answered')", (), "Заявки в работе / с ответом"
    elif filter_name == "closed":
        where, params, label = "status='closed'", (), "Закрытые заявки"
    else:
        where, params, label = "1=1", (), "Все заявки"
    rows = db.execute(
        f"SELECT * FROM development_requests WHERE {where} ORDER BY updated_at DESC, id DESC LIMIT 20",
        params
    ).fetchall()
    text = f"🧩 <b>{label}</b>\n\n"
    if not rows:
        text += "Заявок в этой категории нет."
    buttons = []
    for request in rows:
        kind = "Бот" if request["request_type"] == "bot" else "Сайт"
        text += f"• DEV-{request['id']:05d} — {kind} — {dev_status_label(request['status'])}\n"
        buttons.append([btn(f"Открыть DEV-{request['id']:05d}", f"dev_view:{request['id']}", "📄")])
    buttons.extend([
        [btn("К списку заявок", "admin_dev_requests", "📋")],
        [btn("В админ-панель", "admin_menu", "⬅️")]
    ])
    await call.answer()
    await edit(call, text, kb(buttons))


@dp.callback_query(F.data.startswith("dev_view:"))
async def view_development_request(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа", show_alert=True)
        return
    try:
        request_id = int(call.data.split(":", 1)[1])
    except ValueError:
        await call.answer("Некорректная заявка", show_alert=True)
        return
    request = get_dev_request(request_id)
    if not request:
        await call.answer("Заявка не найдена", show_alert=True)
        return
    await call.answer()
    await edit(call, dev_admin_text(request), dev_request_keyboard(request_id, request["status"]))


@dp.callback_query(F.data.startswith("dev_work:"))
async def mark_development_in_progress(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа", show_alert=True)
        return
    try:
        request_id = int(call.data.split(":", 1)[1])
    except ValueError:
        await call.answer("Некорректная заявка", show_alert=True)
        return
    request = get_dev_request(request_id)
    if not request:
        await call.answer("Заявка не найдена", show_alert=True)
        return
    if request["status"] == "closed":
        await call.answer("Заявка уже закрыта", show_alert=True)
        return
    db.execute(
        "UPDATE development_requests SET status='in_progress', updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (request_id,)
    )
    db.commit()
    request = get_dev_request(request_id)
    await call.answer("Отмечено: в работе")
    await edit(call, dev_admin_text(request), dev_request_keyboard(request_id, "in_progress"))
    try:
        await send(request["user_id"], f"🛠 Ваша заявка DEV-{request_id:05d} взята в работу. Администратор скоро напишет вам.", dev_user_keyboard(request_id))
    except TelegramAPIError:
        logging.exception("Не удалось уведомить пользователя о статусе DEV-%05d", request_id)


@dp.callback_query(F.data.startswith("dev_close:"))
async def close_development_request(call: CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа", show_alert=True)
        return
    try:
        request_id = int(call.data.split(":", 1)[1])
    except ValueError:
        await call.answer("Некорректная заявка", show_alert=True)
        return
    request = get_dev_request(request_id)
    if not request:
        await call.answer("Заявка не найдена", show_alert=True)
        return
    db.execute(
        "UPDATE development_requests SET status='closed', updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (request_id,)
    )
    db.commit()
    await state.clear()
    request = get_dev_request(request_id)
    await call.answer("Заявка закрыта")
    await edit(call, dev_admin_text(request), dev_request_keyboard(request_id, "closed"))
    try:
        await send(request["user_id"], f"✅ Заявка DEV-{request_id:05d} закрыта администратором. Спасибо за обращение!", dev_user_keyboard(request_id, closed=True))
    except TelegramAPIError:
        logging.exception("Не удалось уведомить пользователя о закрытии DEV-%05d", request_id)


@dp.callback_query(F.data.startswith("dev_reply:"))
async def start_admin_development_reply(call: CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа", show_alert=True)
        return
    try:
        request_id = int(call.data.split(":", 1)[1])
    except ValueError:
        await call.answer("Некорректная заявка", show_alert=True)
        return
    request = get_dev_request(request_id)
    if not request or request["status"] == "closed":
        await call.answer("Заявка не найдена или уже закрыта", show_alert=True)
        return
    await state.clear()
    await state.update_data(dev_reply_request_id=request_id)
    await state.set_state(AdminStates.dev_reply)
    await call.answer()
    await send(
        ADMIN_ID,
        f"✍️ <b>Ответ по заявке DEV-{request_id:05d}</b>\n\n"
        "Отправьте текст ответа следующим сообщением. Он будет доставлен клиенту в личный чат.\n"
        "Для отмены нажмите кнопку ниже.",
        kb([[btn("Отменить ответ", "dev_reply_cancel", "❌")], [btn("Открыть заявку", f"dev_view:{request_id}", "📄")]])
    )


@dp.callback_query(F.data == "dev_reply_cancel")
async def cancel_admin_development_reply(call: CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    await call.answer("Ответ отменён")
    await send(ADMIN_ID, "Ответ отменён. Можно продолжить работу с заявками.", admin_menu())


@dp.message(AdminStates.dev_reply)
async def send_admin_development_reply(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        await state.clear()
        return
    answer_text = (message.text or "").strip()
    if not answer_text:
        await send(ADMIN_ID, "Отправьте ответ обычным текстовым сообщением.")
        return
    if len(answer_text) > 3500:
        await send(ADMIN_ID, "Ответ слишком длинный. Сократите его до 3500 символов.")
        return

    data = await state.get_data()
    request_id = data.get("dev_reply_request_id")
    request = get_dev_request(request_id) if request_id else None
    if not request or request["status"] == "closed":
        await state.clear()
        await send(ADMIN_ID, "Заявка не найдена или уже закрыта. Ответ не отправлен.", admin_menu())
        return

    try:
        await send(
            request["user_id"],
            f"💬 <b>Ответ администратора по заявке DEV-{request_id:05d}</b>\n\n{esc(answer_text)}\n\n"
            "Чтобы продолжить обсуждение, нажмите кнопку ниже.",
            dev_user_keyboard(request_id)
        )
    except TelegramAPIError:
        logging.exception("Не удалось отправить ответ клиенту по DEV-%05d", request_id)
        await send(ADMIN_ID, "❌ Не удалось доставить ответ пользователю. Возможно, он заблокировал бота. Ответ сохранён в истории заявки.")

    db.execute(
        "INSERT INTO development_messages(request_id, sender, message) VALUES (?, 'admin', ?)",
        (request_id, answer_text)
    )
    db.execute(
        "UPDATE development_requests SET status='answered', updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (request_id,)
    )
    db.commit()
    await state.clear()
    request = get_dev_request(request_id)
    await send(
        ADMIN_ID,
        f"✅ Ответ по заявке DEV-{request_id:05d} обработан.\n\n" + dev_admin_text(request),
        dev_request_keyboard(request_id, "answered")
    )


# ============================================
# ПРОФИЛЬ
# ============================================

@dp.callback_query(F.data == "profile")
async def profile(call: CallbackQuery, state: FSMContext):

    await state.clear()
    await call.answer()

    uid = call.from_user.id

    stats = db.execute(
        """
        SELECT
            COUNT(*) AS total,
            COUNT(CASE WHEN status='done'
                THEN 1 END) AS done,
            COUNT(CASE WHEN status='processing'
                THEN 1 END) AS processing
        FROM orders WHERE user_id=?
        """,
        (uid,)
    ).fetchone()

    await edit(
        call,

        "👤 <b>Личный кабинет</b>\n\n"

        f"<b>{esc(call.from_user.full_name)}</b>\n"
        f"🆔 <code>{uid}</code>\n\n"

        "📊 <b>Ваша статистика</b>\n\n"

        "<blockquote>"
        f"📦 Всего заявок: {stats['total']}\n"
        f"✅ Завершено: {stats['done']}\n"
        f"⏳ В обработке: {stats['processing']}"
        "</blockquote>\n\n"

        "💙 Спасибо, что выбираете нас!",

        kb([
            [btn("История заказов", "orders", "📦")],
            [btn("Поддержка", "support", "💬")],
            [btn("Главное меню", "home", "🏠")]
        ])
    )


# ============================================
# ИСТОРИЯ ЗАКАЗОВ
# ============================================

@dp.callback_query(F.data == "orders")
async def orders(call: CallbackQuery, state: FSMContext):

    await state.clear()
    await call.answer()

    rows = db.execute(
        """
        SELECT * FROM orders
        WHERE user_id=?
        ORDER BY id DESC LIMIT 10
        """,
        (call.from_user.id,)
    ).fetchall()

    statuses = {
        "waiting": "💳 Ожидает оплаты",
        "processing": "⏳ На проверке у админа",
        "done": "✅ Выполнен",
        "rejected": "❌ Отклонён"
    }

    text = "📦 <b>История заказов</b>\n\n"

    buttons = []

    if not rows:

        text += (
            "<blockquote>"
            "У вас пока нет заказов."
            "</blockquote>"
        )

    for order in rows:

        text += (
            f"<b>Заказ #{order['code']}</b>\n"

            "<blockquote>"
            f"{esc(order['product'])}\n"
            f"👤 {esc(order['recipient'])}\n"
            f"💰 Цена: {money(order['amount'])} ₽\n"
            f"💳 К переводу: {money(order['payment_amount'] or order['amount'])} ₽\n"
            f"{statuses.get(order['status'], 'Неизвестно')}"
            "</blockquote>\n\n"
        )

        if order["status"] == "waiting":

            buttons.append([
                btn(
                    f"Оплатить #{order['code']}",
                    f"invoice:{order['code']}",
                    "💳"
                )
            ])

    buttons.append([
        btn("Главное меню", "home", "🏠")
    ])

    await edit(
        call,
        text,
        kb(buttons)
    )


@dp.callback_query(F.data.startswith("invoice:"))
async def open_invoice(call: CallbackQuery):

    code = call.data.split(":")[1]

    order = db.execute(
        """
        SELECT * FROM orders
        WHERE code=? AND user_id=?
        AND status='waiting'
        """,
        (code, call.from_user.id)
    ).fetchone()

    if not order:

        await call.answer(
            "Заказ уже недоступен.",
            show_alert=True
        )
        return

    await call.answer()

    await edit(
        call,
        payment_text(order),
        payment_kb()
    )


# ============================================
# ПОДДЕРЖКА И ИНФОРМАЦИЯ
# ============================================

@dp.callback_query(F.data == "support")
async def support(call: CallbackQuery, state: FSMContext):

    await state.clear()
    await call.answer()

    rows = []

    if re.fullmatch(r"[A-Za-z0-9_]{4,32}", SUPPORT):

        rows.append([
            InlineKeyboardButton(
                text="💬 Написать администратору",
                url=f"https://t.me/{SUPPORT}"
            )
        ])

    rows.append([
        btn("Главное меню", "home", "🏠")
    ])

    await edit(
        call,

        "💬 <b>Служба поддержки</b>\n\n"

        "Возникли вопросы по заказу?\n\n"

        "<blockquote>"
        "При обращении укажите номер заказа."
        "</blockquote>\n\n"

        "🔐 Никому не сообщайте пароли "
        "и коды входа в Telegram.",

        kb(rows)
    )


@dp.callback_query(F.data == "info")
async def info(call: CallbackQuery, state: FSMContext):

    await state.clear()
    await call.answer()

    await edit(
        call,

        "💫 <b>Миллер Stars</b>\n\n"

        "<blockquote>"
        "⭐ Звёзды от 50 шт.\n"
        "💎 Premium от 3 месяцев\n"
        "🎁 Покупки для друзей\n"
        "💬 Поддержка пользователей"
        "</blockquote>\n\n"

        "💳 Оплата переводом на Сбер.\n\n"

        "После перевода отправьте скриншот "
        "с комментарием — администратор "
        "проверит и выдаст заказ.",

        back_kb()
    )


# ============================================
# АДМИН-ПАНЕЛЬ (РАСШИРЕННАЯ)
# ============================================

def admin_menu():
    return kb([
        [
            btn("Оборот", "admin_turnover", "📊"),
            btn("Выручка", "admin_profit", "💰")
        ],
        [
            btn("Активные заказы", "admin_orders", "📦"),
            btn("Ожидающие", "admin_pending", "⏳")
        ],
        [
            btn("Пользователи", "admin_users", "👥"),
            btn("Найти заказ", "admin_find", "🔎")
        ],
        [
            btn("Заявки на ботов и сайты", "admin_dev_requests", "🧩")
        ],
        [
            btn("Экспорт CSV", "admin_export", "📋"),
            btn("Рассылка", "admin_broadcast", "📢")
        ],
        [
            btn("Пост конкурса", "contest_setup", "🎁"),
            btn("Разослать конкурс", "contest_send", "📢")
        ],
        [
            btn("Очистить отклонённые", "admin_cleanup", "🗑")
        ],
        [
            btn("Premium-эмодзи", "admin_emoji", "🎨"),
            btn("Предпросмотр", "emoji_preview", "💫")
        ],
        [
            btn("Главное меню", "home", "🏠")
        ]
    ])


def period_filter_sql(period):
    """Возвращает SQL-условие по created_at для периода."""
    now = datetime.utcnow()

    if period == "day":
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    elif period == "month":
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    elif period == "year":
        start = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    else:  # all
        return "", ()

    return "AND created_at >= ?", (start.strftime("%Y-%m-%d %H:%M:%S"),)


def period_label(period):
    return {
        "day": "за день",
        "month": "за месяц",
        "year": "за год",
        "all": "за всё время"
    }.get(period, "")


def calc_turnover(period):
    """Оборот = фактическая сумма перевода по завершённым заказам."""
    cond, params = period_filter_sql(period)

    row = db.execute(
        f"""
        SELECT
            COUNT(*) AS cnt,
            COALESCE(SUM(CASE WHEN payment_amount > 0 THEN payment_amount ELSE amount END), 0) AS total
        FROM orders
        WHERE status='done' {cond}
        """,
        params
    ).fetchone()

    return row["cnt"], row["total"]


def calc_profit(period):
    """
    Выручка = (сумма продаж) - (себестоимость).
    Для Stars: выручка учитывает фактический перевод, себестоимость — STAR_COST за звезду.
    Для Premium: маржа = PREMIUM[m] - PREMIUM_COST[m].
    """
    cond, params = period_filter_sql(period)

    rows = db.execute(
        f"""
        SELECT product, amount, payment_amount
        FROM orders
        WHERE status='done' {cond}
        """,
        params
    ).fetchall()

    revenue = 0
    cost = 0
    stars_count = 0
    premium_count = 0

    for row in rows:
        product = row["product"] or ""
        amount = row["amount"] or 0
        collected = row["payment_amount"] or amount

        if "Telegram Stars" in product:
            m = re.search(r"(\d+)\s*Telegram Stars", product)
            if m:
                stars = int(m.group(1))
                stars_count += stars
                revenue += collected
                cost += stars * STAR_COST
        elif "Telegram Premium" in product:
            m = re.search(r"(\d+)\s*мес", product)
            if m:
                months = int(m.group(1))
                premium_count += 1
                revenue += collected
                cost += PREMIUM_COST.get(months, 0)

    return {
        "revenue": revenue,
        "cost": cost,
        "profit": revenue - cost,
        "stars": stars_count,
        "premium": premium_count,
        "orders": len(rows)
    }


def admin_turnover_kb():
    return kb([
        [
            btn("День", "turnover:day", "📅"),
            btn("Месяц", "turnover:month", "📅")
        ],
        [
            btn("Год", "turnover:year", "📅"),
            btn("Всё время", "turnover:all", "📅")
        ],
        [
            btn("Назад", "admin_menu", "⬅️")
        ]
    ])


def admin_profit_kb():
    return kb([
        [
            btn("День", "profit:day", "📅"),
            btn("Месяц", "profit:month", "📅")
        ],
        [
            btn("Год", "profit:year", "📅"),
            btn("Всё время", "profit:all", "📅")
        ],
        [
            btn("Назад", "admin_menu", "⬅️")
        ]
    ])


def turnover_text(period):
    cnt, total = calc_turnover(period)

    return (
        f"📊 <b>Оборот {period_label(period)}</b>\n\n"

        "<blockquote>"
        f"🧾 Завершённых заказов: {cnt}\n"
        f"💰 Сумма: {money(total)} ₽"
        "</blockquote>\n\n"

        "<i>Учитываются только заказы со статусом «Выполнен».</i>"
    )


def profit_text(period):
    p = calc_profit(period)

    return (
        f"💰 <b>Выручка {period_label(period)}</b>\n\n"

        "<blockquote>"
        f"🧾 Заказов: {p['orders']}\n"
        f"⭐ Звёзд продано: {p['stars']}\n"
        f"💎 Premium продано: {p['premium']}\n\n"

        f"💵 Продажи: {money(p['revenue'])} ₽\n"
        f"📉 Себестоимость: {money(p['cost'])} ₽\n"
        f"✅ <b>Чистая прибыль: {money(p['profit'])} ₽</b>"
        "</blockquote>\n\n"

        "<i>Звёзды: себестоимость считается по 1,40 ₽/шт.; в выручку и оборот включается сумма перевода.<br/>"
        "Premium: себестоимость 1 000 / 1 300 / 2 200 ₽.</i>"
    )


@dp.message(Command("admin"))
async def admin_panel(message: Message, state: FSMContext):

    if message.from_user.id != ADMIN_ID:
        return

    await state.clear()

    users = db.execute(
        "SELECT COUNT(*) FROM users"
    ).fetchone()[0]

    stats = db.execute(
        """
        SELECT
            COUNT(*) AS total,
            COUNT(CASE WHEN status='waiting'
                THEN 1 END) AS waiting,
            COUNT(CASE WHEN status='processing'
                THEN 1 END) AS processing,
            COUNT(CASE WHEN status='done'
                THEN 1 END) AS done,
            COUNT(CASE WHEN status='rejected'
                THEN 1 END) AS rejected
        FROM orders
        """
    ).fetchone()

    _, turn_total = calc_turnover("all")
    p_all = calc_profit("all")

    await send(
        ADMIN_ID,

        "👑 <b>Миллер Stars | Админ-панель</b>\n\n"

        "<blockquote>"
        f"👤 Пользователей: {users}\n"
        f"📦 Всего заявок: {stats['total']}\n"
        f"💳 Ожидают оплаты: {stats['waiting']}\n"
        f"⏳ На проверке: {stats['processing']}\n"
        f"✅ Завершено: {stats['done']}\n"
        f"❌ Отклонено: {stats['rejected']}"
        "</blockquote>\n\n"

        "<blockquote>"
        f"📊 Оборот (всё время): {money(turn_total)} ₽\n"
        f"💰 Прибыль (всё время): {money(p_all['profit'])} ₽"
        "</blockquote>\n\n"

        f"🎨 Эмодзи: {len(EMOJIS)}/{len(EMOJI_NAMES)}\n"
        f"💳 Оплата: Сбер {SBER_PHONE}",

        admin_menu()
    )


@dp.callback_query(F.data == "admin_menu")
async def admin_menu_cb(call: CallbackQuery, state: FSMContext):

    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа")
        return

    await state.clear()
    await call.answer()

    users = db.execute(
        "SELECT COUNT(*) FROM users"
    ).fetchone()[0]

    stats = db.execute(
        """
        SELECT
            COUNT(*) AS total,
            COUNT(CASE WHEN status='waiting'
                THEN 1 END) AS waiting,
            COUNT(CASE WHEN status='processing'
                THEN 1 END) AS processing,
            COUNT(CASE WHEN status='done'
                THEN 1 END) AS done,
            COUNT(CASE WHEN status='rejected'
                THEN 1 END) AS rejected
        FROM orders
        """
    ).fetchone()

    _, turn_total = calc_turnover("all")
    p_all = calc_profit("all")

    await edit(
        call,

        "👑 <b>Миллер Stars | Админ-панель</b>\n\n"

        "<blockquote>"
        f"👤 Пользователей: {users}\n"
        f"📦 Всего заявок: {stats['total']}\n"
        f"💳 Ожидают оплаты: {stats['waiting']}\n"
        f"⏳ На проверке: {stats['processing']}\n"
        f"✅ Завершено: {stats['done']}\n"
        f"❌ Отклонено: {stats['rejected']}"
        "</blockquote>\n\n"

        "<blockquote>"
        f"📊 Оборот (всё время): {money(turn_total)} ₽\n"
        f"💰 Прибыль (всё время): {money(p_all['profit'])} ₽"
        "</blockquote>\n\n"

        f"🎨 Эмодзи: {len(EMOJIS)}/{len(EMOJI_NAMES)}\n"
        f"💳 Оплата: Сбер {SBER_PHONE}",

        admin_menu()
    )


@dp.callback_query(F.data == "admin_turnover")
async def admin_turnover(call: CallbackQuery, state: FSMContext):

    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа")
        return

    await state.clear()
    await call.answer()

    await edit(
        call,

        "📊 <b>Оборот</b>\n\n"

        "Выберите период:",

        admin_turnover_kb()
    )


@dp.callback_query(F.data.startswith("turnover:"))
async def turnover_period(call: CallbackQuery, state: FSMContext):

    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа")
        return

    period = call.data.split(":")[1]

    if period not in {"day", "month", "year", "all"}:
        await call.answer("Ошибка")
        return

    await call.answer()

    await edit(
        call,
        turnover_text(period),
        admin_turnover_kb()
    )


@dp.callback_query(F.data == "admin_profit")
async def admin_profit(call: CallbackQuery, state: FSMContext):

    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа")
        return

    await state.clear()
    await call.answer()

    await edit(
        call,

        "💰 <b>Выручка</b>\n\n"

        "Выберите период:",

        admin_profit_kb()
    )


@dp.callback_query(F.data.startswith("profit:"))
async def profit_period(call: CallbackQuery, state: FSMContext):

    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа")
        return

    period = call.data.split(":")[1]

    if period not in {"day", "month", "year", "all"}:
        await call.answer("Ошибка")
        return

    await call.answer()

    await edit(
        call,
        profit_text(period),
        admin_profit_kb()
    )


@dp.callback_query(F.data == "admin_orders")
async def admin_orders(call: CallbackQuery):

    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа")
        return

    await call.answer()
    await show_pending()


@dp.callback_query(F.data == "admin_pending")
async def admin_pending(call: CallbackQuery):

    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа")
        return

    await call.answer()
    await show_pending()


async def show_pending():

    rows = db.execute(
        """
        SELECT * FROM orders
        WHERE status='processing'
        ORDER BY id ASC LIMIT 20
        """
    ).fetchall()

    if not rows:

        await send(
            ADMIN_ID,
            "✅ Все заказы обработаны!"
        )
        return

    for order in rows:

        await send(
            ADMIN_ID,
            admin_order_text(order),
            admin_order_kb(order["code"])
        )

        await asyncio.sleep(0.2)


@dp.message(Command("pending"))
async def pending(message: Message):

    if message.from_user.id == ADMIN_ID:
        await show_pending()


@dp.callback_query(F.data == "admin_users")
async def admin_users(call: CallbackQuery, state: FSMContext):

    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа")
        return

    await state.clear()
    await call.answer()

    rows = db.execute(
        """
        SELECT
            u.user_id,
            u.username,
            u.created_at,
            COUNT(o.id) AS orders_count,
            COALESCE(SUM(CASE WHEN o.status='done'
                THEN CASE WHEN o.payment_amount > 0 THEN o.payment_amount ELSE o.amount END END), 0) AS total_sum
        FROM users u
        LEFT JOIN orders o ON o.user_id = u.user_id
        GROUP BY u.user_id
        ORDER BY total_sum DESC
        LIMIT 20
        """
    ).fetchall()

    text = "👥 <b>Пользователи</b>\n\n"

    if not rows:
        text += "<blockquote>Пользователей пока нет.</blockquote>"
    else:
        for row in rows:
            username = (
                f"@{row['username']}"
                if row["username"]
                else "без username"
            )

            text += (
                f"<b>{esc(username)}</b>\n"
                "<blockquote>"
                f"🆔 <code>{row['user_id']}</code>\n"
                f"📦 Заказов: {row['orders_count']}\n"
                f"💰 Сумма: {money(row['total_sum'])} ₽\n"
                f"📅 Регистрация: {esc(row['created_at'][:10])}"
                "</blockquote>\n\n"
            )

    await edit(
        call,
        text,
        kb([
            [btn("Назад", "admin_menu", "⬅️")]
        ])
    )


@dp.callback_query(F.data == "admin_find")
async def admin_find(call: CallbackQuery, state: FSMContext):

    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа")
        return

    await call.answer()
    await state.set_state(AdminStates.find_order)

    await edit(
        call,

        "🔎 <b>Поиск заказа</b>\n\n"

        "Введите номер заказа (например, <code>123456</code>)\n"
        "или комментарий (4 цифры).",

        kb([
            [btn("Назад", "admin_menu", "⬅️")]
        ])
    )


@dp.message(AdminStates.find_order)
async def admin_find_input(
    message: Message,
    state: FSMContext
):

    if message.from_user.id != ADMIN_ID:
        return

    raw = (message.text or "").strip().lstrip("#")

    order = db.execute(
        """
        SELECT * FROM orders
        WHERE code=? OR comment=?
        ORDER BY id DESC LIMIT 1
        """,
        (raw, raw)
    ).fetchone()

    await state.clear()

    if not order:
        await send(
            ADMIN_ID,
            f"❌ Заказ <code>{esc(raw)}</code> не найден.",
            kb([[btn("Назад", "admin_menu", "⬅️")]])
        )
        return

    await send(
        ADMIN_ID,

        f"🔎 <b>Заказ #{order['code']}</b>\n\n"

        "<blockquote>"
        f"👤 {esc(order['username'])}\n"
        f"🆔 <code>{order['user_id']}</code>\n\n"
        f"📦 {esc(order['product'])}\n"
        f"🎁 {esc(order['recipient'])}\n"
        f"💰 Цена: {money(order['amount'])} ₽\n"
        f"💳 К переводу: {money(order['payment_amount'] or order['amount'])} ₽\n"
        f"💬 Комментарий: <code>{order['comment']}</code>\n"
        f"📅 {esc(order['created_at'])}\n"
        f"📌 Статус: {esc(order['status'])}"
        "</blockquote>",

        kb([[btn("Назад", "admin_menu", "⬅️")]])
    )


@dp.callback_query(F.data == "admin_export")
async def admin_export(call: CallbackQuery, state: FSMContext):

    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа")
        return

    await state.clear()
    await call.answer("Готовим CSV...")

    rows = db.execute(
        """
        SELECT code, user_id, username, product, recipient,
               amount, payment_amount, comment, status, created_at
        FROM orders
        ORDER BY id DESC
        """
    ).fetchall()

    output = io.StringIO()
    writer = csv.writer(output)

    writer.writerow([
        "code", "user_id", "username", "product", "recipient",
        "price_rub", "payment_amount_rub", "comment", "status", "created_at"
    ])

    for row in rows:
        writer.writerow([
            row["code"],
            row["user_id"],
            row["username"],
            row["product"],
            row["recipient"],
            f"{row['amount'] / 100:.2f}",
            f"{(row['payment_amount'] or row['amount']) / 100:.2f}",
            row["comment"],
            row["status"],
            row["created_at"]
        ])

    data = output.getvalue().encode("utf-8-sig")

    await bot.send_document(
        ADMIN_ID,
        BufferedInputFile(data, filename="orders.csv"),
        caption=f"📋 Экспорт заказов ({len(rows)} шт.)"
    )


async def send_contest_post(chat_id, photo_id, caption):
    """Отправляет сохранённый конкурсный пост с кнопкой просмотра билетов."""
    markup = kb([[btn("Мои билеты", "my_tickets", "🎟")]])
    try:
        return await bot.send_photo(
            chat_id,
            photo_id,
            caption=design(caption),
            reply_markup=markup
        )
    except TelegramBadRequest:
        # Повтор без форматирования и кастомных атрибутов, если HTML не прошёл.
        return await bot.send_photo(
            chat_id,
            photo_id,
            caption=caption,
            parse_mode=None,
            reply_markup=plain_keyboard(markup)
        )


async def broadcast_contest_post():
    if not contest_is_active():
        await send(ADMIN_ID, "⏰ Конкурс уже завершён. Рассылка отключена.")
        return

    post = get_contest_post()
    if not post:
        await send(
            ADMIN_ID,
            "❌ Пост конкурса ещё не сохранён. Используйте /contest_setup и отправьте фото с подписью."
        )
        return

    photo_id, caption = post
    users = db.execute("SELECT user_id FROM users ORDER BY user_id").fetchall()
    sent = 0
    failed = 0

    status_msg = await send(
        ADMIN_ID,
        f"📢 Начинаю рассылку конкурсного поста: 0/{len(users)}"
    )

    for i, row in enumerate(users, 1):
        try:
            await send_contest_post(row["user_id"], photo_id, caption)
            sent += 1
        except TelegramAPIError:
            failed += 1
            logging.exception("Не удалось отправить конкурсный пост user_id=%s", row["user_id"])

        if i % 20 == 0:
            try:
                await status_msg.edit_text(
                    f"📢 Рассылка конкурсного поста: {i}/{len(users)}"
                )
            except TelegramBadRequest:
                pass

        await asyncio.sleep(0.05)

    await send(
        ADMIN_ID,
        "📢 <b>Рассылка конкурса завершена</b>\n\n"
        "<blockquote>"
        f"✅ Доставлено: {sent}\n"
        f"❌ Ошибок: {failed}\n"
        f"👥 Всего получателей: {len(users)}"
        "</blockquote>"
    )


@dp.message(Command("contest_setup"))
async def contest_setup_command(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return

    await state.clear()
    await state.set_state(AdminStates.contest_post)
    await send(
        ADMIN_ID,
        "🎁 <b>Настройка поста конкурса</b>\n\n"
        "Отправьте одним сообщением <b>фото с текстом в подписи</b>.\n"
        "Сохранённый пост можно будет повторно отправлять командой /contest_send.\n\n"
        "Для отмены отправьте /cancel."
    )


@dp.message(AdminStates.contest_post, F.photo)
async def save_contest_post_message(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return

    caption = (message.caption or "").strip()
    if not caption:
        await send(ADMIN_ID, "❌ Добавьте текст в подпись к фотографии и отправьте её ещё раз.")
        return

    photo_id = message.photo[-1].file_id
    save_contest_post(photo_id, caption)
    await state.clear()

    await send(
        ADMIN_ID,
        "✅ <b>Пост конкурса сохранён!</b>\n\n"
        "Теперь отправляйте его всем пользователям командой /contest_send.\n"
        "Повторная рассылка использует этот же текст и фотографию."
    )


@dp.message(AdminStates.contest_post)
async def contest_post_invalid(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return

    if (message.text or "").strip().lower() in {"/cancel", "отмена"}:
        await state.clear()
        await send(ADMIN_ID, "Настройка поста конкурса отменена.")
        return

    await send(
        ADMIN_ID,
        "❌ Нужно отправить именно фотографию и добавить текст в её подпись.\n"
        "Для отмены отправьте /cancel."
    )


@dp.message(Command("contest_send"))
async def contest_send_command(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    await broadcast_contest_post()


@dp.callback_query(F.data == "contest_setup")
async def contest_setup_button(call: CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа", show_alert=True)
        return

    await call.answer()
    await state.clear()
    await state.set_state(AdminStates.contest_post)
    await edit(
        call,
        "🎁 <b>Настройка поста конкурса</b>\n\n"
        "Отправьте одним сообщением <b>фото с текстом в подписи</b>.\n"
        "После сохранения используйте /contest_send для рассылки.\n\n"
        "Для отмены отправьте /cancel."
    )


@dp.callback_query(F.data == "contest_send")
async def contest_send_button(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа", show_alert=True)
        return
    await call.answer("Запускаю рассылку")
    await broadcast_contest_post()


@dp.callback_query(F.data == "admin_broadcast")
async def admin_broadcast(call: CallbackQuery, state: FSMContext):

    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа")
        return

    await call.answer()
    await state.set_state(AdminStates.broadcast)

    await edit(
        call,

        "📢 <b>Рассылка</b>\n\n"

        "Отправьте текст сообщения, которое получат все пользователи.\n\n"

        "⚠️ Поддерживается HTML-разметка.",

        kb([
            [btn("Отменить", "admin_menu", "❌")]
        ])
    )


@dp.message(AdminStates.broadcast)
async def admin_broadcast_send(
    message: Message,
    state: FSMContext
):

    if message.from_user.id != ADMIN_ID:
        return

    text = message.text or message.caption

    if not text:
        await send(
            ADMIN_ID,
            "❌ Отправьте текст.",
            kb([[btn("Отменить", "admin_menu", "❌")]])
        )
        return

    await state.clear()

    users = db.execute(
        "SELECT user_id FROM users"
    ).fetchall()

    sent = 0
    failed = 0

    status_msg = await send(
        ADMIN_ID,
        f"📢 Отправляем... 0/{len(users)}"
    )

    for i, row in enumerate(users, 1):
        try:
            await send(row["user_id"], text)
            sent += 1
        except TelegramAPIError:
            failed += 1

        if i % 20 == 0:
            try:
                await status_msg.edit_text(
                    f"📢 Отправляем... {i}/{len(users)}"
                )
            except TelegramBadRequest:
                pass

        await asyncio.sleep(0.05)

    await send(
        ADMIN_ID,

        "📢 <b>Рассылка завершена</b>\n\n"

        "<blockquote>"
        f"✅ Отправлено: {sent}\n"
        f"❌ Ошибок: {failed}"
        "</blockquote>",

        kb([[btn("Назад", "admin_menu", "⬅️")]])
    )


@dp.callback_query(F.data == "admin_cleanup")
async def admin_cleanup(call: CallbackQuery, state: FSMContext):

    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа")
        return

    await state.clear()
    await call.answer()

    count = db.execute(
        "SELECT COUNT(*) FROM orders WHERE status='rejected'"
    ).fetchone()[0]

    if count == 0:
        await edit(
            call,
            "🗑 <b>Очистка</b>\n\nОтклонённых заказов нет.",
            kb([[btn("Назад", "admin_menu", "⬅️")]])
        )
        return

    await edit(
        call,

        f"🗑 <b>Очистка</b>\n\n"

        f"Найдено отклонённых заказов: <b>{count}</b>.\n\n"

        "Удалить их из базы?",

        kb([
            [
                btn("Да, удалить", "cleanup_yes", "✅"),
                btn("Отмена", "admin_menu", "❌")
            ]
        ])
    )


@dp.callback_query(F.data == "cleanup_yes")
async def cleanup_yes(call: CallbackQuery):

    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа")
        return

    await call.answer()

    result = db.execute(
        "DELETE FROM orders WHERE status='rejected'"
    )

    db.commit()

    await edit(
        call,

        f"🗑 <b>Очистка завершена</b>\n\n"

        f"Удалено заказов: <b>{result.rowcount}</b>.",

        kb([[btn("Назад", "admin_menu", "⬅️")]])
    )


# ============================================
# НАСТРОЙКА PREMIUM ЭМОДЗИ
# ============================================

def emoji_keyboard():

    rows = []

    items = list(EMOJI_NAMES.items())

    for i in range(0, len(items), 2):

        row = []

        for index in range(
            i,
            min(i + 2, len(items))
        ):

            emoji, name = items[index]

            mark = " ✓" if emoji in EMOJIS else ""

            row.append(
                btn(
                    name + mark,
                    f"setemoji:{index}",
                    emoji
                )
            )

        rows.append(row)

    rows.append([
        btn(
            "Предпросмотр",
            "emoji_preview",
            "💫"
        )
    ])

    rows.append([
        btn(
            "Главное меню",
            "home",
            "🏠"
        )
    ])

    return kb(rows)


def emoji_panel_text():

    return (
        "🎨 <b>Premium-эмодзи</b>\n\n"

        f"Установлено: "
        f"<b>{len(EMOJIS)}/{len(EMOJI_NAMES)}</b>\n\n"

        "<blockquote>"
        "1. Выберите иконку.\n"
        "2. Отправьте Premium-эмодзи.\n"
        "3. Бот сохранит анимацию."
        "</blockquote>\n\n"

        "✓ — уже установлен."
    )


@dp.message(Command("emoji"))
async def emoji_command(
    message: Message,
    state: FSMContext
):

    if message.from_user.id != ADMIN_ID:
        return

    await state.clear()

    await send(
        ADMIN_ID,
        emoji_panel_text(),
        emoji_keyboard()
    )


@dp.callback_query(F.data == "admin_emoji")
async def emoji_panel(
    call: CallbackQuery,
    state: FSMContext
):

    if call.from_user.id != ADMIN_ID:

        await call.answer("Нет доступа")
        return

    await state.clear()
    await call.answer()

    await edit(
        call,
        emoji_panel_text(),
        emoji_keyboard()
    )


@dp.callback_query(F.data.startswith("setemoji:"))
async def choose_emoji(
    call: CallbackQuery,
    state: FSMContext
):

    if call.from_user.id != ADMIN_ID:

        await call.answer("Нет доступа")
        return

    raw = call.data.split(":")[1]

    if not raw.isdigit():

        await call.answer("Ошибка")
        return

    index = int(raw)

    items = list(EMOJI_NAMES.items())

    if index >= len(items):

        await call.answer("Ошибка")
        return

    emoji, name = items[index]

    await state.clear()
    await call.answer()

    await state.set_state(EmojiSetup.waiting)

    await state.update_data(
        target=emoji
    )

    await edit(
        call,

        "🎨 <b>Установка Premium-эмодзи</b>\n\n"

        f"Раздел: <b>{name}</b>\n"
        f"Стандартная иконка: {emoji}\n\n"

        "Отправьте понравившийся "
        "анимированный Premium-эмодзи "
        "одним сообщением.",

        kb([
            [
                btn(
                    "Отменить",
                    "admin_emoji",
                    "❌"
                )
            ]
        ])
    )


@dp.message(Command("bulkemoji"))
async def bulk_emoji_help(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await state.clear()
    await state.set_state(EmojiSetup.bulk)
    await message.answer("Отправьте одним сообщением строки вида: ⭐ [премиум-эмодзи]. "
                         "Сначала обычный эмодзи из списка /emoji, затем кастомный из панели Telegram. "
                         "Можно отправить несколько строк.")


@dp.message(EmojiSetup.bulk)
async def bulk_emoji_receive(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    text = message.text or ""
    entities = message.entities or []
    raw = text.encode("utf-16-le")
    updated = 0
    for entity in entities:
        if entity.type != "custom_emoji" or not entity.custom_emoji_id:
            continue
        prefix = raw[:entity.offset * 2].decode("utf-16-le", errors="ignore")
        line = prefix.rsplit("\n", 1)[-1].strip()
        if line in EMOJI_NAMES:
            EMOJIS[line] = str(entity.custom_emoji_id)
            updated += 1
    if updated:
        save_emojis()
        await state.clear()
        await send(message.chat.id, f"✅ Сохранено: {updated}", emoji_keyboard())
    else:
        await message.answer("Не найдено пар. Пример: обычная ⭐, пробел и премиум-эмодзи.")


@dp.message(Command("resetemoji"))
async def reset_emoji(
    message: Message,
    state: FSMContext
):

    if message.from_user.id != ADMIN_ID:
        return

    await state.clear()

    EMOJIS.clear()
    save_emojis()

    await message.answer(
        "Настройки Premium-эмодзи сброшены."
    )


def preview_text():

    return (
        "💫 <b>Миллер Stars</b>\n\n"

        "👋 Добро пожаловать!\n\n"

        "<blockquote>"
        "⭐ Telegram Stars\n"
        "💎 Telegram Premium\n"
        "🔥 Выгодные предложения\n"
        "💰 Стоимость заказа\n"
        "🎁 Подарки друзьям"
        "</blockquote>\n\n"

        "👤 Личный кабинет\n"
        "📦 Мои заказы\n"
        "💬 Поддержка\n"
        "👑 Админ-панель\n\n"

        "💳 Оплата заказа\n"
        "⏳ Обрабатывается\n"
        "✅ Выполнен\n"
        "❌ Отклонён\n\n"

        "💙 Спасибо, что выбираете нас!"
    )


@dp.message(Command("testemoji"))
async def test_emoji(message: Message):

    if message.from_user.id != ADMIN_ID:
        return

    await send(
        ADMIN_ID,
        preview_text(),
        main_kb()
    )


@dp.callback_query(F.data == "emoji_preview")
async def emoji_preview(call: CallbackQuery):

    if call.from_user.id != ADMIN_ID:

        await call.answer("Нет доступа")
        return

    await call.answer()

    await edit(
        call,

        preview_text(),

        kb([
            [
                btn(
                    "Настроить эмодзи",
                    "admin_emoji",
                    "🎨"
                )
            ],
            [
                btn(
                    "Главное меню",
                    "home",
                    "🏠"
                )
            ]
        ])
    )


@dp.message(EmojiSetup.waiting)
async def receive_emoji(
    message: Message,
    state: FSMContext
):

    if message.from_user.id != ADMIN_ID:
        return

    data = await state.get_data()

    target = data.get("target")

    if target not in EMOJI_NAMES:

        await state.clear()
        return

    entities = (
        message.entities
        or message.caption_entities
        or []
    )

    emoji_id = next(
        (
            entity.custom_emoji_id
            for entity in entities
            if entity.type == "custom_emoji"
        ),
        None
    )

    if (
        not emoji_id
        and message.sticker
        and message.sticker.custom_emoji_id
    ):
        emoji_id = message.sticker.custom_emoji_id

    if not emoji_id:

        await message.answer(
            "❌ Premium-эмодзи не обнаружен.\n\n"
            "Отправьте кастомный эмодзи "
            "из панели Telegram.",

            reply_markup=kb([
                [
                    btn(
                        "Отменить",
                        "admin_emoji"
                    )
                ]
            ])
        )
        return

    EMOJIS[target] = str(emoji_id)

    save_emojis()

    await state.clear()

    await send(
        ADMIN_ID,

        "✅ <b>Premium-эмодзи сохранён!</b>\n\n"

        f"Название: {EMOJI_NAMES[target]}\n"
        f"Предпросмотр: {target}\n\n"

        f"ID: <code>{emoji_id}</code>\n\n"

        "Настройки сохранены.",

        kb([
            [
                btn(
                    "Установить следующий",
                    "admin_emoji",
                    "🎨"
                )
            ],
            [
                btn(
                    "Предпросмотр",
                    "emoji_preview",
                    "💫"
                )
            ],
            [
                btn(
                    "Главное меню",
                    "home",
                    "🏠"
                )
            ]
        ])
    )


# ============================================
# ОБРАБОТКА КОЛИЧЕСТВА
# ============================================

@dp.message(Order.amount)
async def input_amount(
    message: Message,
    state: FSMContext
):

    raw = (message.text or "").strip()

    if not re.fullmatch(r"[0-9]{1,6}", raw):

        await send(
            message.chat.id,
            "❌ Введите целое число.",
            back_kb()
        )
        return

    count = int(raw)

    if not MIN_STARS <= count <= MAX_STARS:

        await send(
            message.chat.id,
            "❌ Введите от 50 до 100 000 звёзд.",
            back_kb()
        )
        return

    await state.update_data(
        product=f"{count} Telegram Stars ⭐",
        amount=star_price(count),
        payment_amount=star_payment_amount(count)
    )

    await ask_recipient(
        message.chat.id,
        state
    )


# ============================================
# ОБРАБОТКА ПОЛУЧАТЕЛЯ
# ============================================

@dp.message(Order.recipient)
async def input_recipient(
    message: Message,
    state: FSMContext
):

    username = (message.text or "").strip()

    username = username.removeprefix("@")

    if not re.fullmatch(
        r"[A-Za-z0-9_]{4,32}",
        username
    ):

        await send(
            message.chat.id,

            "❌ <b>Неверный формат</b>\n\n"

            "Введите Telegram-юзернейм.\n\n"

            "Пример: <code>@username</code>",

            back_kb()
        )
        return

    await state.update_data(
        recipient=f"@{username}"
    )

    await show_confirm(
        message.chat.id,
        state
    )


# ============================================
# НЕИЗВЕСТНЫЕ СООБЩЕНИЯ
# ============================================

@dp.message()
async def unknown(message: Message):

    await send(
        message.chat.id,

        "💫 <b>Миллер Stars</b>\n\n"

        "Выберите интересующий вас раздел.",

        main_kb()
    )


@dp.callback_query()
async def expired(call: CallbackQuery):

    await call.answer(
        "Кнопка устарела. Отправьте /start.",
        show_alert=True
    )


# ============================================
# ЗАПУСК
# ============================================

async def main():

    logging.basicConfig(
        level=logging.INFO
    )

    try:

        me = await bot.get_me()

        await bot.set_my_commands([
            BotCommand(
                command="start",
                description="Главное меню"
            ),
            BotCommand(
                command="contest_setup",
                description="Задать пост конкурса (админ)"
            ),
            BotCommand(
                command="contest_send",
                description="Разослать пост конкурса (админ)"
            )
        ])

        print()
        print("====================================")
        print("           MILLER STARS")
        print("====================================")
        print(f" Бот: @{me.username}")
        print(f" Администратор: {ADMIN_ID}")
        print(f" Premium эмодзи: {len(EMOJIS)}")
        print(" База данных: подключена")
        print(" Оплата: перевод на Сбер")
        print(f" Реквизиты: {SBER_PHONE}")
        print(f" Звёзды: себестоимость {money(STAR_COST)} за шт.; доплата к переводу {money(STAR_PAYMENT_FEE)}")
        print(" Бот запущен!")
        print("====================================")
        print()

        await dp.start_polling(bot)

    finally:

        db.close()

        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
