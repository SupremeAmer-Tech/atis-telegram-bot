import os
import asyncio
import secrets
import string
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher
from aiogram.filters import Command
from aiogram.types import Message
from supabase import create_client
from web3 import Web3

load_dotenv()

def require_env(name):
    val = os.environ.get(name)
    if not val:
        raise RuntimeError(f"Missing environment variable: {name}")
    return val

BOT_TOKEN = require_env("TELEGRAM_BOT_TOKEN")
ADMIN_TELEGRAM_ID = int(require_env("ADMIN_TELEGRAM_ID"))
SUPABASE_URL = require_env("SUPABASE_URL")
SUPABASE_SERVICE_KEY = require_env("SUPABASE_SERVICE_KEY")
TREASURY_ADDRESS = require_env("TREASURY_ADDRESS").lower()
BSC_RPC_URL = os.environ.get("BSC_RPC_URL", "https://bsc-dataseed.binance.org/")

USDT_CONTRACT = "0x55d398326f99059fF775485246999027B3197955"
ACTIVATION_PRICE = 120.00
MONTHLY_PRICE = 3.00
CONFIRMATIONS_REQUIRED = 15

w3 = Web3(Web3.HTTPProvider(BSC_RPC_URL))
sb = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

def generate_password(length=16):
    alphabet = string.ascii_letters + string.digits + "!@#$%^&*"
    return ''.join(secrets.choice(alphabet) for _ in range(length))

def get_unique_amount(base_price):
    res = sb.table("telegram_payments").select("expected_amount").eq("status", "pending").execute()
    used = {float(r["expected_amount"]) for r in res.data}
    for _ in range(99):
        suffix = round(secrets.randbelow(99) + 1) / 100.0
        amount = round(base_price + suffix, 2)
        if amount not in used:
            return amount
    raise Exception("Too many pending payments")

@dp.message(Command("start"))
async def cmd_start(message: Message):
    tid = message.from_user.id
    username = message.from_user.username or "unknown"
    res = sb.table("telegram_users").select("*").eq("telegram_id", tid).execute()
    if res.data:
        user = res.data[0]
        if user["status"] == "active":
            await message.answer("✅ You are already registered. Login to ATIS with your email and password.")
            return
        elif user["status"] == "awaiting_payment":
            await message.answer("⏳ You have a pending payment. Please complete it.")
            return

    sb.table("telegram_users").upsert({
        "telegram_id": tid, "username": username, "status": "awaiting_email"
    }).execute()
    await message.answer("👋 Welcome to ATIS Bot!\n\nPlease enter your email address:")

@dp.message(lambda m: m.text and "@" in m.text and "." in m.text)
async def handle_email(message: Message):
    tid = message.from_user.id
    email = message.text.strip().lower()
    if not (email.count("@") == 1 and "." in email.split("@")[1]):
        await message.answer("❌ Invalid email format. Please try again:")
        return

    res = sb.table("telegram_users").select("*").eq("telegram_id", tid).execute()
    if not res.data or res.data[0]["status"] != "awaiting_email":
        return

    amount = get_unique_amount(ACTIVATION_PRICE)
    sb.table("telegram_users").update({
        "email": email, "status": "awaiting_payment"
    }).eq("telegram_id", tid).execute()
    sb.table("telegram_payments").insert({
        "telegram_id": tid, "email": email, "plan": "activation",
        "expected_amount": amount, "status": "pending"
    }).execute()

    await message.answer(
        f"✅ Email saved: {email}\n\n"
        f"Send exactly:\n**{amount:.2f} USDT** (BEP-20 / BNB Smart Chain)\n\n"
        f"To:\n`{TREASURY_ADDRESS}`\n\n"
        f"⚠️ Exact amount required for automatic matching."
    )

async def main():
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
