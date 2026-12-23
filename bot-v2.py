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
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is required. Set it in your hosting environment.")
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
