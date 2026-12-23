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


@dp.callback_query(F.data.startswith("adm:tprice:"))
async def cb_adm_tprice(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    code = callback.data.split(":", 2)[2]
    await state.set_state(AdminFSM.editing_price)
    await state.update_data(task_code=code)
    await callback.message.edit_text(f"Введи нову ціну в ⭐ для <code>{esc(code)}</code>:")
    await callback.answer()


@dp.message(AdminFSM.editing_price, F.text)
async def msg_adm_tprice(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    if not message.text.strip().isdigit():
        await message.answer("Введи ціле число зірок.")
        return
    data = await state.get_data()
    code = data["task_code"]
    tasks_map = await get_tasks_map()
    title, _ = tasks_map.get(code, (code, 70))
    await upsert_task(code, title, int(message.text.strip()))
    await state.clear()
    await message.answer(f"✅ Ціну <code>{esc(code)}</code> оновлено.", reply_markup=kb_admin_home())


@dp.callback_query(F.data.startswith("adm:file:"))
async def cb_adm_file(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    _, _, oid_s, uid_s = callback.data.split(":")
    await state.set_state(AdminFSM.waiting_file)
    await state.update_data(target_order_id=int(oid_s), target_user_id=int(uid_s))
    await callback.message.edit_text(f"📎 Надішли документ для заявки <code>#{oid_s}</code>.")
    await callback.answer()


@dp.message(AdminFSM.waiting_file, F.document)
async def msg_adm_file(message: Message, state: FSMContext, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    oid, uid = data["target_order_id"], data["target_user_id"]
    await bot.send_document(uid, message.document.file_id, caption=f"📎 Файл по заявці <code>#{oid}</code>.\n\n{DISCLAIMER_TEXT}")
    await update_order_status(oid, "done")
    await state.clear()
    await message.answer(f"✅ Заявку <code>#{oid}</code> закрито.", reply_markup=kb_admin_home())


@dp.callback_query(F.data.startswith("adm:reply:"))
async def cb_adm_reply(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    _, _, oid_s, uid_s = callback.data.split(":")
    await state.set_state(AdminFSM.waiting_reply)
    await state.update_data(target_order_id=int(oid_s), target_user_id=int(uid_s))
    await callback.message.edit_text(f"💬 Напиши відповідь для заявки <code>#{oid_s}</code>.")
    await callback.answer()


@dp.message(AdminFSM.waiting_reply, F.text)
async def msg_adm_reply(message: Message, state: FSMContext, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    oid, uid = data["target_order_id"], data["target_user_id"]
    await bot.send_message(uid, f"💬 Відповідь по заявці <code>#{oid}</code>:\n\n{esc(message.text)}")
    await state.clear()
    await message.answer("✅ Відповідь надіслано.", reply_markup=kb_admin_home())


@dp.message(F.web_app_data)
async def handle_webapp_data(message: Message, bot: Bot):
    try:
        await message.delete()
    except Exception:
        pass

    user_id = message.from_user.id
    username = message.from_user.username or ""
    await upsert_user(user_id, username)
    payload = json.loads(message.web_app_data.data)
    action = payload.get("action")
    tasks_map = await get_tasks_map()

    if action == "save_profile":
        await upsert_user(
            user_id=user_id,
            username=username,
            full_name=str(payload.get("full_name", "")).strip()[:80],
            group_name=str(payload.get("group_name", "")).strip()[:10],
            variant=str(payload.get("variant", "")).strip()[:10],
            letter_codes=str(payload.get("letter_codes", "")).strip()[:40],
        )
        await message.answer("✅ Профіль збережено та синхронізовано.", reply_markup=await kb_reply_webapp(user_id))

    elif action == "order":
        code = str(payload.get("task_code", "")).strip()[:32]
        title, stars = tasks_map.get(code, (f"Блок {code}", 70))
        oid = await create_order(user_id, code, stars_amount=stars, kind="order", status="pending")
        inv = await bot.send_invoice(
            user_id,
            title=title,
            description=f"Заявка #{oid}. Рахунок дійсний 5 хв.",
            payload=f"order:{oid}",
            currency="XTR",
            prices=[LabeledPrice(label=title, amount=stars)],
        )
        await set_order_invoice_msg(oid, inv.message_id)
        asyncio.create_task(expire_invoice_after_timeout(bot, oid, user_id, inv.message_id))

    elif action == "subscription":
        plan = str(payload.get("plan", "4w")).strip()[:16]
        stars, title, _ = SUBSCRIPTION_PRICES_STARS.get(plan, SUBSCRIPTION_PRICES_STARS["4w"])
        oid = await create_order(user_id, f"sub:{plan}", stars_amount=stars, revision_note=title, kind="subscription", status="pending")
        inv = await bot.send_invoice(
            user_id,
            title=title,
            description=f"Підписка #{oid}. Після оплати вкажи день здачі звіту для активації.",
            payload=f"sub:{oid}",
            currency="XTR",
            prices=[LabeledPrice(label=title, amount=stars)],
        )
        await set_order_invoice_msg(oid, inv.message_id)
        asyncio.create_task(expire_invoice_after_timeout(bot, oid, user_id, inv.message_id))

    elif action == "set_sub_day":
        sub_day = str(payload.get("submission_day", "")).strip()[:32]
        ok, exp_ts, plan = await activate_subscription_with_day(user_id, sub_day)
        if not ok:
            await message.answer("⚠️ Спочатку оплати підписку, а потім обери день здачі.")
            return
        exp_str = datetime.datetime.fromtimestamp(exp_ts).strftime("%d.%m.%Y")
        await message.answer(
            f"✅ Підписку <code>{esc(plan)}</code> активовано!\n• День здачі: <b>{esc(sub_day)}</b>\n• Діє до: <b>{exp_str}</b>",
            reply_markup=await kb_reply_webapp(user_id),
        )

    elif action == "redownload":
        code = str(payload.get("task_code", "")).strip()[:32]
        oid = await create_order(user_id, code, revision_note="Повторне завантаження файлу", kind="revision", status="open")
        await message.answer(f"📎 Запит <code>#{oid}</code> передано.", reply_markup=await kb_reply_webapp(user_id))
        await bot.send_message(ADMIN_ID, format_order_card(await get_order(oid), await get_user(user_id)))

    elif action == "ticket":
        note = f"[{payload.get('subject', 'Тікет')}] {payload.get('message', '')}".strip()[:800]
        oid = await create_order(user_id, "ticket", revision_note=note, kind="ticket", status="open")
        await message.answer(f"🎫 Тікет <code>#{oid}</code> надіслано.", reply_markup=await kb_reply_webapp(user_id))
        await bot.send_message(ADMIN_ID, format_order_card(await get_order(oid), await get_user(user_id)))


@dp.callback_query(F.data.startswith("sub:buy:"))
async def cb_sub_buy(callback: CallbackQuery, bot: Bot):
    plan = callback.data.split(":")[2]
    stars, title, _ = SUBSCRIPTION_PRICES_STARS.get(plan, SUBSCRIPTION_PRICES_STARS["4w"])
    uid = callback.from_user.id
    oid = await create_order(uid, f"sub:{plan}", stars_amount=stars, revision_note=title, kind="subscription", status="pending")
    inv = await bot.send_invoice(
        uid,
        title=title,
        description=f"Поновлення підписки #{oid}. Після оплати підтверди день здачі.",
        payload=f"sub:{oid}",
        currency="XTR",
        prices=[LabeledPrice(label=title, amount=stars)],
    )
    await set_order_invoice_msg(oid, inv.message_id)
    asyncio.create_task(expire_invoice_after_timeout(bot, oid, uid, inv.message_id))
    await callback.answer("Рахунок надіслано")


@dp.pre_checkout_query()
async def process_pre_checkout(pre_checkout_query: PreCheckoutQuery):
    parts = (pre_checkout_query.invoice_payload or "").split(":")
    oid = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    if oid:
        order = await get_order(oid)
        if not order or order.get("status") != "pending":
            await pre_checkout_query.answer(ok=False, error_message="Час оплати вичерпано.")
            return
    await pre_checkout_query.answer(ok=True)


@dp.message(F.successful_payment)
async def process_successful_payment(message: Message, bot: Bot):
    payment = message.successful_payment
    parts = (payment.invoice_payload or "").split(":")
    prefix = parts[0] if parts else ""
    oid = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    uid = message.from_user.id

    if oid:
        await update_order_status(oid, "paid")
        order = await get_order(oid)
        if prefix == "sub":
            plan = "12w" if (order and order.get("task_block") == "sub:12w") else "4w"
            await mark_sub_pending_day(uid, plan)
            await message.answer(
                f"✅ Оплату підписки <code>#{oid}</code> отримано ({payment.total_amount} ⭐).\n"
                "Відкрий вкладку <b>Підписка</b> в міні-аппі й укажи день здачі звіту — після цього підписка активується.",
                reply_markup=await kb_reply_webapp(uid),
            )
        else:
            await message.answer(
                f"✅ Замовлення <code>#{oid}</code> оплачено ({payment.total_amount} ⭐).",
                reply_markup=await kb_reply_webapp(uid),
            )
        await bot.send_message(ADMIN_ID, format_order_card(await get_order(oid), await get_user(uid)))


async def subscription_reminder_worker(bot: Bot):
    while True:
        try:
            now_ts = int(time.time())
            warn_ts = now_ts + 3 * 86400
            async with aiosqlite.connect(DB_PATH) as db:
                db.row_factory = aiosqlite.Row
                async with db.execute(
                    """
                    SELECT user_id, plan, submission_day, expires_at
                    FROM subscriptions
                    WHERE status = 'active' AND reminded_for_exp = 0 AND expires_at <= ?
                    """,
                    (warn_ts,),
                ) as cur:
                    rows = [dict(r) for r in await cur.fetchall()]
            for sub in rows:
                exp_str = datetime.datetime.fromtimestamp(sub["expires_at"]).strftime("%d.%m.%Y")
                try:
                    await bot.send_message(
                        sub["user_id"],
                        f"⏰ Нагадування про підписку <code>{esc(sub['plan'])}</code> (день здачі: <b>{esc(sub['submission_day'])}</b>).\n"
                        f"Діє до <b>{exp_str}</b>. Понови її для наступного місяця:",
                        reply_markup=kb_renew_subscription(),
                    )
                    async with aiosqlite.connect(DB_PATH) as db:
                        await db.execute("UPDATE subscriptions SET reminded_for_exp = 1 WHERE user_id = ?", (sub["user_id"],))
                        await db.commit()
                except Exception as e:
                    logging.warning("Reminder error for %s: %s", sub["user_id"], e)
        except Exception as e:
            logging.exception("subscription_reminder_worker error: %s", e)
        await asyncio.sleep(6 * 3600)


async def main():
    await init_db()
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    reminder_task = asyncio.create_task(subscription_reminder_worker(bot))
    try:
        while True:
            try:
                await dp.start_polling(bot)
                break
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logging.exception("Polling retry in 5s: %s", e)
                await asyncio.sleep(5)
    finally:
        reminder_task.cancel()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
