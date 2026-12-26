import os
import asyncio
import secrets
import string
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher
from aiogram.filters import Command
from aiogram.types import Message
from aiogram.enums import ParseMode
from supabase import create_client
from web3 import Web3

# --- LOAD ENV ---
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

USDT_CONTRACT = "0x55d398326f99059fF775485246999027B3197955"  # BSC USDT (verify against Tether docs!)
USDT_DECIMALS = 18
ACTIVATION_PRICE = 120.00
MONTHLY_PRICE = 3.00
CONFIRMATIONS_REQUIRED = 15

# --- INIT ---
w3 = Web3(Web3.HTTPProvider(BSC_RPC_URL))
sb = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

ERC20_TRANSFER_TOPIC = w3.keccak(text="Transfer(address,address,uint256)").hex()

# --- HELPERS ---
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

def scan_recent_transfers(blocks_back=150):
    """Scan recent blocks for USDT transfers to our treasury address."""
    latest = w3.eth.block_number
    start = max(0, latest - blocks_back)

    treasury_topic = "0x" + TREASURY_ADDRESS[2:].rjust(64, "0")

    logs = w3.eth.get_logs({
        "fromBlock": start,
        "toBlock": latest,
        "address": Web3.to_checksum_address(USDT_CONTRACT),
        "topics": [ERC20_TRANSFER_TOPIC, None, treasury_topic]
    })

    results = []
    for log in logs:
        tx_hash = log["transactionHash"]
        if isinstance(tx_hash, bytes):
            tx_hash = "0x" + tx_hash.hex()
        elif not tx_hash.startswith("0x"):
            tx_hash = "0x" + tx_hash

        raw_amount = int(log["data"], 16)
        amount = raw_amount / (10 ** USDT_DECIMALS)
        block_num = log["blockNumber"]
        confirmations = latest - block_num
        if confirmations < CONFIRMATIONS_REQUIRED:
            continue

        results.append({
            "tx_hash": tx_hash,
            "amount": round(amount, 2),
            "block": block_num,
            "confirmations": confirmations
        })
    return results

async def create_account(telegram_id, email):
    temp_password = generate_password()
    try:
        auth_resp = sb.auth.admin.create_user({
            "email": email,
            "password": temp_password,
            "email_confirm": True
        })
        user_id = auth_resp.user.id if hasattr(auth_resp, "user") else auth_resp["id"]

        sb.table("allowed_emails").upsert({"email": email}).execute()

        expires = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
        sb.table("user_settings").upsert({
            "user_id": user_id,
            "email": email,
            "telegram_id": telegram_id,
            "subscription_expires_at": expires,
            "must_change_password": True,
            "account_mode": "demo",
            "broker_connected": False
        }, on_conflict="user_id").execute()

        sb.table("telegram_users").update({"status": "active"}).eq("telegram_id", telegram_id).execute()
        return True, temp_password
    except Exception as e:
        print(f"Account creation error: {e}", flush=True)
        return False, str(e)

# --- HANDLERS ---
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
            await message.answer("⏳ You have a pending payment. Please complete it or wait for confirmation.")
            return

    sb.table("telegram_users").upsert({
        "telegram_id": tid, "username": username, "status": "awaiting_email"
    }).execute()
    await message.answer("👋 Welcome to ATIS Bot!\n\nPlease enter your email address:")

@dp.message(Command("status"))
async def cmd_status(message: Message):
    tid = message.from_user.id
    res = sb.table("telegram_users").select("*").eq("telegram_id", tid).execute()
    if not res.data:
        await message.answer("❌ You are not registered. Send /start to begin.")
        return
    u = res.data[0]
    await message.answer(
        f"📋 Status: {u.get('status')}\nEmail: {u.get('email') or '-'}",
        parse_mode=ParseMode.HTML
    )

@dp.message(Command("renew"))
async def cmd_renew(message: Message):
    tid = message.from_user.id
    res = sb.table("telegram_users").select("*").eq("telegram_id", tid).execute()
    if not res.data or res.data[0]["status"] != "active":
        await message.answer("❌ Only active users can renew. Send /start first.")
        return
    email = res.data[0]["email"]
    amount = get_unique_amount(MONTHLY_PRICE)
    sb.table("telegram_payments").insert({
        "telegram_id": tid, "email": email, "plan": "monthly",
        "expected_amount": amount, "status": "pending"
    }).execute()
    await message.answer(
        f"🔄 Monthly Renewal\n\nSend exactly:\n<b>{amount:.2f} USDT</b> (BEP-20)\n\n"
        f"To:\n<code>{TREASURY_ADDRESS}</code>\n\n"
        f"⚠️ Exact amount required. Your subscription will extend 30 days after confirmation.",
        parse_mode=ParseMode.HTML
    )

@dp.message(lambda m: m.text and "@" in m.text and "." in m.text and not m.text.startswith("/"))
async def handle_email(message: Message):
    tid = message.from_user.id
    email = message.text.strip().lower()
    if not (email.count("@") == 1 and "." in email.split("@")[1]):
        await message.answer("❌ Invalid email format. Please try again:")
        return

    res = sb.table("telegram_users").select("*").eq("telegram_id", tid).execute()
    if not res.data or res.data[0]["status"] != "awaiting_email":
        return

    # Check if email already used in Auth
    try:
        auth_users = sb.auth.admin.list_users()
        if any(getattr(u, "email", None) == email for u in auth_users):
            await message.answer("❌ This email is already registered. Use another email.")
            return
    except Exception:
        pass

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
        f"Send exactly:\n<b>{amount:.2f} USDT</b> (BEP-20 / BNB Smart Chain)\n\n"
        f"To:\n<code>{TREASURY_ADDRESS}</code>\n\n"
        f"⚠️ Exact amount required for automatic matching.",
        parse_mode=ParseMode.HTML
    )

# --- ADMIN COMMANDS ---
@dp.message(Command("admin_pending"))
async def admin_pending(message: Message):
    if message.from_user.id != ADMIN_TELEGRAM_ID:
        return
    res = sb.table("telegram_payments").select("*").eq("status", "pending").execute()
    if not res.data:
        await message.answer("No pending payments.")
        return
    lines = ["Pending payments:"]
    for p in res.data:
        lines.append(f"• {p['plan']} | {p['expected_amount']} USDT | {p['email']} | TG {p['telegram_id']}")
    await message.answer("\n".join(lines))

@dp.message(Command("admin_users"))
async def admin_users(message: Message):
    if message.from_user.id != ADMIN_TELEGRAM_ID:
        return
    res = sb.table("telegram_users").select("*").execute()
    if not res.data:
        await message.answer("No users yet.")
        return
    lines = [f"Total: {len(res.data)}"]
    for u in res.data[:50]:
        lines.append(f"• {u['status']} | {u.get('email') or '-'} | TG {u['telegram_id']}")
    await message.answer("\n".join(lines))

# --- PAYMENT MONITOR ---
async def monitor_payments():
    print("Starting BSC payment monitor...", flush=True)
    while True:
        try:
            res = sb.table("telegram_payments").select("*").eq("status", "pending").execute()
            pending = res.data or []

            if pending:
                transfers = scan_recent_transfers(blocks_back=150)

                for payment in pending:
                    expected = float(payment["expected_amount"])
                    tid = payment["telegram_id"]
                    email = payment["email"]
                    plan = payment["plan"]

                    for tx in transfers:
                        if abs(tx["amount"] - expected) < 0.005:
                            dup = sb.table("telegram_payments").select("*").eq("tx_hash", tx["tx_hash"]).execute()
                            if dup.data:
                                continue

                            sb.table("telegram_payments").update({
                                "status": "confirmed",
                                "tx_hash": tx["tx_hash"],
                                "confirmed_at": datetime.now(timezone.utc).isoformat()
                            }).eq("id", payment["id"]).execute()

                            if plan == "activation":
                                ok, temp_pwd = await create_account(tid, email)
                                if ok:
                                    await bot.send_message(
                                        chat_id=tid,
                                        text=(
                                            f"🎉 Payment confirmed!\n\n"
                                            f"Email: <code>{email}</code>\n"
                                            f"Temporary password: <code>{temp_pwd}</code>\n\n"
                                            f"Login at your ATIS portal and <b>change your password</b> before connecting your broker."
                                        ),
                                        parse_mode=ParseMode.HTML
                                    )
                                else:
                                    await bot.send_message(tid, f"⚠️ Payment received but account creation failed: {temp_pwd}")
                            else:  # monthly renewal
                                # Extend subscription for existing user
                                u_res = sb.table("telegram_users").select("*").eq("telegram_id", tid).execute()
                                if u_res.data:
                                    user_email = u_res.data[0]["email"]
                                    s_res = sb.table("user_settings").select("*").eq("email", user_email).execute()
                                    if s_res.data:
                                        current = s_res.data[0].get("subscription_expires_at")
                                        base = datetime.fromisoformat(current.replace("Z", "+00:00")) if current else datetime.now(timezone.utc)
                                        new_exp = (base + timedelta(days=30)).isoformat()
                                        sb.table("user_settings").update({
                                            "subscription_expires_at": new_exp,
                                            "must_change_password": False
                                        }).eq("user_id", s_res.data[0]["user_id"]).execute()
                                await bot.send_message(tid, "✅ Monthly subscription extended for 30 days.")
                            break

            await asyncio.sleep(30)

        except Exception as e:
            print(f"Monitor error: {e}", flush=True)
            await asyncio.sleep(15)

async def main():
    print("=== STARTING ATIS TELEGRAM BOT ===", flush=True)
    asyncio.create_task(monitor_payments())
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
