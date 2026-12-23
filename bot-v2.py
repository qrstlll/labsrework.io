import asyncio
import datetime
import html
import json
import logging
import os
import time
import urllib.parse

import aiosqlite
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
    ReplyKeyboardMarkup,
    WebAppInfo,
)

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.getenv("BOT_TOKEN", "9082917041:AAGVVdGIopKY-WMlzgQhsTKd5hdY5wVQRwc")
ADMIN_ID = int(os.getenv("ADMIN_ID", "5481529649"))
APP_VERSION = os.getenv("APP_VERSION", "12")
BASE_WEBAPP_URL = os.getenv("WEBAPP_URL", "https://labsrework-io.onrender.com").rstrip("/")
DB_PATH = os.getenv("DB_PATH", "bot.db")
INVOICE_TIMEOUT_SECONDS = 300

DEFAULT_TASKS = [
    ("1.3-1.4", "Блок 1.3–1.4", 70),
    ("1.5-1.6", "Блок 1.5–1.6", 70),
    ("4.5-4.8", "Блок 4.5–4.8", 115),
    ("4.9", "Блок 4.9", 45),
    ("2.1", "Блок 2.1", 45),
    ("2.2", "Блок 2.2", 45),
    ("2.3-2.4", "Блок 2.3–2.4", 70),
    ("3.1-3.4", "Блок 3.1–3.4", 115),
    ("3.5-3.8", "Блок 3.5–3.8", 115),
    ("3.9-3.11", "Блок 3.9–3.11", 95),
    ("3.12-3.15", "Блок 3.12–3.15", 115),
    ("3.16", "Блок 3.16", 45),
]

SUBSCRIPTION_PRICES_STARS = {
    "4w": (210, "Пакет на 4 тижні (4 етапи РГР)", 28),
    "12w": (590, "Усі 12 тижнів РГР (повний цикл)", 84),
}

DISCLAIMER_TEXT = (
    "⚠️ <i>Матеріали мають довідково-навчальний характер. "
    "Сервіс не несе відповідальності за оцінку чи результати захисту.</i>"
)


class AdminFSM(StatesGroup):
    waiting_file = State()
    waiting_reply = State()
    adding_task = State()
    editing_title = State()
    editing_price = State()


def esc(value) -> str:
    return html.escape(str(value or ""))


def is_admin(user_id: int) -> bool:
    return int(user_id) == ADMIN_ID


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT DEFAULT '',
                full_name TEXT DEFAULT '',
                group_name TEXT DEFAULT '',
                variant TEXT DEFAULT '',
                letter_codes TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                task_block TEXT,
                stars_amount INTEGER DEFAULT 0,
                revision_note TEXT DEFAULT '',
                kind TEXT DEFAULT 'order',
                status TEXT DEFAULT 'pending',
                invoice_msg_id INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                code TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                price_stars INTEGER NOT NULL DEFAULT 70
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS subscriptions (
                user_id INTEGER PRIMARY KEY,
                plan TEXT NOT NULL DEFAULT '4w',
                submission_day TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'inactive',
                expires_at INTEGER NOT NULL DEFAULT 0,
                reminded_for_exp INTEGER NOT NULL DEFAULT 0,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        for code, title, price in DEFAULT_TASKS:
            await db.execute(
                "INSERT OR IGNORE INTO tasks (code, title, price_stars) VALUES (?, ?, ?)",
                (code, title, price),
            )
        await db.commit()


async def get_tasks_map() -> dict[str, tuple[str, int]]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT code, title, price_stars FROM tasks ORDER BY rowid") as cur:
            rows = await cur.fetchall()
            return {r["code"]: (r["title"], int(r["price_stars"])) for r in rows}


async def upsert_task(code: str, title: str, price_stars: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO tasks (code, title, price_stars) VALUES (?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                title = excluded.title,
                price_stars = excluded.price_stars
            """,
            (code, title, price_stars),
        )
        await db.commit()


async def get_paid_blocks(user_id: int) -> list[str]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT DISTINCT task_block
            FROM orders
            WHERE user_id = ?
              AND status IN ('paid', 'done', 'in_progress')
              AND kind = 'order'
              AND task_block != ''
            """,
            (user_id,),
        ) as cur:
            return [r[0] for r in await cur.fetchall() if r[0]]


async def upsert_user(user_id: int, username="", full_name="", group_name="", variant="", letter_codes=""):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO users (user_id, username, full_name, group_name, variant, letter_codes)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = CASE WHEN excluded.username != '' THEN excluded.username ELSE users.username END,
                full_name = CASE WHEN excluded.full_name != '' THEN excluded.full_name ELSE users.full_name END,
                group_name = CASE WHEN excluded.group_name != '' THEN excluded.group_name ELSE users.group_name END,
                variant = CASE WHEN excluded.variant != '' THEN excluded.variant ELSE users.variant END,
                letter_codes = CASE WHEN excluded.letter_codes != '' THEN excluded.letter_codes ELSE users.letter_codes END
            """,
            (user_id, username, full_name, group_name, variant, letter_codes),
        )
        await db.commit()


async def get_user(user_id: int) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def get_subscription(user_id: int) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM subscriptions WHERE user_id = ?", (user_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def kb_reply_webapp(user_id: int) -> ReplyKeyboardMarkup:
    paid_blocks = await get_paid_blocks(user_id)
    tasks_map = await get_tasks_map()
    user = await get_user(user_id) or {}
    sub = await get_subscription(user_id) or {"status": "inactive"}

    profile_payload = {
        "full_name": user.get("full_name", ""),
        "group_name": user.get("group_name", ""),
        "variant": user.get("variant", ""),
        "letter_codes": user.get("letter_codes", ""),
    }
    sub_payload = {
        "plan": sub.get("plan", "4w"),
        "status": sub.get("status", "inactive"),
        "submission_day": sub.get("submission_day", ""),
        "expires_at": int(sub.get("expires_at") or 0),
    }
    catalog = [{"code": c, "title": t, "price": p} for c, (t, p) in tasks_map.items()]

    paid_param = ",".join(sorted(set(paid_blocks)))
    enc_profile = urllib.parse.quote(json.dumps(profile_payload, ensure_ascii=False))
    enc_sub = urllib.parse.quote(json.dumps(sub_payload, ensure_ascii=False))
    enc_catalog = urllib.parse.quote(json.dumps(catalog, ensure_ascii=False))

    sep = "&" if "?" in BASE_WEBAPP_URL else "?"
    url = (
        f"{BASE_WEBAPP_URL}{sep}v={APP_VERSION}"
        f"&paid={paid_param}&profile={enc_profile}&sub={enc_sub}&catalog={enc_catalog}"
    )
    if len(url) > 4000:
        url = (
            f"{BASE_WEBAPP_URL}{sep}v={APP_VERSION}"
            f"&paid={paid_param}&profile={enc_profile}&sub={enc_sub}"
        )
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="🚀 Відкрити LabsRework", web_app=WebAppInfo(url=url))]],
        resize_keyboard=True,
    )


async def create_order(user_id: int, task_block: str, stars_amount=0, revision_note="", kind="order", status="pending", invoice_msg_id=0) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """
            INSERT INTO orders (user_id, task_block, stars_amount, revision_note, kind, status, invoice_msg_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, task_block, stars_amount, revision_note, kind, status, invoice_msg_id),
        )
        await db.commit()
        return cur.lastrowid


async def set_order_invoice_msg(order_id: int, msg_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE orders SET invoice_msg_id = ? WHERE id = ?", (msg_id, order_id))
        await db.commit()


async def get_order(order_id: int) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def update_order_status(order_id: int, status: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))
        await db.commit()


async def mark_sub_pending_day(user_id: int, plan: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO subscriptions (user_id, plan, submission_day, status, expires_at, reminded_for_exp)
            VALUES (?, ?, '', 'pending_day', 0, 0)
            ON CONFLICT(user_id) DO UPDATE SET
                plan = excluded.plan,
                status = CASE WHEN subscriptions.status = 'active' THEN 'active' ELSE 'pending_day' END,
                updated_at = CURRENT_TIMESTAMP
            """,
            (user_id, plan),
        )
        await db.commit()


async def activate_subscription_with_day(user_id: int, submission_day: str) -> tuple[bool, int, str]:
    now_ts = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM subscriptions WHERE user_id = ?", (user_id,)) as cur:
            sub = await cur.fetchone()
        if not sub:
            return False, 0, "4w"
        plan = sub["plan"] or "4w"
        _, _, days = SUBSCRIPTION_PRICES_STARS.get(plan, (210, "", 28))
        base_ts = max(now_ts, int(sub["expires_at"] or 0))
        new_exp = base_ts + days * 86400
        await db.execute(
            """
            UPDATE subscriptions
            SET submission_day = ?, status = 'active', expires_at = ?, reminded_for_exp = 0, updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ?
            """,
            (submission_day, new_exp, user_id),
        )
        await db.commit()
        return True, new_exp, plan


async def get_orders_by_kind(kind: str, limit: int = 8) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM orders WHERE kind = ? AND status NOT IN ('done', 'expired', 'cancelled') ORDER BY id DESC LIMIT ?",
            (kind, limit),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_stats() -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        users = (await (await db.execute("SELECT COUNT(*) FROM users")).fetchone())[0]
        orders = (await (await db.execute("SELECT COUNT(*) FROM orders")).fetchone())[0]
        revs = (await (await db.execute("SELECT COUNT(*) FROM orders WHERE kind='revision' AND status IN ('open','in_progress')")).fetchone())[0]
        tix = (await (await db.execute("SELECT COUNT(*) FROM orders WHERE kind='ticket' AND status IN ('open','in_progress')")).fetchone())[0]
        stars = (await (await db.execute("SELECT COALESCE(SUM(stars_amount),0) FROM orders WHERE status='paid'")).fetchone())[0]
    return {"users": users, "orders": orders, "revs": revs, "tix": tix, "stars": stars}


def kb_admin_home() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🛠 Правки", callback_data="adm:list:revision"),
                InlineKeyboardButton(text="🎫 Тікети", callback_data="adm:list:ticket"),
                InlineKeyboardButton(text="📦 Замовлення", callback_data="adm:list:order"),
            ],
            [InlineKeyboardButton(text="📚 Завдання (ціни/назви)", callback_data="adm:tasks:0")],
            [InlineKeyboardButton(text="📊 Статистика", callback_data="adm:stats")],
        ]
    )


def kb_order_actions(order_id: int, user_id: int, back_kind: str = "order") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⏳ В роботу", callback_data=f"adm:st:{order_id}:in_progress:{back_kind}"),
                InlineKeyboardButton(text="✅ Закрити", callback_data=f"adm:st:{order_id}:done:{back_kind}"),
                InlineKeyboardButton(text="❌ Скасувати", callback_data=f"adm:st:{order_id}:cancelled:{back_kind}"),
            ],
            [
                InlineKeyboardButton(text="📎 Файл", callback_data=f"adm:file:{order_id}:{user_id}"),
                InlineKeyboardButton(text="💬 Відповідь", callback_data=f"adm:reply:{order_id}:{user_id}"),
            ],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"adm:list:{back_kind}")],
        ]
    )


def kb_renew_subscription() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔄 4 тижні (210 ⭐)", callback_data="sub:buy:4w")],
            [InlineKeyboardButton(text="🔄 12 тижнів (590 ⭐)", callback_data="sub:buy:12w")],
        ]
    )


def format_admin_text(stats: dict) -> str:
    return (
        "🛡 <b>Адмін-панель LabsRework</b>\n\n"
        f"• Студентів: <b>{stats['users']}</b>\n"
        f"• Записів: <b>{stats['orders']}</b>\n"
        f"• Правки: <b>{stats['revs']}</b> · Тікети: <b>{stats['tix']}</b>\n"
        f"• Оплати: <b>{stats['stars']} ⭐</b>"
    )


def format_order_card(order: dict, user: dict | None) -> str:
    uname = f"@{esc(user['username'])}" if user and user.get("username") else "—"
    full = esc(user["full_name"]) if user and user.get("full_name") else f"ID {order['user_id']}"
    return (
        f"<b>#{order['id']}</b> · <code>{esc(order['kind'])}</code> · <b>{esc(order['status'])}</b>\n"
        f"• Блок: <code>{esc(order['task_block'])}</code>\n"
        f"• Студент: {full} ({uname}, <code>{order['user_id']}</code>)\n"
        f"• Сума: <b>{order['stars_amount']} ⭐</b>\n"
        + (f"• Деталі: <blockquote>{esc(order['revision_note'])}</blockquote>" if order.get("revision_note") else "")
    )


async def expire_invoice_after_timeout(bot: Bot, order_id: int, user_id: int, invoice_msg_id: int):
    await asyncio.sleep(INVOICE_TIMEOUT_SECONDS)
    order = await get_order(order_id)
    if not order or order.get("status") != "pending":
        return
    await update_order_status(order_id, "expired")
    if invoice_msg_id:
        try:
            await bot.delete_message(chat_id=user_id, message_id=invoice_msg_id)
        except Exception:
            pass
    try:
        await bot.send_message(
            user_id,
            f"⌛ Час оплати замовлення <code>#{order_id}</code> (5 хв) вичерпано.",
            reply_markup=await kb_reply_webapp(user_id),
        )
    except Exception:
        pass


dp = Dispatcher(storage=MemoryStorage())


@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await upsert_user(message.from_user.id, message.from_user.username or "")
    user = await get_user(message.from_user.id)
    greeting = f"👋 З поверненням, <b>{esc(user['full_name'])}</b>!" if user and user.get("full_name") else "👋 <b>LabsRework</b>"
    await message.answer(
        f"{greeting}\n\nЗараз канікули, поточний звіт приховано. Відкривай міні-апп кнопкою нижче.\n\n{DISCLAIMER_TEXT}",
        reply_markup=await kb_reply_webapp(message.from_user.id),
    )


@dp.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    stats = await get_stats()
    await message.answer(format_admin_text(stats), reply_markup=kb_admin_home())


@dp.callback_query(F.data == "adm:home")
async def cb_adm_home(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.clear()
    stats = await get_stats()
    await callback.message.edit_text(format_admin_text(stats), reply_markup=kb_admin_home())
    await callback.answer()


@dp.callback_query(F.data == "adm:stats")
async def cb_adm_stats(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    stats = await get_stats()
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:home")]])
    await callback.message.edit_text(format_admin_text(stats), reply_markup=kb)
    await callback.answer()


@dp.callback_query(F.data.startswith("adm:list:"))
async def cb_adm_list(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    kind = callback.data.split(":")[2]
    orders = await get_orders_by_kind(kind, limit=6)
    rows = [
        [InlineKeyboardButton(text=f"#{o['id']} · {o['task_block']} ({o['status']})", callback_data=f"adm:view:{o['id']}:{kind}")]
        for o in orders
    ]
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:home")])
    text = f"Список <code>{esc(kind)}</code>:" if orders else f"Активних записів <code>{esc(kind)}</code> немає."
    await callback.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await callback.answer()


@dp.callback_query(F.data.startswith("adm:view:"))
async def cb_adm_view(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    _, _, oid_s, back_kind = callback.data.split(":")
    order = await get_order(int(oid_s))
    if not order:
        await callback.answer("Не знайдено", show_alert=True)
        return
    user = await get_user(order["user_id"])
    await callback.message.edit_text(
        format_order_card(order, user),
        reply_markup=kb_order_actions(order["id"], order["user_id"], back_kind),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("adm:st:"))
async def cb_adm_status(callback: CallbackQuery, bot: Bot):
    if not is_admin(callback.from_user.id):
        return
    _, _, oid_s, new_status, back_kind = callback.data.split(":")
    oid = int(oid_s)
    prev = await get_order(oid)
    await update_order_status(oid, new_status)
    if new_status == "cancelled" and prev and prev.get("invoice_msg_id"):
        try:
            await bot.delete_message(prev["user_id"], prev["invoice_msg_id"])
        except Exception:
            pass
    order = await get_order(oid)
    user = await get_user(order["user_id"]) if order else None
    await callback.message.edit_text(
        format_order_card(order, user),
        reply_markup=kb_order_actions(oid, order["user_id"], back_kind),
    )
    await callback.answer(f"Статус: {new_status}")


@dp.callback_query(F.data.startswith("adm:tasks:"))
async def cb_adm_tasks(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    tasks_map = await get_tasks_map()
    rows = [
        [InlineKeyboardButton(text=f"{code} · {title} ({price}⭐)", callback_data=f"adm:tedit:{code}")]
        for code, (title, price) in tasks_map.items()
    ]
    rows.append([InlineKeyboardButton(text="➕ Додати завдання", callback_data="adm:tadd")])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:home")])
    await callback.message.edit_text("<b>Каталог завдань</b> (натисни для редагування):", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await callback.answer()


@dp.callback_query(F.data == "adm:tadd")
async def cb_adm_tadd(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminFSM.adding_task)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:tasks:0")]])
    await callback.message.edit_text(
        "Введи одним рядком: <code>код | назва | ціна_зірок</code>\nНаприклад: <code>4.10 | Блок 4.10 | 85</code>",
        reply_markup=kb,
    )
    await callback.answer()


@dp.message(AdminFSM.adding_task, F.text)
async def msg_adm_tadd(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    parts = [p.strip() for p in message.text.split("|")]
    if len(parts) != 3 or not parts[2].isdigit():
        await message.answer("Формат: <code>код | назва | ціна_зірок</code>")
        return
    await upsert_task(parts[0], parts[1], int(parts[2]))
    await state.clear()
    await message.answer(f"✅ Додано <code>{esc(parts[0])}</code> ({parts[2]} ⭐).", reply_markup=kb_admin_home())


@dp.callback_query(F.data.startswith("adm:tedit:"))
async def cb_adm_tedit(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    code = callback.data.split(":", 2)[2]
    tasks_map = await get_tasks_map()
    title, price = tasks_map.get(code, (code, 70))
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✏️ Змінити назву", callback_data=f"adm:tname:{code}")],
            [InlineKeyboardButton(text="⭐ Змінити ціну", callback_data=f"adm:tprice:{code}")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:tasks:0")],
        ]
    )
    await callback.message.edit_text(f"Завдання <code>{esc(code)}</code>\nНазва: <b>{esc(title)}</b>\nЦіна: <b>{price} ⭐</b>", reply_markup=kb)
    await callback.answer()


@dp.callback_query(F.data.startswith("adm:tname:"))
async def cb_adm_tname(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    code = callback.data.split(":", 2)[2]
    await state.set_state(AdminFSM.editing_title)
    await state.update_data(task_code=code)
    await callback.message.edit_text(f"Введи нову назву для <code>{esc(code)}</code>:")
    await callback.answer()


@dp.message(AdminFSM.editing_title, F.text)
async def msg_adm_tname(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    code = data["task_code"]
    tasks_map = await get_tasks_map()
    _, price = tasks_map.get(code, (code, 70))
    await upsert_task(code, message.text.strip()[:80], price)
    await state.clear()
    await message.answer(f"✅ Назву <code>{esc(code)}</code> оновлено.", reply_markup=kb_admin_home())


@dp
