import asyncio
import html
import json
import logging
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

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

BASE_DIR = Path(__file__).resolve().parent
BOT_TOKEN = os.getenv("BOT_TOKEN", "9082917041:AAGVVdGIopKY-WMlzgQhsTKd5hdY5wVQRwc")
ADMIN_ID = int(os.getenv("ADMIN_ID", "5481529649"))
APP_VERSION = os.getenv("APP_VERSION", "11")
BASE_WEBAPP_URL = os.getenv("WEBAPP_URL", "https://labsrework-io.onrender.com").rstrip("/")
WEBAPP_URL = (
    f"{BASE_WEBAPP_URL}&v={APP_VERSION}" if "?" in BASE_WEBAPP_URL else f"{BASE_WEBAPP_URL}/?v={APP_VERSION}"
)
DB_PATH = os.getenv("DB_PATH", str(BASE_DIR / "bot.db"))
KYIV_TZ = ZoneInfo("Europe/Kyiv")
INVOICE_TIMEOUT_SECONDS = 300

TASK_PRICES_STARS = {
    "1.3-1.4": 70,
    "1.5-1.6": 70,
    "4.5-4.8": 115,
    "4.9": 45,
    "2.1": 45,
    "2.2": 45,
    "2.3-2.4": 70,
    "3.1-3.4": 115,
    "3.5-3.8": 115,
    "3.9-3.11": 95,
    "3.12-3.15": 115,
    "3.16": 45,
}

SUBSCRIPTION_PRICES_STARS = {
    "4w": (210, "Пакет на 4 тижні (4 етапи РГР)"),
    "12w": (590, "Усі 12 тижнів РГР (повний цикл)"),
}

DISCLAIMER_TEXT = (
    "⚠️ <i>Матеріали мають довідково-навчальний характер. "
    "Сервіс не несе відповідальності за оцінку чи результати захисту.</i>"
)


class AdminFSM(StatesGroup):
    waiting_file = State()
    waiting_reply = State()


def esc(value) -> str:
    return html.escape(str(value or ""))


def is_admin(user_id: int) -> bool:
    return int(user_id) == ADMIN_ID


def kb_reply_webapp(paid_blocks: list[str] | None = None) -> ReplyKeyboardMarkup:
    paid_param = ",".join(sorted(set(paid_blocks or [])))
    sep = "&" if "?" in WEBAPP_URL else "?"
    url = f"{WEBAPP_URL}{sep}paid={paid_param}"
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="🚀 Відкрити LabsRework", web_app=WebAppInfo(url=url))]],
        resize_keyboard=True,
    )


def kb_admin_panel() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🛠 Відкриті правки", callback_data="adm:list:revision"),
                InlineKeyboardButton(text="🎫 Тікети", callback_data="adm:list:ticket"),
            ],
            [
                InlineKeyboardButton(text="📦 Замовлення", callback_data="adm:list:order"),
                InlineKeyboardButton(text="📊 Статистика", callback_data="adm:stats"),
            ],
        ]
    )


def kb_order_actions(order_id: int, user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⏳ В роботу", callback_data=f"adm:status:{order_id}:in_progress"),
                InlineKeyboardButton(text="✅ Закрити", callback_data=f"adm:status:{order_id}:done"),
                InlineKeyboardButton(text="❌ Скасувати", callback_data=f"adm:status:{order_id}:cancelled"),
            ],
            [
                InlineKeyboardButton(text="📎 Надіслати файл", callback_data=f"adm:file:{order_id}:{user_id}"),
                InlineKeyboardButton(text="💬 Відповісти", callback_data=f"adm:reply:{order_id}:{user_id}"),
            ],
        ]
    )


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
        async with db.execute("PRAGMA table_info(users)") as cur:
            user_cols = {row[1] for row in await cur.fetchall()}
        for col in ("username", "full_name", "group_name", "variant", "letter_codes"):
            if col not in user_cols:
                await db.execute(f"ALTER TABLE users ADD COLUMN {col} TEXT DEFAULT ''")

        async with db.execute("PRAGMA table_info(orders)") as cur:
            order_cols = {row[1] for row in await cur.fetchall()}
        if "revision_note" not in order_cols:
            await db.execute("ALTER TABLE orders ADD COLUMN revision_note TEXT DEFAULT ''")
        if "kind" not in order_cols:
            await db.execute("ALTER TABLE orders ADD COLUMN kind TEXT DEFAULT 'order'")
        if "invoice_msg_id" not in order_cols:
            await db.execute("ALTER TABLE orders ADD COLUMN invoice_msg_id INTEGER DEFAULT 0")
        await db.commit()


async def upsert_user(
    user_id: int,
    username: str = "",
    full_name: str = "",
    group_name: str = "",
    variant: str = "",
    letter_codes: str = "",
):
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
            rows = await cur.fetchall()
            return [row[0] for row in rows if row[0]]


async def create_order(
    user_id: int,
    task_block: str,
    stars_amount: int = 0,
    revision_note: str = "",
    kind: str = "order",
    status: str = "pending",
    invoice_msg_id: int = 0,
) -> int:
    created_at = datetime.now(KYIV_TZ).strftime("%Y-%m-%d %H:%M:%S")
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """
            INSERT INTO orders (user_id, task_block, stars_amount, revision_note, kind, status, invoice_msg_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, task_block, stars_amount, revision_note, kind, status, invoice_msg_id, created_at),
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


async def get_orders_by_kind(kind: str, limit: int = 10) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM orders WHERE kind = ? AND status NOT IN ('done', 'expired', 'cancelled') ORDER BY id DESC LIMIT ?",
            (kind, limit),
        ) as cur:
            rows = await cur.fetchall()
            return [dict(r) for r in rows]


async def get_stats() -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT COUNT(*) FROM users") as c1:
            users_count = (await c1.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM orders") as c2:
            orders_count = (await c2.fetchone())[0]
        async with db.execute(
            "SELECT COUNT(*) FROM orders WHERE kind = 'revision' AND status IN ('open', 'in_progress')"
        ) as c3:
            open_revisions = (await c3.fetchone())[0]
        async with db.execute(
            "SELECT COUNT(*) FROM orders WHERE kind = 'ticket' AND status IN ('open', 'in_progress')"
        ) as c4:
            open_tickets = (await c4.fetchone())[0]
        async with db.execute(
            "SELECT COALESCE(SUM(stars_amount), 0) FROM orders WHERE status = 'paid'"
        ) as c5:
            stars_sum = (await c5.fetchone())[0]
    return {
        "users": users_count,
        "orders": orders_count,
        "open_revisions": open_revisions,
        "open_tickets": open_tickets,
        "stars": stars_sum,
    }


def format_admin_card(order: dict, user: dict | None) -> str:
    uname = f"@{esc(user['username'])}" if user and user.get("username") else "—"
    full_name = esc(user["full_name"]) if user and user.get("full_name") else f"ID {order['user_id']}"
    group_name = esc(user["group_name"]) if user and user.get("group_name") else "—"
    variant = esc(user["variant"]) if user and user.get("variant") else "—"
    codes = esc(user["letter_codes"]) if user and user.get("letter_codes") else "—"

    kind = order.get("kind")
    if kind == "revision":
        header = "🛠 <b>НОВА ПРАВКА</b>"
    elif kind == "ticket":
        header = "🎫 <b>НОВИЙ ТІКЕТ</b>"
    else:
        header = "📦 <b>ЗАМОВЛЕННЯ</b>"

    created_at = esc(order.get("created_at") or "—")
    text = (
        f"{header} <code>#{order['id']}</code> · статус: <b>{esc(order['status'])}</b>\n"
        f"• <b>Час:</b> <code>{created_at}</code>\n"
        f"• <b>Блок:</b> <code>{esc(order['task_block'])}</code>\n"
        f"• <b>Студент:</b> {full_name} ({group_name}, вар. {variant})\n"
        f"• <b>TG:</b> {uname} (<code>{order['user_id']}</code>)\n"
        f"• <b>Коди:</b> <code>{codes}</code>\n"
    )
    if order.get("stars_amount"):
        text += f"• <b>Сума:</b> <b>{order['stars_amount']} ⭐</b>\n"
    if order.get("revision_note"):
        text += f"• <b>Деталі:</b>\n<blockquote>{esc(order['revision_note'])}</blockquote>\n"
    return text


async def notify_admin_order(bot: Bot, order_id: int):
    order = await get_order(order_id)
    if not order:
        return
    user = await get_user(order["user_id"])
    await bot.send_message(
        chat_id=ADMIN_ID,
        text=format_admin_card(order, user),
        reply_markup=kb_order_actions(order["id"], order["user_id"]),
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
        paid_blocks = await get_paid_blocks(user_id)
        await bot.send_message(
            chat_id=user_id,
            text=f"⌛ Час оплати замовлення <code>#{order_id}</code> (5 хв) вичерпано. Рахунок скасовано.",
            reply_markup=kb_reply_webapp(paid_blocks),
        )
    except Exception:
        pass


dp = Dispatcher(storage=MemoryStorage())


@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await upsert_user(user_id=message.from_user.id, username=message.from_user.username or "")
    user = await get_user(message.from_user.id)
    paid_blocks = await get_paid_blocks(message.from_user.id)
    greeting = f"👋 З поверненням, <b>{esc(user['full_name'])}</b>!" if user and user.get("full_name") else "👋 <b>LabsRework</b>"
    text = (
        f"{greeting}\n\n"
        "Відкривай додаток кнопкою нижче — там графік РГР, профіль, куплені завдання, правки та тікети.\n\n"
        f"{DISCLAIMER_TEXT}"
    )
    logging.info("USER %s paid_blocks=%s", message.from_user.id, paid_blocks)
    await message.answer(text, reply_markup=kb_reply_webapp(paid_blocks))


@dp.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    stats = await get_stats()
    text = (
        "🛡 <b>Адмін-панель LabsRework</b>\n\n"
        f"• Студентів: <b>{stats['users']}</b>\n"
        f"• Записів у базі: <b>{stats['orders']}</b>\n"
        f"• Відкритих правок: <b>{stats['open_revisions']}</b>\n"
        f"• Відкритих тікетів: <b>{stats['open_tickets']}</b>\n"
        f"• Сума оплат: <b>{stats['stars']} ⭐</b>"
    )
    await message.answer(text, reply_markup=kb_admin_panel())


@dp.callback_query(F.data == "adm:stats")
async def cb_admin_stats(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer()
        return
    stats = await get_stats()
    text = (
        "📊 <b>Статистика LabsRework</b>\n\n"
        f"• Студентів: <b>{stats['users']}</b>\n"
        f"• Записів у базі: <b>{stats['orders']}</b>\n"
        f"• Відкритих правок: <b>{stats['open_revisions']}</b>\n"
        f"• Відкритих тікетів: <b>{stats['open_tickets']}</b>\n"
        f"• Сума оплат: <b>{stats['stars']} ⭐</b>"
    )
    await callback.message.edit_text(text, reply_markup=kb_admin_panel())
    await callback.answer()


@dp.callback_query(F.data.startswith("adm:list:"))
async def cb_admin_list(callback: CallbackQuery, bot: Bot):
    if not is_admin(callback.from_user.id):
        await callback.answer()
        return
    kind = callback.data.split(":")[2]
    orders = await get_orders_by_kind(kind, limit=5)
    if not orders:
        await callback.answer("Активних записів немає", show_alert=True)
        return
    await callback.answer()
    for order in orders:
        user = await get_user(order["user_id"])
        await bot.send_message(
            chat_id=ADMIN_ID,
            text=format_admin_card(order, user),
            reply_markup=kb_order_actions(order["id"], order["user_id"]),
        )


@dp.callback_query(F.data.startswith("adm:status:"))
async def cb_admin_status(callback: CallbackQuery, bot: Bot):
    if not is_admin(callback.from_user.id):
        await callback.answer()
        return
    _, _, order_id_s, new_status = callback.data.split(":")
    order_id = int(order_id_s)
    prev_order = await get_order(order_id)
    await update_order_status(order_id, new_status)
    order = await get_order(order_id)
    user = await get_user(order["user_id"]) if order else None

    if new_status == "cancelled" and prev_order:
        inv_msg_id = prev_order.get("invoice_msg_id") or 0
        target_uid = prev_order.get("user_id")
        if inv_msg_id and target_uid:
            try:
                await bot.delete_message(chat_id=target_uid, message_id=inv_msg_id)
            except Exception:
                pass
        if target_uid:
            try:
                paid_blocks = await get_paid_blocks(target_uid)
                await bot.send_message(
                    chat_id=target_uid,
                    text=f"❌ Замовлення <code>#{order_id}</code> скасовано адміністратором.",
                    reply_markup=kb_reply_webapp(paid_blocks),
                )
            except Exception:
                pass

    if order:
        await callback.message.edit_text(
            format_admin_card(order, user),
            reply_markup=kb_order_actions(order["id"], order["user_id"]),
        )
    await callback.answer(f"Статус: {new_status}")


@dp.callback_query(F.data.startswith("adm:file:"))
async def cb_admin_file(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer()
        return
    _, _, order_id_s, user_id_s = callback.data.split(":")
    await state.set_state(AdminFSM.waiting_file)
    await state.update_data(target_order_id=int(order_id_s), target_user_id=int(user_id_s))
    await callback.message.answer(f"📎 Надішли документ для заявки <code>#{order_id_s}</code>.")
    await callback.answer()


@dp.callback_query(F.data.startswith("adm:reply:"))
async def cb_admin_reply(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer()
        return
    _, _, order_id_s, user_id_s = callback.data.split(":")
    await state.set_state(AdminFSM.waiting_reply)
    await state.update_data(target_order_id=int(order_id_s), target_user_id=int(user_id_s))
    await callback.message.answer(f"💬 Напиши текст відповіді для заявки <code>#{order_id_s}</code>.")
    await callback.answer()


@dp.message(AdminFSM.waiting_file, F.document)
async def admin_receive_file(message: Message, state: FSMContext, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    order_id = data["target_order_id"]
    target_user_id = data["target_user_id"]
    order = await get_order(order_id)
    block = order["task_block"] if order else ""

    await bot.send_document(
        chat_id=target_user_id,
        document=message.document.file_id,
        caption=f"📎 Оновлений файл по <code>{esc(block)}</code> (заявка <code>#{order_id}</code>).\n\n{DISCLAIMER_TEXT}",
    )
    await update_order_status(order_id, "done")
    await state.clear()
    await message.answer(f"✅ Файл надіслано студенту, заявку <code>#{order_id}</code> закрито.")


@dp.message(AdminFSM.waiting_reply, F.text)
async def admin_receive_reply(message: Message, state: FSMContext, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    order_id = data["target_order_id"]
    target_user_id = data["target_user_id"]

    await bot.send_message(
        chat_id=target_user_id,
        text=f"💬 Відповідь по заявці <code>#{order_id}</code>:\n\n{esc(message.text)}",
    )
    await state.clear()
    await message.answer(f"✅ Відповідь надіслано по заявці <code>#{order_id}</code>.")


@dp.message(F.web_app_data)
async def handle_webapp_data(message: Message, bot: Bot):
    try:
        await message.delete()
    except Exception:
        pass

    user_id = message.from_user.id
    username = message.from_user.username or ""
    await upsert_user(user_id=user_id, username=username)

    try:
        payload = json.loads(message.web_app_data.data)
    except Exception:
        await message.answer("⚠️ Некоректні дані з мінізастосунку.")
        return

    action = payload.get("action")
    paid_blocks = await get_paid_blocks(user_id)

    if action == "save_profile":
        await upsert_user(
            user_id=user_id,
            username=username,
            full_name=str(payload.get("full_name", "")).strip()[:80],
            group_name=str(payload.get("group_name", "")).strip()[:10],
            variant=str(payload.get("variant", "")).strip()[:10],
            letter_codes=str(payload.get("letter_codes", "")).strip()[:40],
        )
        await message.answer("✅ Дані профілю збережено.", reply_markup=kb_reply_webapp(paid_blocks))

    elif action == "order":
        task_code = str(payload.get("task_code", "")).strip()[:32]
        revision_note = str(payload.get("revision_note", "")).strip()[:800]
        is_revision = bool(payload.get("free_revision_request"))

        if is_revision:
            order_id = await create_order(
                user_id=user_id,
                task_block=task_code,
                stars_amount=0,
                revision_note=revision_note,
                kind="revision",
                status="open",
            )
            await message.answer(
                f"🛠 Правки по <code>{esc(task_code)}</code> надіслано (заявка <code>#{order_id}</code>).",
                reply_markup=kb_reply_webapp(paid_blocks),
            )
            await notify_admin_order(bot, order_id)
        else:
            stars = TASK_PRICES_STARS.get(task_code, 70)
            order_id = await create_order(
                user_id=user_id,
                task_block=task_code,
                stars_amount=stars,
                revision_note="",
                kind="order",
                status="pending",
            )
            try:
                inv_msg = await bot.send_invoice(
                    chat_id=user_id,
                    title=f"РГР · Блок {task_code}",
                    description=f"Оформлення блоку {task_code} (заявка #{order_id}). Рахунок дійсний 5 хв.",
                    payload=f"order:{order_id}",
                    currency="XTR",
                    prices=[LabeledPrice(label=f"Блок {task_code}", amount=stars)],
                )
                await set_order_invoice_msg(order_id, inv_msg.message_id)
                asyncio.create_task(expire_invoice_after_timeout(bot, order_id, user_id, inv_msg.message_id))
            except Exception as e:
                logging.exception("send_invoice failed for order #%s: %s", order_id, e)
                await message.answer(
                    f"⚠️ Не вдалося виставити рахунок у Stars для заявки <code>#{order_id}</code>.",
                    reply_markup=kb_reply_webapp(paid_blocks),
                )

    elif action == "subscription":
        plan = str(payload.get("plan", "4w")).strip()[:16]
        stars, title = SUBSCRIPTION_PRICES_STARS.get(plan, (210, "Пакет на 4 тижні"))
        order_id = await create_order(
            user_id=user_id,
            task_block=f"sub:{plan}",
            stars_amount=stars,
            revision_note=title,
            kind="subscription",
            status="pending",
        )
        try:
            inv_msg = await bot.send_invoice(
                chat_id=user_id,
                title=title,
                description=f"Підписка {plan} (заявка #{order_id}). Рахунок дійсний 5 хв.",
                payload=f"sub:{order_id}",
                currency="XTR",
                prices=[LabeledPrice(label=title, amount=stars)],
            )
            await set_order_invoice_msg(order_id, inv_msg.message_id)
            asyncio.create_task(expire_invoice_after_timeout(bot, order_id, user_id, inv_msg.message_id))
        except Exception as e:
            logging.exception("send_invoice failed for subscription #%s: %s", order_id, e)
            await message.answer(
                f"⚠️ Не вдалося виставити рахунок у Stars для підписки <code>#{order_id}</code>.",
                reply_markup=kb_reply_webapp(paid_blocks),
            )

    elif action == "redownload":
        task_code = str(payload.get("task_code", "")).strip()[:32]
        order_id = await create_order(
            user_id=user_id,
            task_block=task_code,
            stars_amount=0,
            revision_note="Запит на повторне завантаження файлу",
            kind="revision",
            status="open",
        )
        await message.answer(
            f"📎 Запит на повторне завантаження <code>{esc(task_code)}</code> передано (<code>#{order_id}</code>).",
            reply_markup=kb_reply_webapp(paid_blocks),
        )
        await notify_admin_order(bot, order_id)

    elif action == "ticket":
        subject = str(payload.get("subject", "Тікет")).strip()[:80]
        body = str(payload.get("message", "")).strip()[:800]
        note = f"[{subject}] {body}".strip()
        order_id = await create_order(
            user_id=user_id,
            task_block="ticket",
            stars_amount=0,
            revision_note=note,
            kind="ticket",
            status="open",
        )
        await message.answer(
            f"🎫 Тікет <code>#{order_id}</code> надіслано в адмінку.",
            reply_markup=kb_reply_webapp(paid_blocks),
        )
        await notify_admin_order(bot, order_id)


@dp.pre_checkout_query()
async def process_pre_checkout_query(pre_checkout_query: PreCheckoutQuery):
    payload = pre_checkout_query.invoice_payload or ""
    parts = payload.split(":")
    order_id = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    logging.info("PRE_CHECKOUT user=%s payload=%s", pre_checkout_query.from_user.id, payload)
    if order_id:
        order = await get_order(order_id)
        if not order or order.get("status") != "pending":
            await pre_checkout_query.answer(
                ok=False,
                error_message="Час оплати (5 хв) вичерпано. Створіть нове замовлення в додатку.",
            )
            return
    await pre_checkout_query.answer(ok=True)


@dp.message(F.successful_payment)
async def process_successful_payment(message: Message, bot: Bot):
    payment = message.successful_payment
    payload = payment.invoice_payload
    parts = payload.split(":")
    kind_prefix = parts[0] if parts else ""
    order_id = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    stars = payment.total_amount
    logging.info("PAID user=%s payload=%s stars=%s", message.from_user.id, payload, stars)

    if order_id:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "UPDATE orders SET status = 'paid', stars_amount = ? WHERE id = ?",
                (stars, order_id),
            )
            await db.commit()

        paid_blocks = await get_paid_blocks(message.from_user.id)
        label = "Підписку" if kind_prefix == "sub" else "Замовлення"
        await message.answer(
            f"✅ {label} <code>#{order_id}</code> оплачено ({stars} ⭐). Передано в роботу.",
            reply_markup=kb_reply_webapp(paid_blocks),
        )
        await notify_admin_order(bot, order_id)


async def main():
    await init_db()
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    while True:
        try:
            await dp.start_polling(bot, handle_signals=False)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logging.warning("Polling interrupted (%s), reconnecting in 3s...", exc)
            await asyncio.sleep(3)


if __name__ == "__main__":
    asyncio.run(main())
