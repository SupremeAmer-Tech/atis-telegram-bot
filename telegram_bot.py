import os
import time
import asyncio
import secrets
import string
import threading
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher
from aiogram.filters import Command
from aiogram.types import Message
from aiogram.enums import ParseMode
from supabase import create_client
from web3 import Web3

# --- ENV ---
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
BSC_RPC_URL = os.environ.get(
    "BSC_RPC_URL",
    "https://bsc-mainnet.nodereal.io/v1/64a9df0874fb4a93b9d0a3849de012d3"
)

# --- CONSTANTS ---
USDT_CONTRACT = "0x55d398326f99059fF775485246999027B3197955"
USDT_DECIMALS = 18
ACTIVATION_PRICE = 120.00
MONTHLY_PRICE = 3.00
TRIAL_DAYS = 2
MONTHLY_DAYS = 30
CONFIRMATIONS_REQUIRED = 15

w3 = Web3(Web3.HTTPProvider(BSC_RPC_URL))
sb = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
ERC20_TRANSFER_TOPIC = w3.keccak(text="Transfer(address,address,uint256)").hex()

# --- DUMMY WEB SERVER (Render Web Service) ---
class KeepAliveHandler(BaseHTTPRequestHandler):
    def _respond(self, code=200, body=b"ATIS Telegram Bot is running"):
        self.send_response(code)
        self.send_header("Content-type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._respond(200)

    def do_HEAD(self):
        self._respond(200, b"")

    def log_message(self, format, *args):
        pass

# --- HELPERS ---
def generate_password(length=16):
    alphabet = string.ascii_letters + string.digits + "!@#$%^&*"
    return ''.join(secrets.choice(alphabet) for _ in range(length))

def get_unique_amount(base_price):
    res = sb.table("telegram_payments").select("expected_amount").eq("status", "pending").execute()
    used = {float(r["expected_amount"]) for r in (res.data or [])}
    for _ in range(99):
        suffix = round(secrets.randbelow(99) + 1) / 100.0
        amount = round(base_price + suffix, 2)
        if amount not in used:
            return amount
    raise Exception("Too many pending payments")

def scan_recent_transfers(blocks_back=100):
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

async def create_account_immediately(telegram_id, email):
    temp_password = generate_password()
    try:
        auth_resp = sb.auth.admin.create_user({
            "email": email,
            "password": temp_password,
            "email_confirm": True
        })
        user_id = auth_resp.user.id if hasattr(auth_resp, "user") else auth_resp["id"]

        sb.table("allowed_emails").upsert({"email": email}).execute()

        expires = (datetime.now(timezone.utc) + timedelta(days=TRIAL_DAYS)).isoformat()
        sb.table("user_settings").upsert({
            "user_id": user_id,
            "email": email,
            "telegram_id": telegram_id,
            "subscription_expires_at": expires,
            "must_change_password": True,
            "account_mode": "demo",
            "broker_connected": False,
            "trial_used": True
        }, on_conflict="user_id").execute()

        sb.table("telegram_users").upsert({
            "telegram_id": telegram_id,
            "email": email,
            "status": "trial_active"
        }, on_conflict="telegram_id").execute()

        return True, temp_password, user_id
    except Exception as e:
        print(f"Account creation error: {e}", flush=True)
        return False, str(e), None

# --- HANDLERS ---
@dp.message(Command("start"))
async def cmd_start(message: Message):
    tid = message.from_user.id
    username = message.from_user.username or "unknown"
    res = sb.table("telegram_users").select("*").eq("telegram_id", tid).execute()
    if res.data:
        user = res.data[0]
        status = user.get("status")
        if status in ("trial_active", "active"):
            await message.answer("✅ You are already registered. Login to ATIS with your email and password.")
            return
        elif status == "pending_payment":
            await message.answer("⏳ You have a pending payment. Use /status to check.")
            return

    sb.table("telegram_users").upsert({
        "telegram_id": tid, "username": username, "status": "awaiting_email"
    }).execute()
    await message.answer("👋 Welcome to ATIS Bot!\n\nPlease enter your email address to create your account and start your 2-day free trial:")

@dp.message(Command("status"))
async def cmd_status(message: Message):
    tid = message.from_user.id
    res = sb.table("telegram_users").select("*").eq("telegram_id", tid).execute()
    if not res.data:
        await message.answer("❌ You are not registered. Send /start to begin.")
        return
    u = res.data[0]
    email = u.get("email")
    s_res = sb.table("user_settings").select("*").eq("email", email).execute() if email else None
    exp = None
    if s_res and s_res.data:
        exp = s_res.data[0].get("subscription_expires_at")
    exp_str = exp or "-"
    await message.answer(
        f"📋 Status: {u.get('status')}\nEmail: <code>{email or '-'}</code>\nExpires: <code>{exp_str}</code>",
        parse_mode=ParseMode.HTML
    )

@dp.message(Command("pay"))
async def cmd_pay(message: Message):
    tid = message.from_user.id
    res = sb.table("telegram_users").select("*").eq("telegram_id", tid).execute()
    if not res.data or not res.data[0].get("email"):
        await message.answer("❌ No account found. Send /start first.")
        return
    email = res.data[0]["email"]
    amount = get_unique_amount(ACTIVATION_PRICE)
    sb.table("telegram_payments").insert({
        "telegram_id": tid, "email": email, "plan": "activation",
        "expected_amount": amount, "status": "pending"
    }).execute()
    await message.answer(
        f"💰 Activation Bill\n\nSend exactly:\n<b>{amount:.2f} USDT</b> (BEP-20)\n\n"
        f"To:\n<code>{TREASURY_ADDRESS}</code>\n\n"
        f"⚠️ Exact amount required. Account will be activated for {MONTHLY_DAYS} days after confirmation.",
        parse_mode=ParseMode.HTML
    )

@dp.message(Command("renew"))
async def cmd_renew(message: Message):
    tid = message.from_user.id
    res = sb.table("telegram_users").select("*").eq("telegram_id", tid).execute()
    if not res.data or not res.data[0].get("email"):
        await message.answer("❌ No account found. Send /start first.")
        return
    email = res.data[0]["email"]
    amount = get_unique_amount(MONTHLY_PRICE)
    sb.table("telegram_payments").insert({
        "telegram_id": tid, "email": email, "plan": "monthly",
        "expected_amount": amount, "status": "pending"
    }).execute()
    await message.answer(
        f"🔄 Monthly Subscription\n\nSend exactly:\n<b>{amount:.2f} USDT</b> (BEP-20)\n\n"
        f"To:\n<code>{TREASURY_ADDRESS}</code>\n\n"
        f"⚠️ Exact amount required. Your subscription will extend {MONTHLY_DAYS} days after confirmation.",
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

    try:
        auth_users = sb.auth.admin.list_users()
        if any(getattr(u, "email", None) == email for u in auth_users):
            await message.answer("❌ This email is already registered. Use another email.")
            return
    except Exception:
        pass

    ok, temp_password, user_id = await create_account_immediately(tid, email)
    if not ok:
        await message.answer(f"❌ Failed to create account: {temp_password}")
        return

    await message.answer(
        f"✅ Account created!\n\n"
        f"Email: <code>{email}</code>\n"
        f"Temporary password: <code>{temp_password}</code>\n\n"
        f"Login at the ATIS portal, change your password, and connect your broker.\n\n"
        f"⏳ You have a <b>{TRIAL_DAYS}-day free trial</b>. After that, a <b>$120 USDT activation bill</b> is due via /pay.\n"
        f"Then monthly maintenance is $3 USDT via /renew.",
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

@dp.message(Command("admin_activate"))
async def admin_activate(message: Message):
    if message.from_user.id != ADMIN_TELEGRAM_ID:
        return
    parts = message.text.split()
    if len(parts) < 3:
        await message.answer("Usage: /admin_activate <telegram_id> <days>")
        return
    try:
        target_tid = int(parts[1])
        days = int(parts[2])
    except Exception:
        await message.answer("Invalid arguments.")
        return
    u_res = sb.table("telegram_users").select("*").eq("telegram_id", target_tid).execute()
    if not u_res.data or not u_res.data[0].get("email"):
        await message.answer("User or email not found.")
        return
    email = u_res.data[0]["email"]
    s_res = sb.table("user_settings").select("*").eq("email", email).execute()
    if not s_res.data:
        await message.answer("user_settings not found for email.")
        return
    user_id = s_res.data[0]["user_id"]
    new_exp = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
    sb.table("user_settings").update({
        "subscription_expires_at": new_exp
    }).eq("user_id", user_id).execute()
    await message.answer(f"✅ Activated {email} for {days} day(s) until {new_exp}.")

# --- PAYMENT MONITOR ---
async def monitor_payments():
    print("Starting BSC payment monitor...", flush=True)
    while True:
        try:
            res = sb.table("telegram_payments").select("*").eq("status", "pending").execute()
            pending = res.data or []
            if pending:
                transfers = scan_recent_transfers(blocks_back=100)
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

                            s_res = sb.table("user_settings").select("*").eq("email", email).execute()
                            if s_res.data:
                                user_row = s_res.data[0]
                                user_id = user_row["user_id"]
                                current = user_row.get("subscription_expires_at")
                                base = datetime.fromisoformat(str(current).replace("Z", "+00:00")) if current else datetime.now(timezone.utc)
                                new_exp = (base + timedelta(days=MONTHLY_DAYS)).isoformat()
                                sb.table("user_settings").update({
                                    "subscription_expires_at": new_exp
                                }).eq("user_id", user_id).execute()
                                sb.table("telegram_users").update({
                                    "status": "active"
                                }).eq("telegram_id", tid).execute()
                                await bot.send_message(
                                    chat_id=tid,
                                    text=f"✅ Payment confirmed ({plan}). Subscription extended to {new_exp}.",
                                    parse_mode=ParseMode.HTML
                                )
                            break
            await asyncio.sleep(30)
        except Exception as e:
            print(f"Monitor error: {e}", flush=True)
            await asyncio.sleep(15)

# --- REMINDERS ---
async def remind_expiring():
    print("Starting expiry reminder loop...", flush=True)
    while True:
        try:
            now = datetime.now(timezone.utc)
            soon = now + timedelta(hours=12)
            res = sb.table("user_settings").select("*").execute()
            for u in (res.data or []):
                exp = u.get("subscription_expires_at")
                tg = u.get("telegram_id")
                if exp and tg:
                    exp_dt = datetime.fromisoformat(str(exp).replace("Z", "+00:00"))
                    if now < exp_dt <= soon:
                        await bot.send_message(
                            tg,
                            "⏰ Your ATIS trial/subscription expires in less than 12 hours.\n"
                            "Use /pay for the $120 activation bill or /renew for the $3 monthly subscription to avoid suspension."
                        )
                    elif exp_dt < now:
                        await bot.send_message(
                            tg,
                            "⛔ Your ATIS trading is suspended (subscription expired).\n"
                            "Use /pay or /renew to reactivate your account."
                        )
            await asyncio.sleep(3600)
        except Exception as e:
            print(f"Reminder error: {e}", flush=True)
            await asyncio.sleep(300)

# --- BACKGROUND BOT ---
def run_bot_background():
    async def runner():
        asyncio.create_task(monitor_payments())
        asyncio.create_task(remind_expiring())
        await dp.start_polling(bot)
    asyncio.run(runner())

if __name__ == "__main__":
    print("=== STARTING ATIS TELEGRAM BOT (IMMEDIATE TRIAL + REMINDERS) ===", flush=True)
    threading.Thread(target=run_bot_background, daemon=True).start()
    port = int(os.environ.get("PORT", 10000))
    server = ThreadingHTTPServer(("0.0.0.0", port), KeepAliveHandler)
    print(f"Web server listening on 0.0.0.0:{port}", flush=True)
    server.serve_forever()
