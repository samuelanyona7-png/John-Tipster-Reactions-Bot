import os
import io
import re
import csv
import zipfile
import json
import time
import base64
import asyncio
import secrets
import sqlite3
import logging
import hmac
import hashlib
from PIL import Image, ImageDraw, ImageFont
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from contextlib import asynccontextmanager, contextmanager
from html import escape as html_escape
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

import httpx
from fastapi import FastAPI, Request, HTTPException, Query
from fastapi.responses import HTMLResponse, PlainTextResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from database_backup import create_database_backup, latest_database_backup
from vip_flexible import flexible_vip_duration, format_vip_duration, validate_flexible_vip_amount
from vip_kickoff import parse_match_kickoff

try:
    import psycopg2
    import psycopg2.extras
    import psycopg2.pool
except ImportError:
    psycopg2 = None

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("prime-tips-empire")

PROJECT_NAME = "PRIME TIPS EMPIRE"
BRAND_TAG = "@isla_olivia0"
DEFAULT_WEBSITE_URL = "https://primetips.online"
DEFAULT_MPESA_TILL = "6076817"
DEFAULT_AIRTEL_NUMBER = "+254754490056"


def env_str(name, default=""):
    return (os.getenv(name) or default).strip()


BOT_TOKEN = env_str("TELEGRAM_BOT_TOKEN")
ADMIN_USER_ID = env_str("ADMIN_USER_ID")
ADMIN_DASHBOARD_PASSWORD = env_str("ADMIN_DASHBOARD_PASSWORD")
CHANNEL_ID = env_str("CHANNEL_ID")
VIP_CHANNEL_ID = env_str("VIP_CHANNEL_ID")
MAIN_CHANNEL_URL = env_str("MAIN_CHANNEL_URL", "https://t.me/+zqdXCEU7Q6YxZDc0")
WEBHOOK_SECRET = env_str("WEBHOOK_SECRET")
FIREBASE_PROJECT_ID = env_str("FIREBASE_PROJECT_ID", "time-711de")
RESEND_API_KEY = env_str("RESEND_API_KEY")
RESEND_FROM_EMAIL = env_str("RESEND_FROM_EMAIL")

PAYHERO_AUTH_TOKEN = env_str("PAYHERO_AUTH_TOKEN")
PAYHERO_API_USERNAME = env_str("PAYHERO_API_USERNAME")
PAYHERO_API_PASSWORD = env_str("PAYHERO_API_PASSWORD")
PAYHERO_CHANNEL_ID = env_str("PAYHERO_CHANNEL_ID")
PAYHERO_CREDENTIAL_ID = env_str("PAYHERO_CREDENTIAL_ID")
PAYHERO_CALLBACK_URL = env_str("PAYHERO_CALLBACK_URL")

CRYPTAPI_CALLBACK_BASE_URL = env_str("CRYPTAPI_CALLBACK_BASE_URL")
CRYPTAPI_CONFIRMATIONS = env_str("CRYPTAPI_CONFIRMATIONS", "1")
CRYPTAPI_VERIFY_FILE_NAME = env_str("CRYPTAPI_VERIFY_FILE_NAME")
CRYPTAPI_VERIFY_FILE_CONTENT = env_str("CRYPTAPI_VERIFY_FILE_CONTENT")
CRYPTAPI_WALLETS_JSON = env_str("CRYPTAPI_WALLETS_JSON")

EXCHANGE_RATE_API_KEY = env_str("EXCHANGE_RATE_API_KEY")
AI_API_KEY = env_str("OPENAI_API_KEY")  # OpenAI is the only AI provider
AI_MODEL = env_str("AI_MODEL", "gpt-6-luna")
AI_DAILY_LIMIT = max(1, min(500, int(env_str("AI_DAILY_LIMIT", "500") or "500")))
# Admin AI has no application-level daily request cap; provider billing/rate limits still apply.

PUBLIC_URL = env_str("RENDER_EXTERNAL_URL") or env_str("PUBLIC_URL")
if PUBLIC_URL and not PUBLIC_URL.startswith(("http://", "https://")):
    PUBLIC_URL = "https://" + PUBLIC_URL

WEBSITE_URL_ENV = env_str("WEBSITE_URL", DEFAULT_WEBSITE_URL)
DATABASE_URL = env_str("DATABASE_URL")
DB_PATH = env_str("DB_PATH", "john_tipster.db")
DB_BACKUP_DIR = env_str("DB_BACKUP_DIR", "backups")
DB_BACKUP_INTERVAL_HOURS = 24
DB_BACKUP_RETENTION_DAYS = 7
CORS_ORIGINS_RAW = env_str("CORS_ORIGINS", "https://primetips.site,https://www.primetips.site,https://primetips.online,https://www.primetips.online")

if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = "postgresql://" + DATABASE_URL[len("postgres://"):]

USE_POSTGRES = bool(DATABASE_URL)
PAYHERO_URL = "https://backend.payhero.co.ke/api/v2"
CRYPTAPI_URL = "https://api.cryptapi.io"
STK_COOLDOWN_SECONDS = 45
FX_CACHE_HOURS = 6
CRYPTAPI_CACHE_MINUTES = 30
REACTION_EMOJIS = ["🔥", "❤️", "💯", "🙏", "👍", "😍"]
BUTTON_STYLES = ["primary", "success", "danger"]
LOCAL_COUNTRIES = {"KE", "TZ", "UG", "ZM"}

bot_username = None
telegram_queue_wakeup = asyncio.Event()
http_client: httpx.AsyncClient | None = None
_pg_pool = None
_settings_cache = {}
_settings_loaded = False
_worker_tasks = {}
_worker_factories = {}
_worker_failure_notified_at = {}
_backup_health = {
    "state": "starting",
    "last_success": None,
    "last_error": None,
}
_fx_cache = {"KES": 1.0}
_fx_cache_ts = 0.0
_cryptapi_catalog_cache = {"fetched_at": None, "coins": {}, "networks": {}}
# In-memory coalescing for automatic album reaction panels. The webhook/update
# queue can process each channel_post separately; a short delayed task lets all
# items in one Telegram media group arrive before posting the panel.
_album_reaction_tasks = {}

# Main-channel football header state. Fixture data is cached separately from the
# five-minute clock refresh to reduce repeated web-search calls.
FOOTBALL_TIMEZONE = "Africa/Nairobi"
VIP_KICKOFF_REMINDER_LEAD = timedelta(minutes=30)
ALBUM_REACTION_QUIET_SECONDS = 0.8
FOOTBALL_FEED_REFRESH_SECONDS = 900  # 15 minutes; suitable for a low-quota API plan
PINNED_HEADER_MAX_EVENTS = 8
FOOTBALL_LEAGUE_PRIORITY = {
    2: 100,   # UEFA Champions League
    1: 95,   # FIFA World Cup
    6: 90,   # Africa Cup of Nations
    12: 88,  # CAF Champions League
    20: 86,  # CAF Confederation Cup
    39: 85,  # Premier League
    140: 82, # La Liga
    135: 80, # Serie A
    78: 78,  # Bundesliga
}
FOOTBALL_LIVE_STATUSES = {"1H", "HT", "2H", "ET", "BT", "P", "LIVE"}
_football_fixture_cache = {"fetched_at": 0.0, "fixtures": [], "error": ""}
_football_feed_alerted = False

COUNTRIES = {
    "KE": {"flag": "🇰🇪", "name": "Kenya", "currency": "KES", "tz": "Africa/Nairobi", "methods": ["mpesa", "mpesa_till", "airtel"], "how": f"1️⃣ <b>M-Pesa STK Push (PayHero)</b>\n2️⃣ <b>Manual Till: <code>{DEFAULT_MPESA_TILL}</code></b>\n3️⃣ <b>Airtel Money: <code>{DEFAULT_AIRTEL_NUMBER}</code></b>"},
    "TZ": {"flag": "🇹🇿", "name": "Tanzania", "currency": "TZS", "tz": "Africa/Dar_es_Salaam", "methods": ["airtel", "mpesa_tz", "tigo"], "how": f"1️⃣ <b>Airtel Money: <code>{DEFAULT_AIRTEL_NUMBER}</code></b> (or {BRAND_TAG} for M-Pesa TZ / Mixx)\n2️⃣ Send screenshot/PDF receipt here."},
    "UG": {"flag": "🇺🇬", "name": "Uganda", "currency": "UGX", "tz": "Africa/Kampala", "methods": ["airtel", "mtn"], "how": f"1️⃣ <b>Airtel Money: <code>{DEFAULT_AIRTEL_NUMBER}</code></b> (or {BRAND_TAG} for MTN MoMo)\n2️⃣ Send screenshot/PDF receipt here."},
    "ZM": {"flag": "🇿🇲", "name": "Zambia", "currency": "ZMW", "tz": "Africa/Lusaka", "methods": ["airtel", "mtn"], "how": f"1️⃣ <b>Airtel Money: <code>{DEFAULT_AIRTEL_NUMBER}</code></b> (or {BRAND_TAG} for MTN MoMo)\n2️⃣ Send screenshot/PDF receipt here."},
    "INTL": {"flag": "🌍", "name": "International (Global)", "currency": "USD", "tz": "UTC", "methods": ["crypto", "intl_transfer"], "how": f"1️⃣ <b>Crypto (CryptAPI — 100+ Coins)</b>\n2️⃣ <b>Card / PayPal / Transfer</b> via {BRAND_TAG}."},
    "US": {"flag": "🇺🇸", "name": "United States", "currency": "USD", "tz": "America/New_York", "methods": ["crypto", "intl_transfer"], "how": f"1️⃣ <b>Crypto (CryptAPI)</b>\n2️⃣ Card / PayPal via {BRAND_TAG}."},
    "GB": {"flag": "🇬🇧", "name": "United Kingdom", "currency": "GBP", "tz": "Europe/London", "methods": ["crypto", "intl_transfer"], "how": f"1️⃣ <b>Crypto (CryptAPI)</b>\n2️⃣ UK Bank / PayPal via {BRAND_TAG}."},
    "EU": {"flag": "🇪🇺", "name": "Europe (Eurozone)", "currency": "EUR", "tz": "Europe/Berlin", "methods": ["crypto", "intl_transfer"], "how": f"1️⃣ <b>Crypto (CryptAPI)</b>\n2️⃣ SEPA / PayPal via {BRAND_TAG}."},
    "NG": {"flag": "🇳🇬", "name": "Nigeria", "currency": "NGN", "tz": "Africa/Lagos", "methods": ["crypto", "ng_bank"], "how": f"1️⃣ <b>Crypto (CryptAPI)</b>\n2️⃣ Nigeria Bank / OPay via {BRAND_TAG}."},
    "GH": {"flag": "🇬🇭", "name": "Ghana", "currency": "GHS", "tz": "Africa/Accra", "methods": ["crypto", "intl_transfer"], "how": f"1️⃣ <b>Crypto (CryptAPI)</b>\n2️⃣ International transfer via {BRAND_TAG}."},
    "ZA": {"flag": "🇿🇦", "name": "South Africa", "currency": "ZAR", "tz": "Africa/Johannesburg", "methods": ["crypto", "za_eft"], "how": f"1️⃣ <b>Crypto (CryptAPI)</b>\n2️⃣ Instant EFT via {BRAND_TAG}."},
    "IN": {"flag": "🇮🇳", "name": "India", "currency": "INR", "tz": "Asia/Kolkata", "methods": ["crypto", "intl_transfer"], "how": f"1️⃣ <b>Crypto (CryptAPI)</b>\n2️⃣ UPI / Transfer via {BRAND_TAG}."},
    "CA": {"flag": "🇨🇦", "name": "Canada", "currency": "CAD", "tz": "America/Toronto", "methods": ["crypto", "intl_transfer"], "how": f"1️⃣ <b>Crypto (CryptAPI)</b>\n2️⃣ Interac / PayPal via {BRAND_TAG}."},
    "AU": {"flag": "🇦🇺", "name": "Australia", "currency": "AUD", "tz": "Australia/Sydney", "methods": ["crypto", "intl_transfer"], "how": f"1️⃣ <b>Crypto (CryptAPI)</b>\n2️⃣ PayID / PayPal via {BRAND_TAG}."},
}

CURRENCIES = {
    "KES": {"symbol": "KES ", "decimals": 0}, "TZS": {"symbol": "TZS ", "decimals": 0}, "UGX": {"symbol": "UGX ", "decimals": 0},
    "ZMW": {"symbol": "ZMW ", "decimals": 2}, "NGN": {"symbol": "₦", "decimals": 0}, "GHS": {"symbol": "GHS ", "decimals": 2},
    "ZAR": {"symbol": "R", "decimals": 2}, "USD": {"symbol": "$", "decimals": 2}, "GBP": {"symbol": "£", "decimals": 2},
    "EUR": {"symbol": "€", "decimals": 2}, "INR": {"symbol": "₹", "decimals": 0}, "CAD": {"symbol": "CA$", "decimals": 2}, "AUD": {"symbol": "AU$", "decimals": 2},
}
EUROZONE_ISO = {"AT", "BE", "CY", "EE", "FI", "FR", "DE", "GR", "IE", "IT", "LV", "LT", "LU", "MT", "NL", "PT", "SK", "SI", "ES", "HR"}
METHOD_LABELS = {
    "mpesa": ("📲 M-Pesa STK Push (PayHero)", "success"),
    "mpesa_till": (f"🏪 Manual M-Pesa Till ({DEFAULT_MPESA_TILL})", "primary"),
    "airtel": (f"🔴 Airtel Money ({DEFAULT_AIRTEL_NUMBER})", "danger"),
    "crypto": ("🪙 Crypto (CryptAPI — 100+ Coins)", "success"),
    "mtn": ("🟡 MTN Mobile Money", "primary"), "mpesa_tz": ("🇹🇿 Vodacom M-Pesa TZ", "primary"),
    "tigo": ("🔵 Mixx / Tigo Pesa", "primary"), "ng_bank": ("🇳🇬 Bank / OPay / PalmPay", "primary"),
    "za_eft": ("🇿🇦 Instant EFT / Capitec", "primary"), "intl_transfer": ("💲 Card / PayPal / Bank Transfer", "primary"),
}
ACCUM_CATEGORIES = ["3-5 Odds", "5-10 Odds", "10-15 Odds", "15-20 Odds", "20+ Odds"]
CRYPTO_WALLET_GROUPS = [
    ("evm", "EVM (ETH/ERC20/BEP20/Polygon/Arbitrum/Base/AVAX)"), ("tron", "TRON & TRC20"),
    ("sol", "Solana & SPL"), ("ton", "TON & Jettons"), ("btc", "Bitcoin"),
    ("ltc", "Litecoin"), ("bch", "Bitcoin Cash"), ("doge", "Dogecoin"), ("zec", "Zcash"),
]
CRYPTO_NETWORK_LABELS = {
    "coins": "🪙 Native Coins", "trc20": "🔴 Tron (TRC-20)", "bep20": "🟡 BNB Chain (BEP-20)",
    "erc20": "🔷 Ethereum (ERC-20)", "polygon": "🟣 Polygon", "sol": "🧬 Solana", "ton": "💎 TON",
    "arbitrum": "🔵 Arbitrum", "optimism": "🔺 Optimism", "base": "🟦 Base",
    "avax-c": "❄️ Avalanche-C", "linea": "📏 Linea", "monad": "🟪 Monad", "berachain": "🐻 Berachain",
}
POPULAR_CRYPTO_TICKERS = [
    "trc20/usdt", "bep20/usdt", "sol/usdt", "ton/usdt", "polygon/usdt", "erc20/usdt",
    "trc20/usdc", "bep20/usdc", "sol/usdc", "base/usdc", "btc", "eth", "ltc", "trx", "sol/sol", "ton/ton", "doge", "bch",
]


def check_settings():
    req = {"TELEGRAM_BOT_TOKEN": BOT_TOKEN, "ADMIN_USER_ID": ADMIN_USER_ID, "CHANNEL_ID": CHANNEL_ID, "VIP_CHANNEL_ID": VIP_CHANNEL_ID, "WEBHOOK_SECRET": WEBHOOK_SECRET, "PAYHERO_CHANNEL_ID": PAYHERO_CHANNEL_ID, "PUBLIC_URL": PUBLIC_URL}
    if not PAYHERO_AUTH_TOKEN and not (PAYHERO_API_USERNAME and PAYHERO_API_PASSWORD):
        req["PAYHERO_AUTH_TOKEN"] = ""
    missing = [k for k, v in req.items() if not v]
    if missing:
        raise RuntimeError("Missing env vars: " + ", ".join(missing))
    if not ADMIN_USER_ID.isdigit() or not PAYHERO_CHANNEL_ID.isdigit():
        raise RuntimeError("ADMIN_USER_ID and PAYHERO_CHANNEL_ID must be numeric")
    if not DATABASE_URL:
        raise RuntimeError(
            "DATABASE_URL is required. Configure a hosted PostgreSQL database; "
            "local SQLite storage is disabled so bot data is not lost on redeploy/restart."
        )
    if psycopg2 is None:
        raise RuntimeError("Add psycopg2-binary to requirements.txt")


def utcnow():
    return datetime.now(timezone.utc)


def parse_utc(dt_or_iso):
    dt = datetime.fromisoformat(dt_or_iso) if isinstance(dt_or_iso, str) else dt_or_iso
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def format_local_time(dt_or_iso, tz_name="UTC"):
    try:
        tz = ZoneInfo(tz_name or "UTC")
    except ZoneInfoNotFoundError:
        tz = timezone.utc
    return parse_utc(dt_or_iso).astimezone(tz).strftime("%d %b %Y, %I:%M %p ") + (tz_name.split("/")[-1] if tz_name != "UTC" else "UTC")


async def get_http():
    global http_client
    if http_client is None or http_client.is_closed:
        http_client = httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=8.0), limits=httpx.Limits(max_connections=60, max_keepalive_connections=20))
    return http_client


def is_admin(user_id):
    return bool(ADMIN_USER_ID) and ADMIN_USER_ID.isdigit() and str(user_id) == str(ADMIN_USER_ID)


def is_admin_private_chat(user_id, chat_id, chat_type="private"):
    return is_admin(user_id) and chat_type == "private" and str(chat_id) == str(ADMIN_USER_ID)


def get_pg_pool():
    global _pg_pool
    if _pg_pool is None and USE_POSTGRES:
        _pg_pool = psycopg2.pool.ThreadedConnectionPool(1, 8, DATABASE_URL, connect_timeout=5)
    return _pg_pool


class DBConn:
    def __init__(self, raw_con):
        self.raw = raw_con

    def execute(self, sql, params=()):
        adapted = sql.replace("?", "%s") if USE_POSTGRES else sql
        if USE_POSTGRES:
            cur = self.raw.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cur.execute(adapted, params)
            return cur
        return self.raw.execute(adapted, params)


def insert_returning_id(db, sql, params):
    if USE_POSTGRES:
        return int(db.execute(sql + " RETURNING id", params).fetchone()["id"])
    return int(db.execute(sql, params).lastrowid)


@contextmanager
def connect_db():
    if USE_POSTGRES:
        pool = get_pg_pool()
        raw = pool.getconn()
        broken = False
        try:
            if raw.closed:
                pool.putconn(raw, close=True)
                raw = pool.getconn()
            else:
                with raw.cursor() as c:
                    c.execute("SELECT 1")
        except Exception:
            log.warning("Discarding an unhealthy PostgreSQL connection and retrying", exc_info=True)
            try:
                pool.putconn(raw, close=True)
            except Exception:
                log.exception("Could not discard an unhealthy PostgreSQL connection")
            raw = pool.getconn()
        db = DBConn(raw)
        try:
            yield db
            raw.commit()
        except Exception as exc:
            broken = isinstance(exc, (psycopg2.OperationalError, psycopg2.InterfaceError))
            try:
                if not raw.closed:
                    raw.rollback()
            except Exception:
                broken = True
            raise
        finally:
            try:
                pool.putconn(raw, close=broken or bool(raw.closed))
            except Exception:
                try:
                    raw.close()
                except Exception:
                    pass
    else:
        raw = sqlite3.connect(DB_PATH, timeout=30)
        raw.row_factory = sqlite3.Row
        raw.execute("PRAGMA journal_mode=WAL")
        raw.execute("PRAGMA synchronous=NORMAL")
        db = DBConn(raw)
        try:
            yield db
            raw.commit()
        except Exception:
            raw.rollback()
            raise
        finally:
            raw.close()


def ensure_column(db, table, column, definition):
    if USE_POSTGRES:
        db.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {definition}")
    else:
        if column not in [r["name"] for r in db.execute(f"PRAGMA table_info({table})").fetchall()]:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def reload_settings_cache():
    global _settings_cache, _settings_loaded
    with connect_db() as db:
        _settings_cache = {r["key"]: r["value"] for r in db.execute("SELECT key, value FROM app_settings").fetchall()}
    _settings_loaded = True


def init_db():
    pk = "SERIAL PRIMARY KEY" if USE_POSTGRES else "INTEGER PRIMARY KEY AUTOINCREMENT"
    with connect_db() as db:
        if USE_POSTGRES:
            db.execute("SET lock_timeout = '3000ms'")
            db.execute("SET statement_timeout = '10000ms'")
        db.execute("CREATE TABLE IF NOT EXISTS users (user_id BIGINT PRIMARY KEY, username TEXT, first_name TEXT, country TEXT NOT NULL DEFAULT '', country_confirmed INTEGER NOT NULL DEFAULT 0, currency TEXT NOT NULL DEFAULT 'USD', timezone_name TEXT NOT NULL DEFAULT 'UTC', referred_by BIGINT, referral_rewarded INTEGER NOT NULL DEFAULT 0, is_blocked INTEGER NOT NULL DEFAULT 0, notify_free INTEGER NOT NULL DEFAULT 1, notify_vip INTEGER NOT NULL DEFAULT 1, notify_news INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS plans (name TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', price INTEGER NOT NULL, days INTEGER NOT NULL, benefits TEXT NOT NULL DEFAULT '', is_lifetime INTEGER NOT NULL DEFAULT 0)")
        db.execute("CREATE TABLE IF NOT EXISTS intl_plans (name TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', price_usd DOUBLE PRECISION NOT NULL, days INTEGER NOT NULL, benefits TEXT NOT NULL DEFAULT '', is_lifetime INTEGER NOT NULL DEFAULT 0, is_active INTEGER NOT NULL DEFAULT 1)")
        # Non-destructive sessions migration: never drop a live table or its rows.
        # Older deployments may contain an additional legacy `plan` column; keep it.
        db.execute("CREATE TABLE IF NOT EXISTS sessions (user_id BIGINT PRIMARY KEY, state TEXT NOT NULL DEFAULT '', payload TEXT NOT NULL DEFAULT '{}')")
        ensure_column(db, "sessions", "state", "TEXT NOT NULL DEFAULT ''")
        ensure_column(db, "sessions", "payload", "TEXT NOT NULL DEFAULT '{}'")
        db.execute("CREATE TABLE IF NOT EXISTS orders (external_ref TEXT PRIMARY KEY, user_id BIGINT NOT NULL, plan TEXT NOT NULL, amount INTEGER NOT NULL, amount_usd DOUBLE PRECISION NOT NULL DEFAULT 0, market_scope TEXT NOT NULL DEFAULT 'LOCAL', currency TEXT NOT NULL DEFAULT 'KES', local_amount TEXT NOT NULL DEFAULT '', phone TEXT NOT NULL, provider TEXT NOT NULL DEFAULT 'mpesa', status TEXT NOT NULL, payhero_reference TEXT, checkout_id TEXT, mpesa_receipt TEXT, proof_file_id TEXT, proof_type TEXT NOT NULL DEFAULT 'photo', crypto_ticker TEXT, crypto_address_in TEXT, crypto_amount TEXT, crypto_txid TEXT, crypto_uuid TEXT, callback_nonce TEXT, created_at TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS subscriptions (user_id BIGINT PRIMARY KEY, plan TEXT NOT NULL, expires_at TEXT NOT NULL, status TEXT NOT NULL, is_lifetime INTEGER NOT NULL DEFAULT 0, reminded INTEGER NOT NULL DEFAULT 0)")
        db.execute("CREATE TABLE IF NOT EXISTS customer_wallets (user_id BIGINT PRIMARY KEY, balance_kes BIGINT NOT NULL DEFAULT 0, updated_at TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS wallet_transactions (id %s, user_id BIGINT NOT NULL, tx_ref TEXT NOT NULL UNIQUE, tx_type TEXT NOT NULL, amount_kes BIGINT NOT NULL, balance_after BIGINT NOT NULL, status TEXT NOT NULL DEFAULT 'COMPLETED', description TEXT NOT NULL DEFAULT '', provider_ref TEXT, created_at TEXT NOT NULL)" % pk)
        db.execute("CREATE INDEX IF NOT EXISTS idx_wallet_transactions_user_created ON wallet_transactions(user_id, created_at)")
        db.execute(f"CREATE TABLE IF NOT EXISTS matches (id {pk}, tier TEXT NOT NULL, match_name TEXT NOT NULL, market TEXT NOT NULL DEFAULT '1X2', tip TEXT NOT NULL, odds TEXT NOT NULL, match_date TEXT NOT NULL, kickoff_time TEXT NOT NULL, publish_status TEXT NOT NULL DEFAULT 'QUEUED', result TEXT NOT NULL DEFAULT 'PENDING', scheduled_for TEXT, channel_msg_id BIGINT, created_at TEXT NOT NULL)")
        db.execute(
            "CREATE TABLE IF NOT EXISTS vip_kickoff_reminders ("
            "user_id BIGINT NOT NULL, match_id BIGINT NOT NULL, kickoff_at TEXT NOT NULL, "
            "reminder_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'SCHEDULED', "
            "attempts INTEGER NOT NULL DEFAULT 0, claimed_at TEXT, sent_at TEXT, "
            "last_error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, "
            "PRIMARY KEY(user_id, match_id))"
        )
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_vip_kickoff_reminders_due "
            "ON vip_kickoff_reminders(status, reminder_at)"
        )
        # Additive prediction-analysis fields; existing Telegram match rows are preserved.
        ensure_column(db, "matches", "competition", "TEXT NOT NULL DEFAULT ''")
        ensure_column(db, "matches", "confidence", "TEXT NOT NULL DEFAULT ''")
        ensure_column(db, "matches", "probability", "DOUBLE PRECISION")
        ensure_column(db, "matches", "analysis", "TEXT NOT NULL DEFAULT ''")
        ensure_column(db, "matches", "reasoning", "TEXT NOT NULL DEFAULT ''")
        ensure_column(db, "matches", "home_team", "TEXT NOT NULL DEFAULT ''")
        ensure_column(db, "matches", "away_team", "TEXT NOT NULL DEFAULT ''")
        ensure_column(db, "matches", "predicted_score", "TEXT NOT NULL DEFAULT ''")
        ensure_column(db, "matches", "source_fixture_id", "TEXT NOT NULL DEFAULT ''")
        db.execute(f"CREATE TABLE IF NOT EXISTS accumulators (id {pk}, category TEXT NOT NULL, selections_json TEXT NOT NULL, total_odds TEXT NOT NULL, risk_note TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'PENDING_ADMIN', created_by BIGINT NOT NULL, channel_msg_id BIGINT, created_at TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS post_reactions (channel_msg_id BIGINT NOT NULL, user_id BIGINT NOT NULL, emoji TEXT NOT NULL, PRIMARY KEY (channel_msg_id, user_id, emoji))")
        db.execute("CREATE TABLE IF NOT EXISTS post_reaction_baselines (channel_msg_id BIGINT NOT NULL, emoji TEXT NOT NULL, baseline_count INTEGER NOT NULL, PRIMARY KEY (channel_msg_id, emoji))")
        db.execute("CREATE TABLE IF NOT EXISTS exchange_rates (currency TEXT PRIMARY KEY, rate_from_kes DOUBLE PRECISION NOT NULL, updated_at TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS country_prices (country_code TEXT NOT NULL, offer_type TEXT NOT NULL, offer_key TEXT NOT NULL, amount DOUBLE PRECISION NOT NULL, currency TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(country_code, offer_type, offer_key))")
        db.execute(f"CREATE TABLE IF NOT EXISTS custom_buttons (id {pk}, label TEXT NOT NULL, url TEXT NOT NULL DEFAULT '', button_type TEXT NOT NULL DEFAULT 'TICKET', price INTEGER NOT NULL DEFAULT 0, intl_price_usd DOUBLE PRECISION NOT NULL DEFAULT 0, days INTEGER NOT NULL DEFAULT 1, description TEXT NOT NULL DEFAULT '', style TEXT NOT NULL DEFAULT 'primary', is_active INTEGER NOT NULL DEFAULT 1)")
        db.execute(f"CREATE TABLE IF NOT EXISTS ticket_media (id {pk}, offer_key TEXT NOT NULL, file_id TEXT NOT NULL, media_type TEXT NOT NULL DEFAULT 'photo', caption TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS channel_posts (channel_msg_id BIGINT PRIMARY KEY, button_ids TEXT NOT NULL DEFAULT '[]', include_reactions INTEGER NOT NULL DEFAULT 1, include_footer INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, channel_id TEXT NOT NULL DEFAULT '')")
        ensure_column(db, "channel_posts", "channel_id", "TEXT NOT NULL DEFAULT ''")
        db.execute("CREATE TABLE IF NOT EXISTS post_activity_counters (channel_msg_id BIGINT PRIMARY KEY, activity_count INTEGER NOT NULL DEFAULT 0)")
        db.execute("CREATE TABLE IF NOT EXISTS post_reaction_activity (channel_msg_id BIGINT PRIMARY KEY, activity_count INTEGER NOT NULL DEFAULT 0)")
        # Non-destructive tracking for direct-channel album deduplication and keyboard retries.
        db.execute("CREATE TABLE IF NOT EXISTS channel_media_groups (media_group_id TEXT PRIMARY KEY, first_message_id BIGINT NOT NULL, channel_id TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS reaction_panel_messages (channel_msg_id BIGINT PRIMARY KEY, panel_message_id BIGINT NOT NULL, channel_id TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS reaction_keyboard_jobs (channel_msg_id BIGINT PRIMARY KEY, channel_id TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)")
        # Permanent per-message exclusion guard: sticker messages must never receive
        # reaction keyboards or synthetic activity, including through delayed retries.
        db.execute("CREATE TABLE IF NOT EXISTS reaction_exclusions (channel_msg_id BIGINT PRIMARY KEY, reason TEXT NOT NULL DEFAULT 'sticker', created_at TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        # Independent browser customers; these tables never reuse Telegram user IDs.
        db.execute("CREATE TABLE IF NOT EXISTS web_users (id %s, email TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL, created_at TEXT NOT NULL)" % pk)
        ensure_column(db, "web_users", "telegram_user_id", "BIGINT")
        ensure_column(db, "web_users", "firebase_uid", "TEXT")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_web_users_firebase_uid ON web_users(firebase_uid) WHERE firebase_uid IS NOT NULL")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_web_users_telegram_user ON web_users(telegram_user_id) WHERE telegram_user_id IS NOT NULL")
        db.execute("CREATE TABLE IF NOT EXISTS web_link_codes (code_hash TEXT PRIMARY KEY, web_user_id BIGINT NOT NULL, expires_at TEXT NOT NULL, created_at TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS web_email_verification_codes (firebase_uid TEXT PRIMARY KEY, email TEXT NOT NULL, code_hash TEXT NOT NULL, expires_at TEXT NOT NULL, created_at TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0)")
        db.execute("CREATE TABLE IF NOT EXISTS web_email_verified_users (firebase_uid TEXT PRIMARY KEY, email TEXT NOT NULL, verified_at TEXT NOT NULL)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_web_email_verification_expiry ON web_email_verification_codes(expires_at)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_web_link_codes_expiry ON web_link_codes(expires_at)")
        db.execute("CREATE TABLE IF NOT EXISTS web_entitlements (web_user_id BIGINT PRIMARY KEY, plan TEXT NOT NULL, expires_at TEXT NOT NULL, is_lifetime INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL)")
        # Separate paid access for the PRIME FX PRO and PRIME DERIV divisions.
        # These records are independent of Football VIP web_entitlements.
        db.execute(
            "CREATE TABLE IF NOT EXISTS product_entitlements ("
            "web_user_id BIGINT NOT NULL, product_key TEXT NOT NULL, plan TEXT NOT NULL, "
            "expires_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
            "PRIMARY KEY(web_user_id, product_key))"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS pfx_chat_messages ("
            "id %s, web_user_id BIGINT NOT NULL, author_name TEXT NOT NULL, "
            "message TEXT NOT NULL, created_at TEXT NOT NULL, is_hidden INTEGER NOT NULL DEFAULT 0)" % pk
        )
        db.execute("CREATE INDEX IF NOT EXISTS idx_pfx_chat_created ON pfx_chat_messages(id, is_hidden)")
        db.execute(
            "CREATE TABLE IF NOT EXISTS product_orders ("
            "external_ref TEXT PRIMARY KEY, web_user_id BIGINT NOT NULL, email TEXT NOT NULL, "
            "product_key TEXT NOT NULL, plan TEXT NOT NULL, amount INTEGER NOT NULL, "
            "days INTEGER NOT NULL, phone TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING', "
            "payhero_reference TEXT, checkout_id TEXT, mpesa_receipt TEXT, "
            "created_at TEXT NOT NULL, paid_at TEXT)"
        )
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_product_orders_user_created "
            "ON product_orders(web_user_id, created_at)"
        )
        db.execute("CREATE TABLE IF NOT EXISTS web_favorites (web_user_id BIGINT NOT NULL, match_id BIGINT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(web_user_id, match_id))")
        db.execute("CREATE INDEX IF NOT EXISTS idx_web_favorites_user_created ON web_favorites(web_user_id, created_at)")
        db.execute("CREATE TABLE IF NOT EXISTS web_orders (external_ref TEXT PRIMARY KEY, web_user_id BIGINT NOT NULL, email TEXT NOT NULL, plan TEXT NOT NULL, amount INTEGER NOT NULL, days INTEGER NOT NULL, phone TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING', payhero_reference TEXT, checkout_id TEXT, mpesa_receipt TEXT, created_at TEXT NOT NULL, paid_at TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS web_crypto_orders (external_ref TEXT PRIMARY KEY, web_user_id BIGINT NOT NULL, email TEXT NOT NULL, plan TEXT NOT NULL, amount_kes INTEGER NOT NULL, days INTEGER NOT NULL, ticker TEXT NOT NULL, coin_name TEXT NOT NULL, network TEXT NOT NULL DEFAULT '', wallet_address TEXT NOT NULL, amount_coin TEXT NOT NULL, transaction_hash TEXT, proof_path TEXT, status TEXT NOT NULL DEFAULT 'PENDING', internal_note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, submitted_at TEXT, reviewed_at TEXT)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_web_crypto_user_created ON web_crypto_orders(web_user_id, created_at)")
        db.execute(f"CREATE TABLE IF NOT EXISTS marketplace_products (id {pk}, category TEXT NOT NULL, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', price_kes INTEGER NOT NULL DEFAULT 0, price_usd DOUBLE PRECISION NOT NULL DEFAULT 0, delivery_mode TEXT NOT NULL DEFAULT 'MANUAL', delivery_payload TEXT NOT NULL DEFAULT '', is_active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL)")
        db.execute(f"CREATE TABLE IF NOT EXISTS marketplace_orders (id {pk}, order_ref TEXT NOT NULL UNIQUE, user_id BIGINT NOT NULL, product_id INTEGER NOT NULL, product_name TEXT NOT NULL, amount_kes INTEGER NOT NULL DEFAULT 0, amount_usd DOUBLE PRECISION NOT NULL DEFAULT 0, currency TEXT NOT NULL DEFAULT 'KES', provider TEXT NOT NULL DEFAULT 'manual', status TEXT NOT NULL DEFAULT 'AWAITING_PAYMENT', proof_file_id TEXT, proof_type TEXT NOT NULL DEFAULT 'photo', delivery_mode TEXT NOT NULL DEFAULT 'MANUAL', delivery_text TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, paid_at TEXT, delivered_at TEXT)")
        db.execute(f"CREATE TABLE IF NOT EXISTS audit_logs (id {pk}, actor_id BIGINT NOT NULL, action TEXT NOT NULL, details TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)")
        db.execute(
            f"CREATE TABLE IF NOT EXISTS fraud_alerts ("
            f"id {pk}, event_key TEXT NOT NULL UNIQUE, category TEXT NOT NULL, "
            "user_id BIGINT, details TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'OPEN', "
            "notification_claimed_at TEXT, notified_at TEXT, reviewed_by BIGINT, "
            "reviewed_at TEXT, created_at TEXT NOT NULL)"
        )
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_fraud_alerts_status_created "
            "ON fraud_alerts(status, created_at)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS payment_reference_claims ("
            "provider_reference TEXT PRIMARY KEY, external_ref TEXT NOT NULL, "
            "user_id BIGINT NOT NULL, created_at TEXT NOT NULL)"
        )
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_payment_reference_claims_external "
            "ON payment_reference_claims(external_ref)"
        )
        db.execute("CREATE TABLE IF NOT EXISTS telegram_update_queue (update_id BIGINT PRIMARY KEY, payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING', attempts INTEGER NOT NULL DEFAULT 0, received_at TEXT NOT NULL, claimed_at TEXT)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_telegram_update_queue_status ON telegram_update_queue(status, received_at)")
        db.execute("CREATE TABLE IF NOT EXISTS ai_usage (id %s, user_id BIGINT NOT NULL, mode TEXT NOT NULL, created_at TEXT NOT NULL)" % pk)
        db.execute("CREATE INDEX IF NOT EXISTS idx_ai_usage_user_created ON ai_usage(user_id, created_at)")
        db.execute(f"CREATE TABLE IF NOT EXISTS support_tickets (id {pk}, user_id BIGINT NOT NULL, message TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'OPEN', admin_reply TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS vip_flexible_payments (external_ref TEXT PRIMARY KEY, user_id BIGINT NOT NULL, amount_kes BIGINT NOT NULL CHECK(amount_kes >= 100), weekly_price_kes BIGINT NOT NULL DEFAULT 2000, phone TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING', payhero_reference TEXT UNIQUE, checkout_id TEXT UNIQUE, provider_transaction_ref TEXT UNIQUE, created_at TEXT NOT NULL, paid_at TEXT, failure_reason TEXT NOT NULL DEFAULT '')")
        ensure_column(db, "vip_flexible_payments", "weekly_price_kes", "BIGINT NOT NULL DEFAULT 2000")
        db.execute("CREATE INDEX IF NOT EXISTS idx_vip_flexible_payments_user_created ON vip_flexible_payments(user_id, created_at)")
        db.execute("CREATE TABLE IF NOT EXISTS vip_passes (pass_id TEXT PRIMARY KEY, pass_code TEXT NOT NULL UNIQUE, user_id BIGINT NOT NULL, payment_ref TEXT UNIQUE, provider_transaction_ref TEXT UNIQUE, amount_kes BIGINT NOT NULL DEFAULT 0, duration_seconds BIGINT NOT NULL, activated_at TEXT NOT NULL, expires_at TEXT NOT NULL, status TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'PAYHERO', invitation_link TEXT, used_at TEXT, notification_claimed_at TEXT, notification_sent_at TEXT, expiry_claimed_at TEXT, expiry_notified_at TEXT)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_vip_passes_status_expiry ON vip_passes(status, expires_at)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_vip_passes_user_expiry ON vip_passes(user_id, expires_at)")

        existing_cols = set()
        if USE_POSTGRES:
            for r in db.execute("SELECT table_name, column_name FROM information_schema.columns WHERE table_schema='public'").fetchall():
                existing_cols.add((r["table_name"], r["column_name"]))

        for tbl, col, defn in [
            ("users", "country", "TEXT NOT NULL DEFAULT ''"), ("users", "country_confirmed", "INTEGER NOT NULL DEFAULT 0"),
            ("users", "currency", "TEXT NOT NULL DEFAULT 'USD'"), ("users", "timezone_name", "TEXT NOT NULL DEFAULT 'UTC'"),
            ("users", "notify_kickoff", "INTEGER NOT NULL DEFAULT 0"),
            ("plans", "title", "TEXT NOT NULL DEFAULT ''"), ("plans", "benefits", "TEXT NOT NULL DEFAULT ''"), ("plans", "is_lifetime", "INTEGER NOT NULL DEFAULT 0"),
            ("orders", "amount_usd", "DOUBLE PRECISION NOT NULL DEFAULT 0"), ("orders", "market_scope", "TEXT NOT NULL DEFAULT 'LOCAL'"),
            ("orders", "provider", "TEXT NOT NULL DEFAULT 'mpesa'"), ("orders", "mpesa_receipt", "TEXT"),
            ("orders", "proof_file_id", "TEXT"), ("orders", "proof_type", "TEXT NOT NULL DEFAULT 'photo'"),
            ("orders", "currency", "TEXT NOT NULL DEFAULT 'KES'"), ("orders", "local_amount", "TEXT NOT NULL DEFAULT ''"),
            ("orders", "crypto_ticker", "TEXT"), ("orders", "crypto_address_in", "TEXT"), ("orders", "crypto_amount", "TEXT"),
            ("orders", "crypto_txid", "TEXT"), ("orders", "crypto_uuid", "TEXT"), ("orders", "callback_nonce", "TEXT"),
            ("subscriptions", "is_lifetime", "INTEGER NOT NULL DEFAULT 0"), ("subscriptions", "reminded", "INTEGER NOT NULL DEFAULT 0"),
            ("subscriptions", "manual_grant", "INTEGER NOT NULL DEFAULT 0"), ("subscriptions", "grace_until", "TEXT"),
            ("plans", "is_active", "INTEGER NOT NULL DEFAULT 1"),
            ("matches", "market", "TEXT NOT NULL DEFAULT '1X2'"), ("custom_buttons", "button_type", "TEXT NOT NULL DEFAULT 'URL'"),
            ("custom_buttons", "price", "INTEGER NOT NULL DEFAULT 0"), ("custom_buttons", "intl_price_usd", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
            ("custom_buttons", "days", "INTEGER NOT NULL DEFAULT 1"), ("custom_buttons", "description", "TEXT NOT NULL DEFAULT ''"),
            ("custom_buttons", "style", "TEXT NOT NULL DEFAULT 'primary'"), ("custom_buttons", "is_active", "INTEGER NOT NULL DEFAULT 1"),
        ]:
            if not USE_POSTGRES or (tbl, col) not in existing_cols:
                ensure_column(db, tbl, col, defn)

        for row in [
            ("daily", "Daily VIP", 100, 1, "24 Hours VIP access • Daily picks", 0),
            ("weekly", "Weekly VIP", 300, 7, "7 Days VIP access • Daily slips", 0),
            ("monthly", "Monthly VIP", 1000, 30, "30 Days VIP access • Best value", 0),
            ("premium", "Premium VIP", 2500, 90, "90 Days VIP access • Priority support", 0),
            ("lifetime", "Lifetime VIP", 10000, 36500, "Permanent VIP access • Never expires", 1),
        ]:
            db.execute("INSERT INTO plans(name,title,price,days,benefits,is_lifetime) VALUES(?,?,?,?,?,?) ON CONFLICT(name) DO NOTHING", row)

        # Website display labels are also valid checkout plan IDs. These additive
        # aliases match the website's default package cards and do not overwrite
        # administrator-configured plans or existing subscriptions.
        for row in [
            ("Daily VIP", "Daily VIP", 100, 1, "VIP predictions • 24-hour access", 0),
            ("Weekly VIP", "Weekly VIP", 350, 7, "VIP predictions • 7-day access", 0),
            ("Monthly VIP", "Monthly VIP", 999, 30, "VIP predictions • 30-day access", 0),
            ("Quarterly VIP", "Quarterly VIP", 2499, 90, "VIP predictions • 90-day access", 0),
            ("Yearly VIP", "Yearly VIP", 7999, 365, "VIP predictions • 365-day access", 0),
        ]:
            db.execute("INSERT INTO plans(name,title,price,days,benefits,is_lifetime) VALUES(?,?,?,?,?,?) ON CONFLICT(name) DO NOTHING", row)

        for row in [
            ("intl_weekly", "Global Weekly VIP", 15.0, 7, "7 Days Global VIP access", 0, 1),
            ("intl_monthly", "Global Monthly VIP", 40.0, 30, "30 Days Global VIP access • Best value", 0, 1),
            ("intl_premium", "Global Premium VIP", 99.0, 90, "90 Days Global VIP access", 0, 1),
            ("intl_lifetime", "Global Lifetime VIP", 299.0, 36500, "Permanent Global VIP access", 1, 1),
        ]:
            db.execute("INSERT INTO intl_plans(name,title,price_usd,days,benefits,is_lifetime,is_active) VALUES(?,?,?,?,?,?,?) ON CONFLICT(name) DO NOTHING", row)
        db.execute("DELETE FROM intl_plans WHERE name='intl_daily'")

        defaults = {
            "main_channel_id": CHANNEL_ID, "vip_channel_id": VIP_CHANNEL_ID,
            "main_channel_url": MAIN_CHANNEL_URL or (f"https://t.me/{CHANNEL_ID.lstrip('@')}" if CHANNEL_ID.startswith("@") else "https://t.me/+zqdXCEU7Q6YxZDc0"),
            "payhero_channel_id": PAYHERO_CHANNEL_ID, "env_payhero_channel_id": PAYHERO_CHANNEL_ID,
            "mpesa_till_number": DEFAULT_MPESA_TILL, "airtel_money_number": DEFAULT_AIRTEL_NUMBER,
            "auto_confirm_screenshot": "0", "referral_reward_days": "2",
            "vip_odds_info": "🔥 Daily VIP Matches: Curated Football Picks & Multi-Bet Tickets",
            "admin_contact_url": f"https://t.me/{BRAND_TAG.lstrip('@')}",
            "website_url": WEBSITE_URL_ENV or DEFAULT_WEBSITE_URL,
            "cryptapi_wallets": "{}", "cryptapi_confirmations": CRYPTAPI_CONFIRMATIONS or "1",
            "cryptapi_callback_base": CRYPTAPI_CALLBACK_BASE_URL,
            "intl_payment_note": f"Pay automatically via Crypto (CryptAPI) or message {BRAND_TAG} for PayPal / Card / Bank Transfer.",
            "vip_flexible_enabled": "1", "vip_flexible_min_amount": "100",
            "vip_weekly_price_kes": "2000",
        }
        for k, v in defaults.items():
            db.execute("INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO NOTHING", (k, v))
        # Ensure the official channel invite is available on existing installations too.
        db.execute("UPDATE app_settings SET value=? WHERE key='main_channel_url' AND (value IS NULL OR value='')", ("https://t.me/+zqdXCEU7Q6YxZDc0",))

        prev_ph = db.execute("SELECT value FROM app_settings WHERE key='env_payhero_channel_id'").fetchone()
        if PAYHERO_CHANNEL_ID and (not prev_ph or prev_ph["value"] != PAYHERO_CHANNEL_ID):
            db.execute("INSERT INTO app_settings(key,value) VALUES('payhero_channel_id',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (PAYHERO_CHANNEL_ID,))
            db.execute("INSERT INTO app_settings(key,value) VALUES('env_payhero_channel_id',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (PAYHERO_CHANNEL_ID,))

        if not db.execute("SELECT value FROM app_settings WHERE key='seeded_ticket_buttons'").fetchone():
            for lbl, url, bt, p, ip, d, desc, st in [
                ("🔵 Get Blue Ticket", "", "TICKET", 500, 10.0, 1, "Blue VIP Ticket — High-confidence picks", "primary"),
                ("🥇 Golden Ticket", "", "TICKET", 1000, 20.0, 3, "Golden VIP Ticket — Premium multi-match slip", "danger"),
                ("🇲🇰 Get Macedonia Ticket", "", "TICKET", 1500, 25.0, 1, "Macedonia Special Ticket — Exclusive fixture", "primary"),
                ("🇪🇺 Euro Ticket", "", "TICKET", 800, 15.0, 1, "European Leagues Ticket — Top Euro picks", "success"),
            ]:
                db.execute("INSERT INTO custom_buttons(label,url,button_type,price,intl_price_usd,days,description,style,is_active) VALUES(?,?,?,?,?,?,?,?,1)", (lbl, url, bt, p, ip, d, desc, st))
            db.execute("INSERT INTO app_settings(key,value) VALUES('seeded_ticket_buttons','1') ON CONFLICT(key) DO UPDATE SET value='1'")
        db.execute("DELETE FROM custom_buttons WHERE label=? AND button_type='TICKET' AND price=? AND intl_price_usd=? AND days=?", ("🎫 Get Daily Ticket", 200, 5.0, 1))
        db.execute("INSERT INTO exchange_rates(currency,rate_from_kes,updated_at) VALUES('KES',1.0,?) ON CONFLICT(currency) DO NOTHING", (utcnow().isoformat(),))
        db.execute("UPDATE plans SET title='Quarterly VIP', benefits='90 Days VIP access • Quarterly membership' WHERE name='premium' AND title='Premium VIP'")
        for sk, sv in {"ai_daily_limit":"500", "access_buttons_text":"JOIN VIP"}.items():
            db.execute("INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO NOTHING", (sk, sv))
        # One-time update of the pinned PRIME TIPS welcome message.
        if not db.execute("SELECT value FROM app_settings WHERE key='access_buttons_text_v2' ").fetchone():
            welcome_text = "🔥 VIP FAMILY, ONLY QUALITY PICKS! 💯 Carefully analysed selections targeting 2–10+ odds. Let's aim for another winning day! 🏆✔️\n\n🚀 Join us now through subscription and never miss our VIP picks!"
            db.execute("INSERT INTO app_settings(key,value) VALUES('access_buttons_text',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (welcome_text,))
            db.execute("INSERT INTO app_settings(key,value) VALUES('access_buttons_text_v2','1') ON CONFLICT(key) DO UPDATE SET value='1'")
    reload_settings_cache()
    # Older reaction-enabled posts predate channel_id tracking; they were published
    # to the main channel, so backfill them for the 20-minute activity refresh.
    main_channel = get_setting("main_channel_id", CHANNEL_ID)
    if main_channel:
        with connect_db() as db:
            db.execute("UPDATE channel_posts SET channel_id=? WHERE include_reactions=1 AND channel_id=''", (str(main_channel),))


def log_audit(actor_id, action, details=""):
    try:
        with connect_db() as db:
            db.execute("INSERT INTO audit_logs(actor_id,action,details,created_at) VALUES(?,?,?,?)", (int(actor_id), action, str(details)[:500], utcnow().isoformat()))
    except Exception:
        log.exception("Could not record admin audit event %s", action)


def record_fraud_alert(category, details, user_id=None, event_key=None, db=None):
    key_source = str(event_key or f"{category}:{user_id}:{details}")
    alert_key = hashlib.sha256(key_source.encode("utf-8")).hexdigest()
    values = (
        alert_key,
        str(category)[:80],
        int(user_id) if user_id is not None else None,
        str(details)[:1000],
        utcnow().isoformat(),
    )
    statement = (
        "INSERT INTO fraud_alerts(event_key,category,user_id,details,status,created_at) "
        "VALUES(?,?,?,?,'OPEN',?) ON CONFLICT(event_key) DO NOTHING"
    )
    try:
        if db is not None:
            return db.execute(statement, values).rowcount > 0
        with connect_db() as connection:
            return connection.execute(statement, values).rowcount > 0
    except Exception:
        log.exception("Could not persist fraud alert (%s)", category)
        return False


def claim_payment_reference(db, provider_reference, external_ref, user_id):
    reference = str(provider_reference or "").strip()[:200]
    if not reference:
        return True

    prior = db.execute(
        "SELECT external_ref,user_id FROM payment_reference_claims "
        "WHERE provider_reference=?",
        (reference,),
    ).fetchone()
    if prior:
        if str(prior["external_ref"]) == str(external_ref):
            return True
        record_fraud_alert(
            "duplicate payment reference",
            f"Reference {reference} was claimed by payment {prior['external_ref']} "
            f"and then presented by {external_ref}.",
            user_id,
            f"duplicate-payment:{reference}",
            db,
        )
        return False

    historical = (
        ("orders", "mpesa_receipt", "external_ref"),
        ("orders", "payhero_reference", "external_ref"),
        ("web_orders", "mpesa_receipt", "external_ref"),
        ("web_orders", "payhero_reference", "external_ref"),
        ("product_orders", "mpesa_receipt", "external_ref"),
        ("product_orders", "payhero_reference", "external_ref"),
        ("wallet_transactions", "provider_ref", "tx_ref"),
        ("vip_flexible_payments", "provider_transaction_ref", "external_ref"),
        ("vip_flexible_payments", "payhero_reference", "external_ref"),
    )
    for table, reference_column, id_column in historical:
        existing = db.execute(
            f"SELECT {id_column} AS external_ref FROM {table} "
            f"WHERE {reference_column}=? AND {id_column}<>? LIMIT 1",
            (reference, str(external_ref)),
        ).fetchone()
        if existing:
            record_fraud_alert(
                "duplicate payment reference",
                f"Reference {reference} already exists in {table} under "
                f"payment {existing['external_ref']}; attempted payment {external_ref}.",
                user_id,
                f"duplicate-payment:{reference}",
                db,
            )
            return False

    inserted = db.execute(
        "INSERT INTO payment_reference_claims(provider_reference,external_ref,user_id,created_at) "
        "VALUES(?,?,?,?) ON CONFLICT(provider_reference) DO NOTHING",
        (reference, str(external_ref), int(user_id), utcnow().isoformat()),
    ).rowcount
    if inserted:
        return True

    prior = db.execute(
        "SELECT external_ref FROM payment_reference_claims WHERE provider_reference=?",
        (reference,),
    ).fetchone()
    if prior and str(prior["external_ref"]) == str(external_ref):
        return True
    record_fraud_alert(
        "duplicate payment reference",
        f"Concurrent payment attempted to reuse reference {reference}.",
        user_id,
        f"duplicate-payment:{reference}",
        db,
    )
    return False


def record_repeated_failed_payment_alert(user_id):
    since = (utcnow() - timedelta(hours=1)).isoformat()
    try:
        with connect_db() as db:
            failed_orders = db.execute(
                "SELECT COUNT(*) AS n FROM orders WHERE user_id=? AND status='FAILED' AND created_at>=?",
                (int(user_id), since),
            ).fetchone()["n"]
            failed_flexible = db.execute(
                "SELECT COUNT(*) AS n FROM vip_flexible_payments "
                "WHERE user_id=? AND status='FAILED' AND created_at>=?",
                (int(user_id), since),
            ).fetchone()["n"]
    except Exception:
        log.exception("Could not check failed payment attempts for user %s", user_id)
        return
    attempts = int(failed_orders or 0) + int(failed_flexible or 0)
    if attempts >= 3:
        hour_bucket = utcnow().strftime("%Y%m%d%H")
        record_fraud_alert(
            "repeated failed payment attempts",
            f"{attempts} failed payment attempts recorded for this account in the last hour.",
            user_id,
            f"failed-payments:{int(user_id)}:{hour_bucket}",
        )


def record_unusual_membership_change_alert(actor_id, target_id, action):
    since = (utcnow() - timedelta(hours=1)).isoformat()
    actions = (
        "MANUAL_VIP_GRANTED",
        "FLEX_VIP_MANUAL_GRANT",
        "FLEX_VIP_REVOKED",
    )
    placeholders = ",".join("?" for _ in actions)
    try:
        with connect_db() as db:
            changes = db.execute(
                "SELECT COUNT(*) AS n FROM audit_logs WHERE actor_id=? "
                f"AND action IN ({placeholders}) AND created_at>=?",
                (int(actor_id), *actions, since),
            ).fetchone()["n"]
    except Exception:
        log.exception("Could not check membership changes for administrator %s", actor_id)
        return
    if int(changes or 0) >= 5:
        record_fraud_alert(
            "unusual membership changes",
            f"Administrator {int(actor_id)} recorded {int(changes)} manual membership "
            f"changes in one hour; latest action {action} targeted account {int(target_id)}.",
            None,
            f"membership-burst:{int(actor_id)}:{utcnow().strftime('%Y%m%d%H')}",
        )


def get_setting(key, fallback=""):
    # Read-through from PostgreSQL: do not serve stale process-local settings.
    # This keeps admin changes visible immediately across bot/web workers.
    with connect_db() as db:
        row = db.execute("SELECT value FROM app_settings WHERE key=?", (str(key),)).fetchone()
    if row is None:
        return fallback
    val = row["value"]
    _settings_cache[str(key)] = str(val)
    return val if (val is not None and val != "") else fallback


def set_setting(key, value):
    with connect_db() as db:
        db.execute("INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
    _settings_cache[key] = str(value)


def get_website_url():
    u = get_setting("website_url", DEFAULT_WEBSITE_URL).strip()
    return ("https://" + u) if (u and not u.startswith(("http://", "https://"))) else u


def get_user(user_id):
    with connect_db() as db:
        return db.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()


def register_user(user, referred_by=None):
    uid = user.get("id")
    if not uid:
        return
    uname, fname = user.get("username") or "", user.get("first_name") or "Member"
    if referred_by and str(referred_by) == str(uid):
        record_fraud_alert(
            "self-referral",
            "A referral link was used by the same Telegram account that owns it.",
            uid,
            f"self-referral:{uid}",
        )
        referred_by = None
    elif referred_by and not get_user(referred_by):
        referred_by = None
    is_new_user = False
    with connect_db() as db:
        ex = db.execute("SELECT user_id, username, first_name FROM users WHERE user_id=?", (uid,)).fetchone()
        if ex:
            if ex["username"] != uname or ex["first_name"] != fname:
                db.execute("UPDATE users SET username=?, first_name=? WHERE user_id=?", (uname, fname, uid))
        else:
            db.execute("INSERT INTO users(user_id,username,first_name,country,country_confirmed,currency,timezone_name,referred_by,created_at) VALUES(?,?,?,'',0,'KES','UTC',?,?)", (uid, uname, fname, referred_by, utcnow().isoformat()))
            is_new_user = True
    if is_new_user and referred_by:
        since = (utcnow() - timedelta(hours=24)).isoformat()
        with connect_db() as db:
            referrals = db.execute(
                "SELECT COUNT(*) AS n FROM users WHERE referred_by=? AND created_at>=?",
                (int(referred_by), since),
            ).fetchone()["n"]
        if int(referrals or 0) >= 10:
            record_fraud_alert(
                "suspicious affiliate behaviour",
                f"Affiliate {referred_by} referred {int(referrals)} accounts in a rolling 24-hour period.",
                int(referred_by),
                f"affiliate-burst:{int(referred_by)}:{utcnow().strftime('%Y%m%d%H')}",
            )


def set_session(user_id, state, payload=""):
    with connect_db() as db:
        db.execute("INSERT INTO sessions(user_id,state,payload) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET state=excluded.state, payload=excluded.payload", (user_id, state, payload))


def get_session(user_id):
    with connect_db() as db:
        return db.execute("SELECT * FROM sessions WHERE user_id=?", (user_id,)).fetchone()


def clear_session(user_id):
    with connect_db() as db:
        db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))


def has_active_vip(user_id):
    with connect_db() as db:
        sub = db.execute("SELECT status, is_lifetime, expires_at FROM subscriptions WHERE user_id=?", (user_id,)).fetchone()
    if not sub or sub["status"] != "ACTIVE":
        return False
    return True if sub["is_lifetime"] else (parse_utc(sub["expires_at"]) > utcnow())


def get_all_custom_buttons(only_active=True):
    with connect_db() as db:
        return db.execute("SELECT * FROM custom_buttons WHERE is_active=1 ORDER BY id" if only_active else "SELECT * FROM custom_buttons ORDER BY id").fetchall()


def get_custom_button(btn_id):
    with connect_db() as db:
        return db.execute("SELECT * FROM custom_buttons WHERE id=?", (int(btn_id),)).fetchone()


def get_plan(name):
    with connect_db() as db:
        return db.execute("SELECT * FROM plans WHERE name=?", (name,)).fetchone()


def get_intl_plan(name):
    with connect_db() as db:
        return db.execute("SELECT * FROM intl_plans WHERE name=?", (name,)).fetchone()


def get_all_intl_plans(only_active=True):
    with connect_db() as db:
        return db.execute("SELECT * FROM intl_plans WHERE is_active=1 ORDER BY price_usd" if only_active else "SELECT * FROM intl_plans ORDER BY price_usd").fetchall()


def media_key_for_offer(k):
    s = str(k)
    return ("btn:" + s.split(":", 1)[1]) if s.startswith("ibtn:") else s


def get_offer_media(k):
    with connect_db() as db:
        return db.execute("SELECT * FROM ticket_media WHERE offer_key=? ORDER BY id", (media_key_for_offer(k),)).fetchall()


def count_offer_media(k):
    with connect_db() as db:
        return int(db.execute("SELECT COUNT(*) AS n FROM ticket_media WHERE offer_key=?", (media_key_for_offer(k),)).fetchone()["n"])


def country_price_override(user_id, offer_type, offer_key):
    """Return an explicit country price, or None when the admin has not set one."""
    if not user_id:
        return None
    prefs = get_user_prefs(user_id)
    code = prefs.get("country")
    if not code or code not in COUNTRIES:
        return None
    with connect_db() as db:
        row = db.execute("SELECT amount,currency FROM country_prices WHERE country_code=? AND offer_type=? AND offer_key=?", (code, offer_type, str(offer_key))).fetchone()
    if not row:
        return None
    result = {"amount": float(row["amount"]), "currency": row["currency"]}
    # International checkout requires a reliable USD equivalent for CryptAPI.
    if offer_type == "intl_plan" and country_amount_to_usd(result["amount"], result["currency"]) is None:
        return None
    return result


def get_saved_country_price(country_code, offer_type, offer_key):
    """Read the admin's saved override directly from the shared database."""
    with connect_db() as db:
        row = db.execute(
            "SELECT amount,currency FROM country_prices WHERE country_code=? AND offer_type=? AND offer_key=?",
            (country_code, offer_type, str(offer_key)),
        ).fetchone()
    return {"amount": float(row["amount"]), "currency": row["currency"]} if row else None


def country_price_display(amount, currency):
    meta = CURRENCIES.get(currency, {"symbol": currency + " ", "decimals": 2})
    value = float(amount)
    if meta["decimals"] == 0:
        return f"{meta['symbol']}{int(round(value)):,} {currency}"
    return f"{meta['symbol']}{value:,.2f} {currency}"


def country_amount_to_usd(amount, currency):
    currency = (currency or "USD").upper()
    if currency == "USD":
        return float(amount)
    usd_rate, curr_rate = get_cached_rate("USD"), get_cached_rate(currency)
    if not usd_rate or not curr_rate:
        return None
    return float(amount) * float(usd_rate) / float(curr_rate)


def resolve_offer(key, user_id=None):
    k = str(key or "")
    if k.startswith("btn:") or k.startswith("ibtn:"):
        is_intl = k.startswith("ibtn:")
        raw_id = k.split(":", 1)[1]
        if not raw_id.isdigit():
            return None
        b = get_custom_button(int(raw_id))
        if not b or not b["is_active"] or b["button_type"] != "TICKET":
            return None
        p_kes, p_usd = int(b["price"]), float(b["intl_price_usd"] or 0)
        if (is_intl and p_usd <= 0) or (not is_intl and p_kes <= 0):
            return None
        offer = {"kind": "button", "scope": "INTL" if is_intl else "LOCAL", "key": k, "btn_id": int(b["id"]), "title": b["label"], "price": p_kes, "price_usd": p_usd, "days": int(b["days"]), "is_lifetime": 0, "description": b["description"] or ""}
        ov = country_price_override(user_id, "ticket", str(b["id"]))
        if ov:
            if offer["scope"] == "INTL":
                converted = country_amount_to_usd(ov["amount"], ov["currency"])
                if converted is not None:
                    offer.update(country_amount=ov["amount"], country_currency=ov["currency"], country_override=True)
                    offer["price_usd"] = converted
            else:
                offer.update(country_amount=ov["amount"], country_currency=ov["currency"], country_override=True)
                offer["price"] = int(round(ov["amount"]))
        return offer
    if k.startswith("intl:"):
        ip = get_intl_plan(k.split(":", 1)[1])
        if not ip or not ip["is_active"]:
            return None
        offer = {"kind": "intl_plan", "scope": "INTL", "key": k, "btn_id": None, "title": ip["title"], "price": 0, "price_usd": float(ip["price_usd"]), "days": int(ip["days"]), "is_lifetime": int(ip["is_lifetime"]), "description": ip["benefits"] or ""}
        ov = country_price_override(user_id, "intl_plan", ip["name"])
        if ov:
            offer.update(country_amount=ov["amount"], country_currency=ov["currency"], country_override=True)
            converted = country_amount_to_usd(ov["amount"], ov["currency"])
            if converted is not None:
                offer["price_usd"] = converted
        return offer
    p = get_plan(k)
    if not p or ("is_active" in p.keys() and not int(p["is_active"])):
        return None
    offer = {"kind": "plan", "scope": "LOCAL", "key": p["name"], "btn_id": None, "title": p["title"] or p["name"].title(), "price": int(p["price"]), "price_usd": 0.0, "days": int(p["days"]), "is_lifetime": int(p["is_lifetime"]), "description": p["benefits"] or ""}
    ov = country_price_override(user_id, "plan", p["name"])
    if ov:
        offer.update(country_amount=ov["amount"], country_currency=ov["currency"], country_override=True)
        offer["price"] = int(round(ov["amount"]))
    return offer


def format_order_item_name(plan_key):
    k = str(plan_key or "")
    if k.startswith("btn:") or k.startswith("ibtn:"):
        rid = k.split(":", 1)[1]
        if rid.isdigit():
            b = get_custom_button(int(rid))
            if b:
                tag = "Intl" if k.startswith("ibtn:") else "Local"
                return f"{b['label']} ({tag})"
        return f"Ticket #{rid}"
    if k.startswith("intl:"):
        ip = get_intl_plan(k.split(":", 1)[1])
        return ip["title"] if ip else k
    p = get_plan(k)
    return p["title"] if (p and p["title"]) else k.title()


def _load_fx_into_mem():
    global _fx_cache, _fx_cache_ts
    with connect_db() as db:
        rows = db.execute("SELECT currency, rate_from_kes FROM exchange_rates").fetchall()
    _fx_cache = {"KES": 1.0, **{r["currency"]: float(r["rate_from_kes"]) for r in rows}}
    _fx_cache_ts = time.time()


async def refresh_exchange_rates(force=False):
    if not force:
        with connect_db() as db:
            row = db.execute("SELECT updated_at FROM exchange_rates WHERE currency='USD'").fetchone()
        if row and (utcnow() - parse_utc(row["updated_at"])).total_seconds() / 3600.0 < FX_CACHE_HOURS:
            _load_fx_into_mem()
            return True
    url = f"https://v6.exchangerate-api.com/v6/{EXCHANGE_RATE_API_KEY}/latest/KES" if EXCHANGE_RATE_API_KEY else "https://open.er-api.com/v6/latest/KES"
    try:
        resp = await (await get_http()).get(url, timeout=12)
        rates = resp.json().get("conversion_rates") or resp.json().get("rates") or {}
        if not rates:
            return False
        now_iso = utcnow().isoformat()
        with connect_db() as db:
            for code in CURRENCIES:
                val = 1.0 if code == "KES" else rates.get(code)
                if val and float(val) > 0:
                    db.execute("INSERT INTO exchange_rates(currency,rate_from_kes,updated_at) VALUES(?,?,?) ON CONFLICT(currency) DO UPDATE SET rate_from_kes=excluded.rate_from_kes, updated_at=excluded.updated_at", (code, float(val), now_iso))
        _load_fx_into_mem()
        return True
    except Exception:
        return False


def get_cached_rate(code):
    c = (code or "KES").upper()
    if c == "KES":
        return 1.0
    if time.time() - _fx_cache_ts > 300:
        _load_fx_into_mem()
    return _fx_cache.get(c)


def format_converted_price(kes_amt, disp_curr):
    code = (disp_curr or "KES").upper()
    rate = get_cached_rate(code)
    if code == "KES" or rate is None:
        return f"KES {int(kes_amt):,}", False
    meta = CURRENCIES.get(code, {"symbol": f"{code} ", "decimals": 2})
    conv = float(kes_amt) * rate
    fmt = f"{meta['symbol']}{int(round(conv)):,}" if meta["decimals"] == 0 else f"{meta['symbol']}{conv:,.2f}"
    return f"{fmt} {code} (KES {int(kes_amt):,})", True


def format_usd_price(usd_amt, disp_curr="USD"):
    usd = float(usd_amt or 0)
    code = (disp_curr or "USD").upper()
    if code == "USD":
        return f"${usd:,.2f} USD", False
    r_usd, r_t = get_cached_rate("USD"), get_cached_rate(code)
    if not r_usd or not r_t:
        return f"${usd:,.2f} USD", False
    meta = CURRENCIES.get(code, {"symbol": f"{code} ", "decimals": 2})
    conv = usd * (r_t / r_usd)
    fmt = f"{meta['symbol']}{int(round(conv)):,}" if meta["decimals"] == 0 else f"{meta['symbol']}{conv:,.2f}"
    return f"${usd:,.2f} USD (~{fmt} {code})", True


def get_user_prefs(user_id):
    u = get_user(user_id)
    if not u:
        return {"country": "", "confirmed": False, "currency": "KES", "tz": "UTC", "is_intl": False}
    code = u["country"] if u["country"] in COUNTRIES else ""
    curr = u["currency"] if u["currency"] in CURRENCIES else "KES"
    is_intl = bool(code and code not in LOCAL_COUNTRIES) or (not code and curr not in ("KES", "TZS", "UGX", "ZMW"))
    return {"country": code, "confirmed": bool(u["country_confirmed"]), "currency": curr, "tz": u["timezone_name"] or "UTC", "is_intl": is_intl}


async def reverse_geocode_country(lat, lon):
    resp = await (await get_http()).get("https://nominatim.openstreetmap.org/reverse", params={"format": "jsonv2", "lat": lat, "lon": lon, "zoom": 3}, headers={"User-Agent": "PrimeTipsEmpireBot/1.0"}, timeout=10)
    if resp.status_code != 200:
        return None
    iso2 = ((resp.json().get("address") or {}).get("country_code") or "").upper()
    return "EU" if iso2 in EUROZONE_ISO else (iso2 if iso2 in COUNTRIES else "INTL")


async def telegram(method, data):
    """Call Telegram with bounded 429 handling and harmless-edit detection."""
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    client = await get_http()
    for attempt in range(2):
        response = await client.post(url, json=data)
        try:
            res = response.json()
        except Exception:
            response.raise_for_status()
            raise RuntimeError(f"Telegram {method}: invalid JSON response")
        if res.get("ok"):
            return res.get("result")
        description = str(res.get("description", res))
        lowered = description.lower()
        # Telegram returns 400 for an edit whose content/keyboard is already
        # identical. Treat this as success so retry queues cannot loop forever.
        if "message is not modified" in lowered:
            return True
        if response.status_code == 429 and attempt == 0:
            params = res.get("parameters") or {}
            try:
                retry_after = max(1, min(60, int(params.get("retry_after", 3))))
            except (TypeError, ValueError):
                retry_after = 3
            log.warning("Telegram rate limit on %s; retrying once after %ss", method, retry_after)
            await asyncio.sleep(retry_after + 0.25)
            continue
        raise RuntimeError(f"Telegram {method}: {description}")
    raise RuntimeError(f"Telegram {method}: rate limit retry exhausted")


async def ensure_bot_username():
    global bot_username
    if not bot_username:
        bot_username = (await telegram("getMe", {}))["username"]
    return bot_username


async def telegram_send_document(chat_id, filename, content_bytes, caption=""):
    mime_type = "application/zip" if str(filename).lower().endswith(".zip") else "text/csv"
    res = (await (await get_http()).post(f"https://api.telegram.org/bot{BOT_TOKEN}/sendDocument", data={"chat_id": str(chat_id), "caption": caption, "parse_mode": "HTML"}, files={"document": (filename, content_bytes, mime_type)})).json()
    if not res.get("ok"):
        raise RuntimeError(res.get("description", res))
    return res.get("result")


async def telegram_send_photo_bytes(chat_id, filename, photo_bytes, caption="", keyboard=None):
    data = {"chat_id": str(chat_id), "caption": caption[:1020], "parse_mode": "HTML"}
    if keyboard:
        data["reply_markup"] = json.dumps(keyboard)
    res = (await (await get_http()).post(f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto", data=data, files={"photo": (filename, photo_bytes, "image/png")})).json()
    if not res.get("ok"):
        raise RuntimeError(res.get("description", res))
    return res.get("result")


async def send_message(chat_id, text, keyboard=None):
    chunks, rem = [], text
    while len(rem) > 3900:
        cut = rem.rfind("\n\n", 0, 3900)
        if cut < 400:
            cut = rem.rfind("\n", 0, 3900)
        if cut < 200:
            cut = 3900
        chunks.append(rem[:cut])
        rem = rem[cut:].lstrip()
    if rem:
        chunks.append(rem)
    last = None
    for i, ch in enumerate(chunks):
        d = {"chat_id": chat_id, "text": ch, "parse_mode": "HTML", "disable_web_page_preview": True}
        if keyboard and i == len(chunks) - 1:
            d["reply_markup"] = keyboard
        last = await telegram("sendMessage", d)
    return last


async def edit_or_send(chat_id, message_id, text, keyboard=None):
    if message_id:
        try:
            p = {"chat_id": chat_id, "message_id": message_id, "text": text[:4090], "parse_mode": "HTML", "disable_web_page_preview": True}
            if keyboard:
                p["reply_markup"] = keyboard
            return await telegram("editMessageText", p)
        except Exception:
            pass
    return await send_message(chat_id, text, keyboard)


async def answer_callback(cid, text=""):
    try:
        await telegram("answerCallbackQuery", {"callback_query_id": cid, "text": text})
    except Exception:
        pass


async def report_unauthorized_admin_attempt(user_id, label):
    log_audit(user_id, "UNAUTHORIZED_ADMIN", label)
    try:
        await send_message(ADMIN_USER_ID, f"🚨 <b>UNAUTHORIZED ADMIN BLOCKED</b>\nUser: <code>{user_id}</code>\nAttempt: <code>{html_escape(label)}</code>")
    except Exception:
        pass


def wallet_balance(user_id):
    with connect_db() as db:
        row = db.execute("SELECT balance_kes FROM customer_wallets WHERE user_id=?", (user_id,)).fetchone()
    return int(row["balance_kes"] or 0) if row else 0


def wallet_history(user_id, limit=10):
    with connect_db() as db:
        return db.execute("SELECT * FROM wallet_transactions WHERE user_id=? ORDER BY id DESC LIMIT ?", (user_id, limit)).fetchall()


async def show_wallet(chat_id, user_id):
    bal = wallet_balance(user_id)
    rows = [[{"text": "➕ Deposit M-Pesa", "callback_data": "wallet:deposit", "style": "success"}],
            [{"text": "📜 Transaction History", "callback_data": "wallet:history"}],
            [{"text": "👑 Buy VIP with Wallet", "callback_data": "wallet:vip", "style": "primary"}],
            [{"text": "🏠 Main Menu", "callback_data": "menu:home"}]]
    await send_message(chat_id, f"💳 <b>PRIME TIPS KENYAN WALLET</b>\n\nAvailable balance: <b>KSh {bal:,}</b>\n\nDeposit range: KSh 200–300,000\nPayment method: M-Pesa STK Push", {"inline_keyboard": rows})


async def start_wallet_deposit(user_id, phone, amount):
    try:
        amount = int(amount)
    except (TypeError, ValueError):
        return False
    if amount < 200 or amount > 300000:
        await send_message(user_id, "⚠️ Deposit must be between KSh 200 and KSh 300,000.")
        return False
    wait_sec = recent_stk_cooldown_remaining(user_id)
    if wait_sec > 0:
        await send_message(user_id, f"⏳ Please wait {wait_sec}s before another STK request.")
        return False
    ext_ref = "PTEW" + secrets.token_hex(7).upper()
    raw_ch = get_setting("payhero_channel_id", PAYHERO_CHANNEL_ID)
    if not str(raw_ch or "").isdigit():
        await send_message(user_id, "⚠️ PayHero channel is not configured. Contact support.")
        return False
    u = get_user(user_id)
    cname = (u["first_name"] if u and u["first_name"] else "Member")[:40]
    with connect_db() as db:
        db.execute("INSERT INTO orders(external_ref,user_id,plan,amount,amount_usd,market_scope,currency,local_amount,phone,provider,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                   (ext_ref, user_id, "wallet_deposit", amount, 0.0, "LOCAL", "KES", f"KES {amount:,}", phone, "mpesa", "PENDING", utcnow().isoformat()))
    cb_url = PAYHERO_CALLBACK_URL or (PUBLIC_URL.rstrip("/") + "/payhero/callback")
    payload = {"amount": amount, "phone_number": phone, "channel_id": int(raw_ch), "provider": "m-pesa", "external_reference": ext_ref,
               "customer_name": cname, "callback_url": cb_url}
    if PAYHERO_CREDENTIAL_ID:
        payload["credential_id"] = PAYHERO_CREDENTIAL_ID
    try:
        resp = await (await get_http()).post(PAYHERO_URL + "/payments", headers=payhero_headers(), json=payload)
        res = resp.json() if "application/json" in resp.headers.get("content-type", "") else {}
        if resp.status_code >= 400 or not res.get("reference"):
            with connect_db() as db:
                db.execute("UPDATE orders SET status='FAILED' WHERE external_ref=? AND status='PENDING'", (ext_ref,))
            await send_message(user_id, "❌ PayHero could not start the deposit. Please try again later.")
            return False
        with connect_db() as db:
            db.execute("UPDATE orders SET payhero_reference=?, checkout_id=? WHERE external_ref=?", (res.get("reference"), res.get("CheckoutRequestID") or res.get("checkout_request_id"), ext_ref))
        await send_message(user_id, f"📲 <b>WALLET DEPOSIT REQUEST SENT</b>\nAmount: <b>KSh {amount:,}</b>\nPhone: <code>{html_escape(phone)}</code>\nReference: <code>{ext_ref}</code>\nEnter your M-Pesa PIN to approve.",
                           {"inline_keyboard": [[{"text": "🔄 Check Deposit", "callback_data": f"verify:{ext_ref}", "style": "success"}], [{"text": "💳 My Wallet", "callback_data": "wallet:home"}]]})
        return True
    except Exception:
        log.exception("Wallet STK request failed for %s", ext_ref)
        with connect_db() as db:
            db.execute("UPDATE orders SET status='FAILED' WHERE external_ref=? AND status='PENDING'", (ext_ref,))
        await send_message(user_id, "⚠️ Could not reach PayHero. No wallet credit was made; please try again.")
        return False


def main_menu_keyboard(user_id=None):
    ch_url = get_setting("main_channel_url") or MAIN_CHANNEL_URL or "https://t.me/+zqdXCEU7Q6YxZDc0"
    portal_url = PUBLIC_URL.rstrip("/") + "/app"
    portal_btn = {"text": "🌐 Web Portal", "web_app": {"url": portal_url}, "style": "primary"} if portal_url.startswith("https://") else {"text": "🌐 Web Portal", "url": portal_url, "style": "primary"}
    rows = [
        [{"text": "⚽ Today's Predictions", "callback_data": "menu:today", "style": "success"}],
        [{"text": "🎯 Accumulator Builder", "callback_data": "menu:accum", "style": "primary"}, {"text": "📊 Football Statistics", "callback_data": "menu:stats", "style": "success"}],
        [{"text": "🏆 Results & Accuracy", "callback_data": "menu:results", "style": "primary"}, {"text": "💎 JOIN VIP", "callback_data": "vip:plans", "style": "danger"}],
        [{"text": "🌍 International VIP & Crypto", "callback_data": "menu:vip_intl", "style": "primary"}, {"text": "💳 My Subscription", "callback_data": "menu:subscription", "style": "success"}],
        [{"text": "🛍️ Shop Marketplace", "callback_data": "shop:home", "style": "success"}],
        [{"text": "💳 Kenyan Wallet", "callback_data": "wallet:home", "style": "success"}],
        [{"text": "🗺️ Country & Currency", "callback_data": "menu:country", "style": "primary"}, {"text": "📢 Join Channel", "url": ch_url, "style": "primary"}],
        [{"text": "💬 Contact Admin", "callback_data": "menu:contact", "style": "success"}, portal_btn],
    ]
    if user_id and is_admin(user_id):
        rows.append([{"text": "⚡ ADMIN DASHBOARD", "callback_data": "admin:home", "style": "danger"}])
    return {"inline_keyboard": rows}


def country_welcome_keyboard():
    return {"inline_keyboard": [
        [{"text": "🌍 Detect My Country", "callback_data": "country:detect_ask", "style": "primary"}],
        [{"text": "🗺️ Select Country Manually", "callback_data": "country:manual", "style": "success"}],
        [{"text": "🌍 International Global ($ USD / Crypto)", "callback_data": "country:confirm:INTL", "style": "danger"}],
        [{"text": "⏭️ Continue to Free Features", "callback_data": "menu:home"}],
    ]}


def country_manual_keyboard():
    items = list(COUNTRIES.items())
    rows = [[{"text": f"{v['flag']} {v['name']} ({v['currency']})", "callback_data": f"country:pick:{k}", "style": "primary"} for k, v in items[i:i + 2]] for i in range(0, len(items), 2)]
    rows.append([{"text": "💱 Change Currency Only", "callback_data": "currency:menu", "style": "success"}])
    rows.append([{"text": "🏠 Main Menu", "callback_data": "menu:home"}])
    return {"inline_keyboard": rows}


def currency_manual_keyboard():
    items = list(CURRENCIES.keys())
    rows = [[{"text": f"💱 {c}", "callback_data": f"currency:set:{c}", "style": "primary"} for c in items[i:i + 3]] for i in range(0, len(items), 3)]
    rows.append([{"text": "⬅️ Back", "callback_data": "menu:country"}])
    return {"inline_keyboard": rows}


def local_plans_keyboard(disp_curr="KES", user_id=None):
    rows = []
    if flexible_vip_config()["enabled"]:
        rows.append([{"text": "💳 Choose Your VIP Amount · M-Pesa", "callback_data": "vip:flex_start", "style": "danger"}])
    rows.append([{"text": "🌍 Switch to International Plans ($ USD)", "callback_data": "menu:vip_intl", "style": "primary"}])
    rows.append([{"text": "🏠 Main Menu", "callback_data": "menu:home"}])
    return {"inline_keyboard": rows}


def intl_plans_keyboard(disp_curr="USD", user_id=None):
    rows = []
    for p in get_all_intl_plans(only_active=True):
        dur = "Lifetime" if p["is_lifetime"] else f"{p['days']}d"
        ov = country_price_override(user_id, "intl_plan", p["name"])
        p_str = country_price_display(ov["amount"], ov["currency"]) if ov else format_usd_price(p["price_usd"], disp_curr)[0]
        rows.append([{"text": f"🌍 {p['title']} ({dur}) — {p_str}", "callback_data": f"iplan:{p['name']}", "style": "success"}])
    if flexible_vip_config()["enabled"]:
        rows.append([{"text": "🇰🇪 Flexible M-Pesa VIP · KSh", "callback_data": "vip:flex_start", "style": "danger"}])
    rows.append([{"text": "🇰🇪 Switch to East Africa Local Plans", "callback_data": "menu:vip_local", "style": "primary"}])
    rows.append([{"text": "🏠 Main Menu", "callback_data": "menu:home"}])
    return {"inline_keyboard": rows}


def get_reaction_counts(msg_id):
    counts = {e: 0 for e in REACTION_EMOJIS}
    if not msg_id:
        return counts
    with connect_db() as db:
        # Starting figures are stored per post; actual member reactions are added on top.
        for r in db.execute("SELECT emoji, baseline_count FROM post_reaction_baselines WHERE channel_msg_id=?", (msg_id,)).fetchall():
            if r["emoji"] in counts:
                counts[r["emoji"]] = int(r["baseline_count"])
        for r in db.execute("SELECT emoji, COUNT(*) AS cnt FROM post_reactions WHERE channel_msg_id=? GROUP BY emoji", (msg_id,)).fetchall():
            if r["emoji"] in counts:
                counts[r["emoji"]] += int(r["cnt"])
    activity_additions = get_reaction_activity_additions(msg_id)
    for index, emoji in enumerate(REACTION_EMOJIS):
        counts[emoji] += activity_additions[index]
    return counts


def get_post_activity_count(msg_id):
    if not msg_id:
        return 0
    with connect_db() as db:
        row = db.execute("SELECT activity_count FROM post_activity_counters WHERE channel_msg_id=?", (int(msg_id),)).fetchone()
    return int(row["activity_count"]) if row else 0


def get_reaction_activity_additions(msg_id):
    """Distribute cumulative activity additions evenly across the six emoji counters."""
    if not msg_id:
        return [0] * len(REACTION_EMOJIS)
    with connect_db() as db:
        row = db.execute(
            "SELECT activity_count FROM post_reaction_activity WHERE channel_msg_id=?",
            (int(msg_id),),
        ).fetchone()
    total = max(0, int(row["activity_count"])) if row else 0
    each, remainder = divmod(total, len(REACTION_EMOJIS))
    return [each + (1 if index < remainder else 0) for index in range(len(REACTION_EMOJIS))]


def exclude_post_from_reactions(msg_id, reason="sticker"):
    """Persistently block reactions/activity for a message (especially stickers)."""
    with connect_db() as db:
        db.execute(
            "INSERT INTO reaction_exclusions(channel_msg_id,reason,created_at) VALUES(?,?,?) "
            "ON CONFLICT(channel_msg_id) DO UPDATE SET reason=excluded.reason",
            (int(msg_id), str(reason)[:80], utcnow().isoformat()),
        )
        db.execute("UPDATE channel_posts SET include_reactions=0 WHERE channel_msg_id=?", (int(msg_id),))
        db.execute("DELETE FROM reaction_keyboard_jobs WHERE channel_msg_id=?", (int(msg_id),))


def save_channel_post_meta(msg_id, btn_ids, reacts, footer, channel_id=None):
    with connect_db() as db:
        db.execute("INSERT INTO channel_posts(channel_msg_id,button_ids,include_reactions,include_footer,created_at,channel_id) VALUES(?,?,?,?,?,?) ON CONFLICT(channel_msg_id) DO UPDATE SET button_ids=excluded.button_ids, include_reactions=excluded.include_reactions, include_footer=excluded.include_footer, channel_id=excluded.channel_id", (int(msg_id), json.dumps([int(x) for x in (btn_ids or [])]), 1 if reacts else 0, 1 if footer else 0, utcnow().isoformat(), str(channel_id or "")))
        if reacts:
            for emoji in REACTION_EMOJIS:
                db.execute("INSERT INTO post_reaction_baselines(channel_msg_id,emoji,baseline_count) VALUES(?,?,?) ON CONFLICT(channel_msg_id,emoji) DO NOTHING", (int(msg_id), emoji, 301 + secrets.randbelow(600)))
            db.execute("INSERT INTO post_activity_counters(channel_msg_id,activity_count) VALUES(?,0) ON CONFLICT(channel_msg_id) DO NOTHING", (int(msg_id),))
            db.execute("INSERT INTO post_reaction_activity(channel_msg_id,activity_count) VALUES(?,0) ON CONFLICT(channel_msg_id) DO NOTHING", (int(msg_id),))


def channel_post_keyboard(channel_msg_id=None, selected_btn_ids=None, include_footer=True, include_reactions=True, reaction_target_id=None):
    if channel_msg_id and selected_btn_ids is None:
        with connect_db() as db:
            meta = db.execute("SELECT * FROM channel_posts WHERE channel_msg_id=?", (int(channel_msg_id),)).fetchone()
        if meta:
            selected_btn_ids = json.loads(meta["button_ids"]) if meta["button_ids"] else []
            include_reactions, include_footer = bool(meta["include_reactions"]), bool(meta["include_footer"])

    contact_url = get_setting("admin_contact_url", f"https://t.me/{BRAND_TAG.lstrip('@')}")
    join_url = f"https://t.me/{bot_username}?start=vip" if bot_username else contact_url
    website_url = get_website_url()
    rows = []
    if include_reactions:
        counts = get_reaction_counts(channel_msg_id)
        rows.append([{"text": f"{e} {counts[e]}", "callback_data": f"react:{i}:{int(reaction_target_id)}" if reaction_target_id else f"react:{i}"} for i, e in enumerate(REACTION_EMOJIS[:3])])
        rows.append([{"text": f"{e} {counts[e]}", "callback_data": f"react:{i + 3}:{int(reaction_target_id)}" if reaction_target_id else f"react:{i + 3}"} for i, e in enumerate(REACTION_EMOJIS[3:])])
    if selected_btn_ids:
        with connect_db() as db:
            ph = ",".join(["?"] * len(selected_btn_ids))
            btns = db.execute(f"SELECT * FROM custom_buttons WHERE id IN ({ph}) AND is_active=1 ORDER BY id", tuple(int(x) for x in selected_btn_ids)).fetchall()
        bmap = {int(b["id"]): b for b in btns}
        for bid in selected_btn_ids:
            b = bmap.get(int(bid))
            if not b:
                continue
            st = b["style"] if b["style"] in BUTTON_STYLES else "primary"
            turl = b["url"] if (b["button_type"] == "URL" and b["url"]) else (f"https://t.me/{bot_username}?start=btn_{b['id']}" if bot_username else contact_url)
            rows.append([{"text": b["label"], "url": turl, "style": st}])
    if include_footer:
        rows.append([{"text": "👑 JOIN VIP NOW", "url": join_url, "style": "danger"}, {"text": "💬 Contact Admin", "url": contact_url, "style": "success"}])
        if website_url:
            short_dom = re.sub(r"^https?://", "", website_url).rstrip("/")
            rows.append([{"text": f"🌐 {short_dom}", "url": website_url, "style": "primary"}])
    return {"inline_keyboard": rows} if rows else None


def admin_keyboard(user_id):
    if not is_admin(user_id):
        return {"inline_keyboard": []}
    return {"inline_keyboard": [
        [{"text": "📊 Dashboard", "callback_data": "admin:stats", "style": "primary"},
         {"text": "👥 VIP Members", "callback_data": "admin:users", "style": "success"}],
        [{"text": "👑 Membership Management", "callback_data": "admin:section:membership", "style": "danger"},
         {"text": "🧾 Payments", "callback_data": "admin:section:payments", "style": "success"}],
        [{"text": "💰 Revenue", "callback_data": "admin:stats", "style": "success"},
         {"text": "🤝 Affiliates", "callback_data": "admin:affiliates", "style": "primary"}],
        [{"text": "⚽ Prediction Results", "callback_data": "admin:matches", "style": "success"},
         {"text": "🗃️ Prediction Archives", "callback_data": "admin:archives", "style": "primary"}],
        [{"text": "📢 VIP Announcements", "callback_data": "admin:section:announcements", "style": "danger"},
         {"text": "🎁 Loyalty Programme", "callback_data": "admin:section:loyalty", "style": "success"}],
        [{"text": "🛡️ Fraud Alerts", "callback_data": "admin:fraud", "style": "danger"},
         {"text": "📜 Admin Activity", "callback_data": "admin:audit", "style": "primary"}],
        [{"text": "🩺 System Health", "callback_data": "admin:system_health", "style": "success"},
         {"text": "⚙️ Settings", "callback_data": "admin:section:settings", "style": "primary"}],
        [{"text": "🏠 Main Menu", "callback_data": "menu:home"}],
    ]}


async def show_admin_section(chat_id, user_id, section, message_id=None):
    if not is_admin_private_chat(user_id, chat_id):
        return
    sections = {
        "membership": (
            "👑 <b>MEMBERSHIP MANAGEMENT</b>",
            [
                [{"text": "👥 VIP Subscription Manager", "callback_data": "admin:vip_manager"}],
                [{"text": "💳 Flexible VIP Payments & Passes", "callback_data": "admin:flexvip"}],
                [{"text": "💎 VIP Plans & Pricing", "callback_data": "admin:vip_settings"}],
                [{"text": "🇰🇪 Local Plans", "callback_data": "admin:packages"},
                 {"text": "🌍 International Plans", "callback_data": "admin:intl_packages"}],
                [{"text": "📌 Publish / Pin JOIN VIP", "callback_data": "admin:pin_access"}],
            ],
        ),
        "payments": (
            "🧾 <b>PAYMENTS</b>",
            [
                [{"text": "🧾 Payments & Orders", "callback_data": "admin:transactions"}],
                [{"text": "💳 Customer Wallets", "callback_data": "admin:wallets"}],
                [{"text": "🩺 PayHero Diagnostics", "callback_data": "admin:payhero_diag"}],
                [{"text": "🪙 CryptAPI Settings", "callback_data": "admin:cryptapi"}],
                [{"text": "📥 Export Orders", "callback_data": "admin:export"}],
            ],
        ),
        "announcements": (
            "📢 <b>VIP ANNOUNCEMENTS</b>",
            [
                [{"text": "💎 Post to VIP Channel", "callback_data": "admin:post_vip_channel"}],
                [{"text": "📢 VIP Promotion", "callback_data": "admin:post"}],
                [{"text": "📣 Member Broadcast", "callback_data": "admin:broadcast"}],
                [{"text": "📝 Main Channel Post", "callback_data": "admin:post_channel"}],
                [{"text": "🎛️ Manage Channel Buttons", "callback_data": "admin:buttons"}],
            ],
        ),
        "loyalty": (
            "🎁 <b>LOYALTY PROGRAMME</b>",
            [
                [{"text": "🤝 Referral / Affiliate Activity", "callback_data": "admin:affiliates"}],
                [{"text": "💳 Member Wallets", "callback_data": "admin:wallets"}],
                [{"text": "🛍️ Marketplace Products", "callback_data": "admin:shop_products"}],
                [{"text": "📦 Marketplace Orders", "callback_data": "admin:shop_orders"}],
                [{"text": "🎧 Support Inbox", "callback_data": "admin:support"}],
            ],
        ),
        "settings": (
            "⚙️ <b>SETTINGS</b>",
            [
                [{"text": "📡 Channels & Payment Settings", "callback_data": "admin:channels"}],
                [{"text": "🌐 Country-Specific Pricing", "callback_data": "admin:country_prices"}],
                [{"text": "🎛️ Channel Buttons & Tickets", "callback_data": "admin:buttons"}],
                [{"text": "🇰🇪 Local VIP Plans", "callback_data": "admin:packages"},
                 {"text": "🌍 International Plans", "callback_data": "admin:intl_packages"}],
                [{"text": "⏱️ Reaction Activity Setting", "callback_data": "admin:reaction_activity"}],
            ],
        ),
    }
    selected = sections.get(section)
    if not selected:
        await show_admin_dashboard(chat_id, user_id, message_id)
        return
    title, rows = selected
    rows = list(rows)
    rows.append([{"text": "⬅️ Admin Dashboard", "callback_data": "admin:home"}])
    await edit_or_send(
        chat_id, message_id, title, {"inline_keyboard": rows}
    )


def payhero_headers():
    if PAYHERO_API_USERNAME and PAYHERO_API_PASSWORD and not PAYHERO_AUTH_TOKEN:
        raw_c = f"{PAYHERO_API_USERNAME}:{PAYHERO_API_PASSWORD}".encode("utf-8")
        return {"Authorization": "Basic " + base64.b64encode(raw_c).decode("utf-8"), "Content-Type": "application/json"}
    tok = re.sub(r"^(basic|bearer)\s+", "", PAYHERO_AUTH_TOKEN.strip().strip('"').strip("'").strip(), flags=re.IGNORECASE).strip()
    auth = f"Basic {base64.b64encode(tok.encode('utf-8')).decode('utf-8')}" if ":" in tok else f"Basic {tok}"
    return {"Authorization": auth, "Content-Type": "application/json"}


def normalize_phone(phone):
    p = re.sub(r"[\s+\-()]", "", phone)
    if p.startswith("2540") and len(p) == 13:
        p = "0" + p[4:]
    elif p.startswith("254") and len(p) == 12:
        p = "0" + p[3:]
    elif (p.startswith("7") or p.startswith("1")) and len(p) == 9:
        p = "0" + p
    return p if re.fullmatch(r"0[17]\d{8}", p) else None


def recent_stk_cooldown_remaining(user_id):
    with connect_db() as db:
        last = db.execute("SELECT created_at FROM orders WHERE user_id=? AND provider='mpesa' ORDER BY created_at DESC LIMIT 1", (user_id,)).fetchone()
    return max(0, int(STK_COOLDOWN_SECONDS - (utcnow() - parse_utc(last["created_at"])).total_seconds())) if last else 0


async def send_manual_till_fallback(user_id, ext_ref, title, amount, reason=""):
    till = get_setting("mpesa_till_number", DEFAULT_MPESA_TILL)
    with connect_db() as db:
        db.execute("UPDATE orders SET provider='mpesa_till', status='PENDING_PROOF' WHERE external_ref=?", (ext_ref,))
    set_session(user_id, "WAIT_PAYMENT_PROOF", ext_ref)
    pre = f"⚠️ <i>{html_escape(reason)}</i>\n\n" if reason else ""
    await send_message(user_id, f"{pre}🏪 <b>M-PESA TILL {html_escape(till)}</b>\n🎫 <b>{html_escape(title)}</b> | 💰 <b>KES {int(amount):,}</b>\n🔗 Ref: <code>{ext_ref}</code>\n\nPay via <b>Lipa na M-Pesa → Buy Goods ({html_escape(till)})</b> then send your screenshot or PDF receipt here!", {"inline_keyboard": [[{"text": "📸 Send Screenshot / PDF", "callback_data": f"proof:{ext_ref}", "style": "success"}], [{"text": f"💬 Contact {BRAND_TAG}", "url": get_setting("admin_contact_url"), "style": "primary"}], [{"text": "🏠 Main Menu", "callback_data": "menu:home"}]]})


async def create_manual_order_and_prompt(user_id, offer_key, method_key):
    offer = resolve_offer(offer_key, user_id)
    if not offer:
        await send_message(user_id, "⚠️ Selected item unavailable.")
        return
    prefs = get_user_prefs(user_id)
    if offer.get("country_override"):
        disp = country_price_display(offer["country_amount"], offer["country_currency"])
        if offer["scope"] == "INTL":
            amt_kes, amt_usd, curr = 0, float(offer["price_usd"]), "USD"
        else:
            amt_kes, amt_usd, curr = int(round(offer["country_amount"])), 0.0, offer["country_currency"]
    elif offer["scope"] == "INTL":
        disp, _ = format_usd_price(offer["price_usd"], prefs["currency"] if prefs["is_intl"] else "USD")
        amt_kes, amt_usd, curr = 0, float(offer["price_usd"]), "USD"
    else:
        disp, _ = format_converted_price(offer["price"], prefs["currency"])
        amt_kes, amt_usd, curr = int(offer["price"]), 0.0, prefs["currency"]

    ext_ref = "MAN" + secrets.token_hex(6).upper()
    with connect_db() as db:
        db.execute("INSERT INTO orders(external_ref,user_id,plan,amount,amount_usd,market_scope,currency,local_amount,phone,provider,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (ext_ref, user_id, offer["key"], amt_kes, amt_usd, offer["scope"], curr, disp, method_key, method_key, "PENDING_PROOF", utcnow().isoformat()))
    set_session(user_id, "WAIT_PAYMENT_PROOF", ext_ref)
    if method_key == "mpesa_till":
        await send_manual_till_fallback(user_id, ext_ref, offer["title"], amt_kes)
        return
    if method_key == "airtel":
        airtel = get_setting("airtel_money_number", DEFAULT_AIRTEL_NUMBER)
        await send_message(user_id, f"🔴 <b>AIRTEL MONEY</b>\n🎫 <b>{html_escape(offer['title'])}</b> | 💰 <b>{html_escape(disp)}</b>\n📞 Number: <code>{html_escape(airtel)}</code> | 🔗 Ref: <code>{ext_ref}</code>\n\nSend screenshot/PDF receipt here after paying!", {"inline_keyboard": [[{"text": "📸 Send Screenshot / PDF", "callback_data": f"proof:{ext_ref}", "style": "success"}], [{"text": "🏠 Main Menu", "callback_data": "menu:home"}]]})
        return
    await send_message(user_id, f"🌍 <b>INTERNATIONAL PAYMENT</b>\n🎫 <b>{html_escape(offer['title'])}</b> | 💰 <b>{html_escape(disp)}</b>\n🔗 Ref: <code>{ext_ref}</code>\n\n{html_escape(get_setting('intl_payment_note'))}\n\nSend screenshot/PDF receipt here after paying!", {"inline_keyboard": [[{"text": f"💬 Contact {BRAND_TAG}", "url": get_setting("admin_contact_url"), "style": "primary"}], [{"text": "📸 Send Screenshot / PDF", "callback_data": f"proof:{ext_ref}", "style": "success"}], [{"text": "🏠 Main Menu", "callback_data": "menu:home"}]]})


def _extract_payhero_channels(ch_data):
    if isinstance(ch_data, list):
        return ch_data
    if isinstance(ch_data, dict):
        return ch_data.get("payment_channels") or ch_data.get("channels") or ch_data.get("data") or []
    return []


async def fetch_payhero_diagnostics():
    client = await get_http()
    hdrs = payhero_headers()

    async def get_ep(path, params=None):
        try:
            r = await client.get(PAYHERO_URL + path, headers=hdrs, params=params or {}, timeout=15)
            return {"status": r.status_code, "data": r.json() if "application/json" in r.headers.get("content-type", "") else r.text[:300]}
        except Exception as e:
            return {"status": 0, "error": str(e)}

    ch_res, wal_res = await asyncio.gather(get_ep("/payment_channels"), get_ep("/wallets", {"wallet_type": "service_wallet"}))
    return {"channels": ch_res, "wallet": wal_res}


async def start_mpesa_payment(user_id, offer_key, phone, notify_telegram=True):
    offer = resolve_offer(offer_key, user_id)
    if not offer or offer["scope"] != "LOCAL":
        if notify_telegram:
            await send_message(user_id, "⚠️ Selected item unavailable for M-Pesa.")
        return {"ok": False}
    wait_sec = recent_stk_cooldown_remaining(user_id)
    if wait_sec > 0:
        if notify_telegram:
            await send_message(user_id, f"⏳ Please wait {wait_sec}s before another STK request.")
        return {"ok": False}

    ext_ref = "PTE" + secrets.token_hex(7).upper()
    amount = max(1, int(offer["price"]))
    raw_ch = get_setting("payhero_channel_id", PAYHERO_CHANNEL_ID)
    ph_ch = int(raw_ch if str(raw_ch).isdigit() else PAYHERO_CHANNEL_ID)
    u = get_user(user_id)
    cname = (u["first_name"] if u and u["first_name"] else "Member")[:40]
    with connect_db() as db:
        db.execute("INSERT INTO orders(external_ref,user_id,plan,amount,amount_usd,market_scope,currency,local_amount,phone,provider,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (ext_ref, user_id, offer["key"], amount, 0.0, "LOCAL", "KES", f"KES {amount:,}", phone, "mpesa", "PENDING", utcnow().isoformat()))

    cb_url = PAYHERO_CALLBACK_URL or (PUBLIC_URL.rstrip("/") + "/payhero/callback")
    payload = {"amount": amount, "phone_number": phone, "channel_id": ph_ch, "provider": "m-pesa", "external_reference": ext_ref, "customer_name": cname, "callback_url": cb_url}
    if PAYHERO_CREDENTIAL_ID:
        payload["credential_id"] = PAYHERO_CREDENTIAL_ID
    client = await get_http()
    try:
        resp = await client.post(PAYHERO_URL + "/payments", headers=payhero_headers(), json=payload)
        res = resp.json() if "application/json" in resp.headers.get("content-type", "") else {"raw": resp.text[:300]}

        if resp.status_code == 404:
            try:
                chr_r = await client.get(PAYHERO_URL + "/payment_channels", headers=payhero_headers(), params={"is_active": "true"}, timeout=12)
                if chr_r.status_code == 200:
                    chs = [c for c in _extract_payhero_channels(chr_r.json()) if c.get("is_active", True)]
                    till_no = get_setting("mpesa_till_number", DEFAULT_MPESA_TILL)
                    pk = next((c for c in chs if str(c.get("short_code", "")) == str(till_no)), None) or (chs[0] if len(chs) == 1 else None)
                    if pk and pk.get("id") and int(pk["id"]) != ph_ch:
                        ph_ch = int(pk["id"])
                        set_setting("payhero_channel_id", str(ph_ch))
                        payload["channel_id"] = ph_ch
                        resp = await client.post(PAYHERO_URL + "/payments", headers=payhero_headers(), json=payload)
                        res = resp.json() if "application/json" in resp.headers.get("content-type", "") else {"raw": resp.text[:300]}
            except Exception:
                pass

        if not ((resp.status_code in (200, 201)) and (res.get("success") or res.get("reference"))):
            err = res.get("error_message") or res.get("message") or str(res)[:200]
            asyncio.create_task(send_message(ADMIN_USER_ID, f"⚠️ <b>PayHero STK Failed (HTTP {resp.status_code})</b>\nChannel tried: <code>{ph_ch}</code> | <code>{html_escape(str(err))}</code>\n👉 Tap <b>Admin → Settings → 🩺 Test PayHero & Channels</b>."))
            if notify_telegram:
                await send_manual_till_fallback(user_id, ext_ref, offer["title"], amount, f"STK Push unavailable — use Manual Till {get_setting('mpesa_till_number', DEFAULT_MPESA_TILL)}!")
            return {"ok": False}

        ref = res.get("reference")
        cid = res.get("CheckoutRequestID") or res.get("checkout_request_id")
        if not ref:
            if notify_telegram:
                await send_manual_till_fallback(user_id, ext_ref, offer["title"], amount, f"STK Push unavailable — use Manual Till {get_setting('mpesa_till_number', DEFAULT_MPESA_TILL)}!")
            return {"ok": False}

        with connect_db() as db:
            db.execute("UPDATE orders SET payhero_reference=?, checkout_id=? WHERE external_ref=?", (ref, cid, ext_ref))
        till = get_setting("mpesa_till_number", DEFAULT_MPESA_TILL)
        if notify_telegram:
            await send_message(user_id, f"📲 <b>M-PESA STK PUSH SENT!</b>\n🎫 <b>{html_escape(offer['title'])}</b> — <b>KES {amount:,}</b>\n📞 <code>{html_escape(phone)}</code> | 🔗 <code>{ext_ref}</code>\n🔐 Enter your M-Pesa PIN.", {"inline_keyboard": [[{"text": "🔄 Verify Payment", "callback_data": f"verify:{ext_ref}", "style": "success"}], [{"text": f"🏪 Use Till {till}", "callback_data": f"manualtill:{ext_ref}", "style": "primary"}], [{"text": "📸 Upload Screenshot", "callback_data": f"proof:{ext_ref}", "style": "primary"}], [{"text": "🏠 Main Menu", "callback_data": "menu:home"}]]})
        return {"ok": True, "external_ref": ext_ref}
    except Exception:
        if notify_telegram:
            await send_manual_till_fallback(user_id, ext_ref, offer["title"], amount, f"STK Push timed out — use Manual Till {get_setting('mpesa_till_number', DEFAULT_MPESA_TILL)}!")
        return {"ok": False}


async def verify_payhero_transaction(ref):
    r = await (await get_http()).get(PAYHERO_URL + "/transaction-status", headers=payhero_headers(), params={"reference": ref})
    r.raise_for_status()
    return r.json()


def flexible_vip_config():
    defaults = {"enabled": "1", "minimum": "100", "weekly_price": "2000"}
    values = {
        "enabled": get_setting("vip_flexible_enabled", defaults["enabled"]),
        "minimum": get_setting("vip_flexible_min_amount", defaults["minimum"]),
        "weekly_price": get_setting("vip_weekly_price_kes", defaults["weekly_price"]),
    }
    try:
        values["minimum"] = str(max(100, int(values["minimum"])))
        values["weekly_price"] = str(max(1, int(values["weekly_price"])))
    except (TypeError, ValueError):
        log.exception("Invalid flexible VIP pricing configuration; using defaults")
        values["minimum"], values["weekly_price"] = defaults["minimum"], defaults["weekly_price"]
    values["enabled"] = "1" if str(values["enabled"]) == "1" else "0"
    return {
        "enabled": values["enabled"] == "1",
        "minimum": int(values["minimum"]),
        "weekly_price": int(values["weekly_price"]),
    }


def _create_flexible_vip_pass(db, user_id, amount, payment_ref, transaction_ref,
                              duration, source="PAYHERO"):
    now = utcnow()
    now_iso = now.isoformat()
    duration_seconds = int(duration.total_seconds())
    db.execute(
        "INSERT INTO subscriptions(user_id,plan,expires_at,status,is_lifetime,reminded,manual_grant,grace_until) "
        "VALUES(?,?,?,'ACTIVE',0,0,?,NULL) ON CONFLICT(user_id) DO NOTHING",
        (int(user_id), "vip_flexible", now_iso, 1 if source == "MANUAL" else 0),
    )
    lock_clause = " FOR UPDATE" if USE_POSTGRES else ""
    subscription = db.execute(
        "SELECT * FROM subscriptions WHERE user_id=?" + lock_clause, (int(user_id),)
    ).fetchone()
    is_lifetime = bool(subscription["is_lifetime"])
    current_expiry = parse_utc(subscription["expires_at"])
    start = max(now, current_expiry) if (
        subscription["status"] == "ACTIVE" and not is_lifetime and current_expiry > now
    ) else now
    expires = start + duration
    if is_lifetime:
        subscription_expiry = subscription["expires_at"]
        subscription_plan = subscription["plan"]
    else:
        subscription_expiry = expires.isoformat()
        subscription_plan = "vip_flexible"
        db.execute(
            "UPDATE subscriptions SET plan=?,expires_at=?,status='ACTIVE',is_lifetime=0,reminded=0,"
            "manual_grant=?,grace_until=NULL WHERE user_id=?",
            (subscription_plan, subscription_expiry, 1 if source == "MANUAL" else 0, int(user_id)),
        )
    linked = db.execute(
        "SELECT id FROM web_users WHERE telegram_user_id=?", (int(user_id),)
    ).fetchone()
    if linked:
        db.execute(
            "INSERT INTO web_entitlements(web_user_id,plan,expires_at,is_lifetime,updated_at) "
            "VALUES(?,?,?,?,?) ON CONFLICT(web_user_id) DO UPDATE SET plan=excluded.plan,"
            "expires_at=excluded.expires_at,is_lifetime=excluded.is_lifetime,updated_at=excluded.updated_at",
            (linked["id"], subscription_plan, subscription_expiry,
             1 if is_lifetime else 0, now_iso),
        )
    pass_id = "PTEVIP-" + secrets.token_hex(8).upper()
    pass_code = "PTE-" + secrets.token_urlsafe(24)
    db.execute(
        "INSERT INTO vip_passes(pass_id,pass_code,user_id,payment_ref,provider_transaction_ref,amount_kes,"
        "duration_seconds,activated_at,expires_at,status,source) VALUES(?,?,?,?,?,?,?,?,?,'UNUSED',?)",
        (pass_id, pass_code, int(user_id), payment_ref, transaction_ref, int(amount),
         duration_seconds, now_iso, expires.isoformat(), source),
    )
    return {
        "pass_id": pass_id,
        "pass_code": pass_code,
        "user_id": int(user_id),
        "payment_ref": payment_ref,
        "amount_kes": int(amount),
        "duration": duration,
        "activated_at": now_iso,
        "expires_at": expires.isoformat(),
        "status": "UNUSED",
    }


def _record_verified_flexible_vip_payment(external_ref, transaction_ref, paid_at):
    with connect_db() as db:
        payment = db.execute(
            "SELECT * FROM vip_flexible_payments WHERE external_ref=?", (external_ref,)
        ).fetchone()
        if not payment:
            return None, False
        existing_pass = db.execute(
            "SELECT * FROM vip_passes WHERE payment_ref=?", (external_ref,)
        ).fetchone()
        if payment["status"] == "PAID":
            return existing_pass, False
        if payment["status"] != "PENDING":
            return None, False
        if not claim_payment_reference(
            db, transaction_ref, external_ref, int(payment["user_id"])
        ):
            db.execute(
                "UPDATE vip_flexible_payments SET status='FAILED',failure_reason=? "
                "WHERE external_ref=? AND status='PENDING'",
                ("Payment reference requires administrator review", external_ref),
            )
            return None, False
        changed = db.execute(
            "UPDATE vip_flexible_payments SET status='PAID',paid_at=?,provider_transaction_ref=? "
            "WHERE external_ref=? AND status='PENDING'",
            (paid_at, transaction_ref, external_ref),
        ).rowcount
        if not changed:
            return db.execute(
                "SELECT * FROM vip_passes WHERE payment_ref=?", (external_ref,)
            ).fetchone(), False
        duration = flexible_vip_duration(
            int(payment["amount_kes"]), int(payment["weekly_price_kes"])
        )
        vip_pass = _create_flexible_vip_pass(
            db, int(payment["user_id"]), int(payment["amount_kes"]), external_ref,
            transaction_ref, duration,
        )
        return vip_pass, True


async def deliver_flexible_vip_pass(pass_id):
    now = utcnow()
    claim_time = now.isoformat()
    stale_claim = (now - timedelta(minutes=5)).isoformat()
    with connect_db() as db:
        claimed = db.execute(
            "UPDATE vip_passes SET notification_claimed_at=? WHERE pass_id=? "
            "AND status IN ('UNUSED','USED') AND notification_sent_at IS NULL "
            "AND expires_at>? AND (notification_claimed_at IS NULL OR notification_claimed_at<?)",
            (claim_time, pass_id, claim_time, stale_claim),
        ).rowcount
        if not claimed:
            return False
        vip_pass = db.execute(
            "SELECT * FROM vip_passes WHERE pass_id=?", (pass_id,)
        ).fetchone()
    try:
        vip_chat = get_setting("vip_channel_id", VIP_CHANNEL_ID)
        try:
            await telegram("unbanChatMember", {
                "chat_id": vip_chat, "user_id": int(vip_pass["user_id"]),
                "only_if_banned": True,
            })
        except Exception:
            log.exception("Could not clear previous VIP ban for user %s", vip_pass["user_id"])
        invite_link = vip_pass["invitation_link"]
        if not invite_link:
            invite = await telegram("createChatInviteLink", {
                "chat_id": vip_chat,
                "member_limit": 1,
                "name": f"Prime Tips {vip_pass['user_id']}",
                "expire_date": int(parse_utc(vip_pass["expires_at"]).timestamp()),
            })
            invite_link = invite["invite_link"]
            with connect_db() as db:
                db.execute(
                    "UPDATE vip_passes SET invitation_link=? WHERE pass_id=? "
                    "AND invitation_link IS NULL",
                    (invite_link, pass_id),
                )
                vip_pass = db.execute(
                    "SELECT * FROM vip_passes WHERE pass_id=?", (pass_id,)
                ).fetchone()
                invite_link = vip_pass["invitation_link"]
        prefs = get_user_prefs(int(vip_pass["user_id"]))
        duration = timedelta(seconds=int(vip_pass["duration_seconds"]))
        expiry_text = format_local_time(vip_pass["expires_at"], prefs["tz"])
        activated_text = format_local_time(vip_pass["activated_at"], prefs["tz"])
        payment_ref = vip_pass["provider_transaction_ref"] or vip_pass["payment_ref"] or "MANUAL"
        amount_text = f"KSh {int(vip_pass['amount_kes']):,}" if int(vip_pass["amount_kes"]) else "Manual grant"
        message = (
            "✅ <b>YOUR VIP PASS IS READY</b>\n\n"
            f"Amount Paid: <b>{amount_text}</b>\n"
            f"VIP Duration: <b>{html_escape(format_vip_duration(duration))}</b>\n"
            f"Pass ID: <code>{html_escape(vip_pass['pass_id'])}</code>\n"
            f"Pass Code: <code>{html_escape(vip_pass['pass_code'])}</code>\n"
            f"Payment Reference: <code>{html_escape(payment_ref)}</code>\n"
            f"Activated: <b>{html_escape(activated_text)}</b>\n"
            f"Expires: <b>{html_escape(expiry_text)}</b>\n\n"
            "Your PRIME TIPS EMPIRE VIP access is now active!"
        )
        await send_message(
            int(vip_pass["user_id"]), message,
            {"inline_keyboard": [[
                {"text": "👑 ENTER VIP CHANNEL", "url": invite_link, "style": "danger"}
            ], [{"text": "🏠 Main Menu", "callback_data": "menu:home"}]]},
        )
        with connect_db() as db:
            db.execute(
                "UPDATE vip_passes SET notification_sent_at=?,notification_claimed_at=NULL "
                "WHERE pass_id=? AND notification_sent_at IS NULL",
                (utcnow().isoformat(), pass_id),
            )
        return True
    except Exception:
        with connect_db() as db:
            db.execute(
                "UPDATE vip_passes SET notification_claimed_at=NULL WHERE pass_id=? "
                "AND notification_sent_at IS NULL",
                (pass_id,),
            )
        log.exception("Could not deliver flexible VIP pass %s; it will retry", pass_id)
        raise


async def process_flexible_vip_payhero_callback(payload):
    data = payload.get("response") if isinstance(payload.get("response"), dict) else payload
    external_ref = (
        data.get("ExternalReference") or data.get("external_reference")
        or payload.get("external_reference")
    )
    checkout_id = data.get("CheckoutRequestID") or data.get("checkout_request_id")
    payhero_ref = data.get("reference") or payload.get("reference")
    with connect_db() as db:
        payment = None
        if external_ref:
            payment = db.execute(
                "SELECT * FROM vip_flexible_payments WHERE external_ref=?", (external_ref,)
            ).fetchone()
        if not payment and checkout_id:
            payment = db.execute(
                "SELECT * FROM vip_flexible_payments WHERE checkout_id=?", (checkout_id,)
            ).fetchone()
        if not payment and payhero_ref:
            payment = db.execute(
                "SELECT * FROM vip_flexible_payments WHERE payhero_reference=?", (payhero_ref,)
            ).fetchone()
    if not payment:
        return False
    if payment["status"] == "PAID":
        vip_pass = None
        with connect_db() as db:
            vip_pass = db.execute(
                "SELECT pass_id FROM vip_passes WHERE payment_ref=?",
                (payment["external_ref"],),
            ).fetchone()
        if vip_pass:
            await deliver_flexible_vip_pass(vip_pass["pass_id"])
        return True
    if payment["status"] != "PENDING":
        return True
    if not payment["payhero_reference"]:
        return True

    verified = await verify_payhero_transaction(payment["payhero_reference"])
    provider_status = _extract_payhero_status(verified)
    if provider_status in ("FAILED", "CANCELLED", "CANCELED", "EXPIRED"):
        with connect_db() as db:
            failed = db.execute(
                "UPDATE vip_flexible_payments SET status='FAILED',failure_reason=? "
                "WHERE external_ref=? AND status='PENDING'",
                (provider_status, payment["external_ref"]),
            ).rowcount
        if failed:
            record_repeated_failed_payment_alert(int(payment["user_id"]))
            await send_message(
                int(payment["user_id"]),
                "❌ Your M-Pesa payment was not completed. No VIP pass was generated. "
                "You can start a new payment from JOIN VIP.",
            )
        return True
    if provider_status not in ("SUCCESS", "COMPLETED", "PAID"):
        return True

    supplied_amount = data.get("Amount")
    if supplied_amount is not None:
        try:
            callback_amount = Decimal(str(supplied_amount))
            if not callback_amount.is_finite() or callback_amount != Decimal(int(payment["amount_kes"])):
                log.warning("PayHero callback amount mismatch for %s", payment["external_ref"])
                return True
        except (InvalidOperation, ValueError, TypeError):
            log.warning("PayHero callback supplied an invalid amount for %s", payment["external_ref"])
            return True
    verified_data = verified.get("data") if isinstance(verified.get("data"), dict) else {}
    verified_amount = next(
        (verified.get(key, verified_data.get(key)) for key in
         ("amount", "Amount", "transaction_amount") if
         verified.get(key, verified_data.get(key)) is not None),
        None,
    )
    if verified_amount is not None:
        try:
            paid_amount = Decimal(str(verified_amount))
            if not paid_amount.is_finite() or paid_amount != Decimal(int(payment["amount_kes"])):
                log.warning("Verified PayHero amount mismatch for %s", payment["external_ref"])
                return True
        except (InvalidOperation, ValueError, TypeError):
            log.warning("PayHero verification returned an invalid amount for %s", payment["external_ref"])
            return True
    transaction_ref = (
        verified.get("provider_reference") or verified.get("transaction_reference")
        or verified_data.get("provider_reference")
        or data.get("MpesaReceiptNumber") or data.get("MPESA_Reference")
        or payment["payhero_reference"]
    )
    paid_at = utcnow().isoformat()
    vip_pass, created = _record_verified_flexible_vip_payment(
        payment["external_ref"], str(transaction_ref), paid_at
    )
    if vip_pass:
        await deliver_flexible_vip_pass(vip_pass["pass_id"])
    if created:
        await _pte_blessed_sms_send(
            f"PRIME TIPS EMPIRE: VIP PAYMENT RECEIVED\nPackage: Flexible VIP\nAmount: KES {payment['amount_kes']}\nCustomer ID: {payment['user_id']}\nReceipt: {transaction_ref}\nRef: {payment['external_ref']}"
        )
        try:
            await reward_referrer_if_eligible(int(payment["user_id"]))
        except Exception:
            log.exception("Could not reward referrer after flexible VIP payment %s", payment["external_ref"])
    return True


async def start_flexible_vip_payment(user_id, amount, phone):
    config = flexible_vip_config()
    if not config["enabled"]:
        await send_message(user_id, "⚠️ Flexible VIP payments are temporarily unavailable.")
        return False
    if amount < config["minimum"]:
        await send_message(user_id, f"⚠️ The minimum VIP payment is KSh {config['minimum']:,}.")
        return False
    try:
        flexible_vip_duration(amount, config["weekly_price"])
    except ValueError as exc:
        await send_message(user_id, f"⚠️ {html_escape(str(exc))}")
        return False
    wait_sec = recent_stk_cooldown_remaining(user_id)
    with connect_db() as db:
        recent = db.execute(
            "SELECT created_at FROM vip_flexible_payments WHERE user_id=? "
            "AND status='PENDING' ORDER BY created_at DESC LIMIT 1",
            (int(user_id),),
        ).fetchone()
    if recent:
        wait_sec = max(
            wait_sec,
            int(STK_COOLDOWN_SECONDS - (utcnow() - parse_utc(recent["created_at"])).total_seconds()),
        )
    if wait_sec > 0:
        await send_message(user_id, f"⏳ Please wait {wait_sec}s before another STK request.")
        return False
    raw_channel = get_setting("payhero_channel_id", PAYHERO_CHANNEL_ID)
    if not str(raw_channel or "").isdigit():
        await send_message(user_id, "⚠️ PayHero channel is not configured. Contact support.")
        return False
    external_ref = "PTEF" + secrets.token_hex(7).upper()
    user = get_user(user_id)
    customer_name = (user["first_name"] if user and user["first_name"] else "Member")[:40]
    created_at = utcnow().isoformat()
    with connect_db() as db:
        db.execute(
            "INSERT INTO vip_flexible_payments(external_ref,user_id,amount_kes,weekly_price_kes,phone,status,created_at) "
            "VALUES(?,?,?,?,?,'PENDING',?)",
            (external_ref, int(user_id), int(amount), config["weekly_price"], phone, created_at),
        )
    callback_url = PAYHERO_CALLBACK_URL or (PUBLIC_URL.rstrip("/") + "/payhero/callback")
    payload = {
        "amount": int(amount), "phone_number": phone, "channel_id": int(raw_channel),
        "provider": "m-pesa", "external_reference": external_ref,
        "customer_name": customer_name, "callback_url": callback_url,
    }
    if PAYHERO_CREDENTIAL_ID:
        payload["credential_id"] = PAYHERO_CREDENTIAL_ID
    try:
        response = await (await get_http()).post(
            PAYHERO_URL + "/payments", headers=payhero_headers(), json=payload
        )
        result = response.json() if "application/json" in response.headers.get("content-type", "") else {}
        reference = result.get("reference")
        if response.status_code not in (200, 201) or not reference:
            error = result.get("error_message") or result.get("message") or str(result)[:200]
            if 400 <= response.status_code < 500:
                with connect_db() as db:
                    db.execute(
                        "UPDATE vip_flexible_payments SET status='FAILED',failure_reason=? "
                        "WHERE external_ref=? AND status='PENDING'",
                        (str(error)[:300], external_ref),
                    )
                await send_message(user_id, "❌ PayHero could not start the payment. Please try again later.")
            else:
                await send_message(
                    user_id,
                    f"⚠️ PayHero's response was inconclusive (reference <code>{external_ref}</code>). "
                    "No VIP access is granted until payment verification. Please do not retry yet; "
                    "contact support if you do not receive an STK prompt.",
                )
            return False
        checkout_id = result.get("CheckoutRequestID") or result.get("checkout_request_id")
        with connect_db() as db:
            db.execute(
                "UPDATE vip_flexible_payments SET payhero_reference=?,checkout_id=? "
                "WHERE external_ref=? AND status='PENDING'",
                (reference, checkout_id, external_ref),
            )
        await send_message(
            user_id,
            f"📲 <b>M-PESA STK PUSH SENT</b>\nAmount: <b>KSh {amount:,}</b>\n"
            f"Phone: <code>{html_escape(phone)}</code>\nReference: "
            f"<code>{html_escape(external_ref)}</code>\n\nEnter your M-Pesa PIN. "
            "VIP access is granted only after PayHero confirms payment.",
            {"inline_keyboard": [[{
                "text": "🔄 Check Payment", "callback_data": f"vipflex:check:{external_ref}",
                "style": "success",
            }], [{"text": "🏠 Main Menu", "callback_data": "menu:home"}]]},
        )
        return True
    except Exception:
        log.exception("Flexible VIP STK request failed for %s", external_ref)
        await send_message(
            user_id,
            f"⚠️ PayHero's response was inconclusive (reference <code>{external_ref}</code>). "
            "No VIP access is granted until verification. Please do not retry yet; contact support.",
        )
        return False


async def flexible_vip_pass_worker():
    # Payment/pass recovery is still automatic, but polling less frequently
    # avoids waking the free database compute every 45 seconds.
    while True:
        await asyncio.sleep(180)
        try:
            with connect_db() as db:
                pending = db.execute(
                    "SELECT external_ref,payhero_reference FROM vip_flexible_payments "
                    "WHERE status='PENDING' AND payhero_reference IS NOT NULL "
                    "ORDER BY created_at LIMIT 50"
                ).fetchall()
                undelivered = db.execute(
                    "SELECT pass_id FROM vip_passes WHERE status IN ('UNUSED','USED') "
                    "AND notification_sent_at IS NULL AND expires_at>? "
                    "ORDER BY activated_at LIMIT 50",
                    (utcnow().isoformat(),),
                ).fetchall()
                expired = db.execute(
                    "SELECT pass_id,user_id,expires_at,status FROM vip_passes "
                    "WHERE (status IN ('UNUSED','USED') AND expires_at<=?) "
                    "OR (status='EXPIRED' AND expiry_notified_at IS NULL)",
                    (utcnow().isoformat(),),
                ).fetchall()
            for payment in pending:
                try:
                    await process_flexible_vip_payhero_callback({
                        "external_reference": payment["external_ref"],
                    })
                except Exception:
                    log.exception("Flexible VIP payment recovery failed for %s", payment["external_ref"])
            for vip_pass in undelivered:
                try:
                    await deliver_flexible_vip_pass(vip_pass["pass_id"])
                except Exception:
                    log.exception("Flexible VIP pass delivery retry failed for %s", vip_pass["pass_id"])
            for vip_pass in expired:
                with connect_db() as db:
                    db.execute(
                        "UPDATE vip_passes SET status='EXPIRED' WHERE pass_id=? "
                        "AND status IN ('UNUSED','USED') AND expires_at<=?",
                        (vip_pass["pass_id"], utcnow().isoformat()),
                    ).rowcount
                    subscription = db.execute(
                        "SELECT status,is_lifetime,expires_at FROM subscriptions WHERE user_id=?",
                        (int(vip_pass["user_id"]),),
                    ).fetchone()
                    current_pass = db.execute(
                        "SELECT status FROM vip_passes WHERE pass_id=?",
                        (vip_pass["pass_id"],),
                    ).fetchone()
                    latest_pass = db.execute(
                        "SELECT MAX(expires_at) AS expires_at FROM vip_passes "
                        "WHERE user_id=? AND status<>'REVOKED'",
                        (int(vip_pass["user_id"]),),
                    ).fetchone()
                if not current_pass or current_pass["status"] != "EXPIRED":
                    continue
                subscription_still_active = bool(
                    subscription and subscription["status"] == "ACTIVE"
                    and (subscription["is_lifetime"] or parse_utc(subscription["expires_at"]) > utcnow())
                )
                if subscription_still_active or (
                    latest_pass and latest_pass["expires_at"] != vip_pass["expires_at"]
                ):
                    with connect_db() as db:
                        db.execute(
                            "UPDATE vip_passes SET expiry_notified_at=?,expiry_claimed_at=NULL "
                            "WHERE pass_id=? AND expiry_notified_at IS NULL",
                            (utcnow().isoformat(), vip_pass["pass_id"]),
                        )
                    continue
                claim_now = utcnow().isoformat()
                stale_claim = (utcnow() - timedelta(minutes=5)).isoformat()
                with connect_db() as db:
                    claimed = db.execute(
                        "UPDATE vip_passes SET expiry_claimed_at=? WHERE pass_id=? "
                        "AND expiry_notified_at IS NULL "
                        "AND (expiry_claimed_at IS NULL OR expiry_claimed_at<?)",
                        (claim_now, vip_pass["pass_id"], stale_claim),
                    ).rowcount
                if not claimed:
                    continue
                try:
                    await send_message(
                        int(vip_pass["user_id"]),
                        "⏰ Your PRIME TIPS EMPIRE VIP access has expired. "
                        "You can purchase another pass from JOIN VIP.",
                    )
                    with connect_db() as db:
                        db.execute(
                            "UPDATE vip_passes SET expiry_notified_at=?,expiry_claimed_at=NULL "
                            "WHERE pass_id=? AND expiry_notified_at IS NULL",
                            (utcnow().isoformat(), vip_pass["pass_id"]),
                        )
                except Exception:
                    with connect_db() as db:
                        db.execute(
                            "UPDATE vip_passes SET expiry_claimed_at=NULL WHERE pass_id=? "
                            "AND expiry_notified_at IS NULL",
                            (vip_pass["pass_id"],),
                        )
                    log.exception("Flexible VIP expiry notice failed for %s", vip_pass["pass_id"])
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Flexible VIP pass worker failed")


def schedule_vip_kickoff_reminders(now):
    # Keep the complete scheduling pass in one database transaction. The old
    # implementation opened a new connection for every VIP-user/match pair.
    # That multiplied connection setup and compute usage as the audience grew.
    with connect_db() as db:
        matches = db.execute(
            "SELECT id,match_name,match_date,kickoff_time FROM matches "
            "WHERE tier='VIP' AND publish_status='PUBLISHED' AND result='PENDING'"
        ).fetchall()
        users = db.execute(
            "SELECT u.user_id,s.is_lifetime,s.expires_at FROM users u "
            "JOIN subscriptions s ON s.user_id=u.user_id "
            "WHERE u.notify_kickoff=1 AND u.is_blocked=0 AND s.status='ACTIVE'"
        ).fetchall()
        if not matches or not users:
            return

        for match in matches:
            kickoff_at = parse_match_kickoff(match["match_date"], match["kickoff_time"])
            if kickoff_at is None:
                log.warning("Skipping VIP kickoff reminder for match %s with invalid kickoff", match["id"])
                continue
            if kickoff_at <= now:
                continue
            reminder_at = kickoff_at - VIP_KICKOFF_REMINDER_LEAD
            for user in users:
                try:
                    active = bool(user["is_lifetime"]) or parse_utc(user["expires_at"]) > now
                except (TypeError, ValueError):
                    log.warning("Skipping kickoff reminder for user %s with invalid VIP expiry", user["user_id"])
                    continue
                if not active:
                    continue
                db.execute(
                    "INSERT INTO vip_kickoff_reminders"
                    "(user_id,match_id,kickoff_at,reminder_at,status,created_at) "
                    "VALUES(?,?,?,?, 'SCHEDULED', ?) "
                    "ON CONFLICT(user_id,match_id) DO UPDATE SET "
                    "kickoff_at=excluded.kickoff_at,reminder_at=excluded.reminder_at,"
                    "status='SCHEDULED',attempts=0,claimed_at=NULL,last_error='' "
                    "WHERE vip_kickoff_reminders.sent_at IS NULL "
                    "AND vip_kickoff_reminders.status IN ('SCHEDULED','CANCELLED') "
                    "AND (vip_kickoff_reminders.status='CANCELLED' "
                    "OR vip_kickoff_reminders.kickoff_at<>excluded.kickoff_at "
                    "OR vip_kickoff_reminders.reminder_at<>excluded.reminder_at)",
                    (
                        int(user["user_id"]), int(match["id"]), kickoff_at.isoformat(),
                        reminder_at.isoformat(), now.isoformat(),
                    ),
                )


async def deliver_due_vip_kickoff_reminders(now):
    stale_claim = (now - timedelta(minutes=5)).isoformat()
    with connect_db() as db:
        db.execute(
            "UPDATE vip_kickoff_reminders SET status='FAILED',claimed_at=NULL,"
            "last_error='Maximum delivery attempts exceeded' "
            "WHERE status IN ('SCHEDULED','SENDING') AND attempts>=5 AND reminder_at<=? "
            "AND (status='SCHEDULED' OR claimed_at<=?)",
            (now.isoformat(), stale_claim),
        )
        due = db.execute(
            "SELECT user_id,match_id,attempts FROM vip_kickoff_reminders "
            "WHERE reminder_at<=? AND attempts<5 AND "
            "(status='SCHEDULED' OR (status='SENDING' AND claimed_at<=?)) "
            "ORDER BY reminder_at LIMIT 100",
            (now.isoformat(), stale_claim),
        ).fetchall()

    for reminder in due:
        user_id, match_id = int(reminder["user_id"]), int(reminder["match_id"])
        claim_time = utcnow()
        with connect_db() as db:
            eligibility = db.execute(
                "SELECT u.notify_kickoff,u.is_blocked,u.timezone_name,"
                "s.status,s.is_lifetime,s.expires_at "
                "FROM users u LEFT JOIN subscriptions s ON s.user_id=u.user_id "
                "WHERE u.user_id=?",
                (user_id,),
            ).fetchone()
            match = db.execute(
                "SELECT match_name,market,tip,odds,match_date,kickoff_time "
                "FROM matches WHERE id=? AND tier='VIP' "
                "AND publish_status='PUBLISHED' AND result='PENDING'",
                (match_id,),
            ).fetchone()
            if not eligibility or not match or not int(eligibility["notify_kickoff"] or 0) or int(eligibility["is_blocked"] or 0):
                db.execute(
                    "UPDATE vip_kickoff_reminders SET status='CANCELLED',claimed_at=NULL "
                    "WHERE user_id=? AND match_id=? AND status IN ('SCHEDULED','SENDING')",
                    (user_id, match_id),
                )
                continue
            try:
                subscription_active = (
                    eligibility["status"] == "ACTIVE"
                    and (
                        bool(eligibility["is_lifetime"])
                        or parse_utc(eligibility["expires_at"]) > claim_time
                    )
                )
            except (TypeError, ValueError):
                subscription_active = False
            if not subscription_active:
                db.execute(
                    "UPDATE vip_kickoff_reminders SET status='CANCELLED',claimed_at=NULL "
                    "WHERE user_id=? AND match_id=? AND status IN ('SCHEDULED','SENDING')",
                    (user_id, match_id),
                )
                continue
            claimed = db.execute(
                "UPDATE vip_kickoff_reminders SET status='SENDING',attempts=attempts+1,claimed_at=? "
                "WHERE user_id=? AND match_id=? AND attempts<5 "
                "AND (status='SCHEDULED' OR (status='SENDING' AND claimed_at<=?))",
                (claim_time.isoformat(), user_id, match_id, stale_claim),
            ).rowcount
        if not claimed:
            continue

        kickoff_at = parse_match_kickoff(match["match_date"], match["kickoff_time"])
        if kickoff_at is None or kickoff_at <= utcnow():
            with connect_db() as db:
                db.execute(
                    "UPDATE vip_kickoff_reminders SET status='CANCELLED',claimed_at=NULL "
                    "WHERE user_id=? AND match_id=? AND status='SENDING'",
                    (user_id, match_id),
                )
            continue

        minutes_remaining = max(1, int((kickoff_at - utcnow()).total_seconds() // 60))
        local_kickoff = format_local_time(kickoff_at, eligibility["timezone_name"] or "UTC")
        message = (
            "⏰ <b>VIP PICK KICKOFF REMINDER</b>\n\n"
            f"⚽ <b>{html_escape(match['match_name'])}</b>\n"
            f"🎯 {html_escape(match['market'])}: <b>{html_escape(match['tip'])}</b>\n"
            f"📈 Odds: <b>{html_escape(match['odds'])}</b>\n"
            f"🗓 Kickoff: <b>{html_escape(local_kickoff)}</b>\n\n"
            f"The match starts in approximately {minutes_remaining} minute(s)."
        )
        try:
            await send_message(user_id, message)
        except Exception as exc:
            next_status = "FAILED" if int(reminder["attempts"]) + 1 >= 5 else "SCHEDULED"
            with connect_db() as db:
                db.execute(
                    "UPDATE vip_kickoff_reminders SET status=?,claimed_at=NULL,last_error=? "
                    "WHERE user_id=? AND match_id=? AND status='SENDING'",
                    (next_status, str(exc)[:500], user_id, match_id),
                )
            log.exception("VIP kickoff reminder failed for user %s, match %s", user_id, match_id)
        else:
            with connect_db() as db:
                db.execute(
                    "UPDATE vip_kickoff_reminders SET status='SENT',sent_at=?,claimed_at=NULL,last_error='' "
                    "WHERE user_id=? AND match_id=? AND status='SENDING'",
                    (utcnow().isoformat(), user_id, match_id),
                )


async def vip_kickoff_reminder_worker():
    # Schedule new/changed match reminders every 5 minutes, while checking
    # already-scheduled due reminders every minute.
    last_schedule = 0.0
    while True:
        try:
            now = utcnow()
            monotonic_now = time.monotonic()
            if monotonic_now - last_schedule >= 300:
                schedule_vip_kickoff_reminders(now)
                last_schedule = monotonic_now
            await deliver_due_vip_kickoff_reminders(now)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("VIP kickoff reminder worker failed")
        await asyncio.sleep(60)


def get_cryptapi_wallets_map():
    m = {}
    for k, en in [("evm", "CRYPTAPI_EVM_ADDRESS"), ("tron", "CRYPTAPI_TRON_ADDRESS"), ("sol", "CRYPTAPI_SOL_ADDRESS"), ("ton", "CRYPTAPI_TON_ADDRESS"), ("btc", "CRYPTAPI_BTC_ADDRESS"), ("ltc", "CRYPTAPI_LTC_ADDRESS"), ("bch", "CRYPTAPI_BCH_ADDRESS"), ("doge", "CRYPTAPI_DOGE_ADDRESS"), ("zec", "CRYPTAPI_ZEC_ADDRESS")]:
        v = env_str(en)
        if v:
            m[k] = v
    for raw in (CRYPTAPI_WALLETS_JSON, get_setting("cryptapi_wallets", "{}")):
        if raw:
            try:
                for k, v in json.loads(raw).items():
                    if v:
                        m[str(k).lower().strip()] = str(v).strip()
            except Exception:
                pass
    return m


def save_cryptapi_wallet(key, address):
    try:
        d = json.loads(get_setting("cryptapi_wallets", "{}"))
        if not isinstance(d, dict):
            d = {}
    except Exception:
        d = {}
    if address and address.strip():
        d[key.lower().strip()] = address.strip()
    else:
        d.pop(key.lower().strip(), None)
    set_setting("cryptapi_wallets", json.dumps(d))


def get_wallet_for_ticker(ticker):
    t = (ticker or "").lower().strip()
    w = get_cryptapi_wallets_map()
    if w.get(t):
        return w[t]
    net = t.split("/", 1)[0] if "/" in t else "coins"
    if t in ("btc", "bch", "ltc", "doge", "zec"):
        return w.get(t, "")
    if t == "trx" or net == "trc20":
        return w.get("tron", "")
    if t == "sol" or net == "sol":
        return w.get("sol", "")
    if t == "ton" or net == "ton":
        return w.get("ton", "")
    if t == "eth" or net in ("erc20", "bep20", "bsc", "polygon", "arbitrum", "optimism", "base", "avax-c", "avax", "linea", "monad", "berachain", "bera"):
        return w.get("evm", "")
    return w.get(net, "")


def _parse_cryptapi_info_payload(raw):
    coins, nets = {}, {}

    def add(guess, info, nk):
        t = (info.get("ticker") or guess or "").lower().strip()
        if not t:
            return
        mn = info.get("minimum_transaction_coin")
        if mn is None:
            mn = info.get("minimum_transaction")
        e = {"ticker": t, "name": str(info.get("coin") or t.upper()), "network": nk, "min_coin": float(mn) if mn not in (None, "") else 0.0}
        coins[t] = e
        nets.setdefault(nk, []).append(e)

    for tk, tv in (raw or {}).items():
        if tk in ("fee_tiers", "status", "minimum_fee") or not isinstance(tv, dict):
            continue
        if "coin" in tv or "minimum_transaction_coin" in tv or "ticker" in tv:
            add(tk, tv, "coins")
        else:
            for sk, sv in tv.items():
                if isinstance(sv, dict) and ("coin" in sv or "minimum_transaction_coin" in sv or "ticker" in sv):
                    add(f"{tk}/{sk}", sv, tk)
    for nk in nets:
        nets[nk].sort(key=lambda x: x["name"])
    return coins, nets


async def fetch_cryptapi_catalog(force=False):
    now = utcnow()
    if not force and _cryptapi_catalog_cache["fetched_at"] and _cryptapi_catalog_cache["coins"]:
        if (now - _cryptapi_catalog_cache["fetched_at"]).total_seconds() / 60.0 < CRYPTAPI_CACHE_MINUTES:
            return _cryptapi_catalog_cache["coins"], _cryptapi_catalog_cache["networks"]
    try:
        r = await (await get_http()).get(f"{CRYPTAPI_URL}/info/", params={"prices": "1"}, timeout=15)
        if r.status_code == 200:
            coins, nets = _parse_cryptapi_info_payload(r.json())
            if coins:
                _cryptapi_catalog_cache.update({"fetched_at": now, "coins": coins, "networks": nets})
                return coins, nets
    except Exception:
        pass
    if _cryptapi_catalog_cache["coins"]:
        return _cryptapi_catalog_cache["coins"], _cryptapi_catalog_cache["networks"]
    coins, nets = {}, {}
    for t, nm, nk, mn in [("btc", "Bitcoin", "coins", 0.00008), ("eth", "Ethereum", "coins", 0.0015), ("ltc", "Litecoin", "coins", 0.002), ("trx", "TRON", "coins", 10.0), ("trc20/usdt", "USDT (TRC20)", "trc20", 1.0), ("bep20/usdt", "USDT (BEP20)", "bep20", 1.0), ("erc20/usdt", "USDT (ERC20)", "erc20", 5.0), ("sol/usdt", "USDT (Solana)", "sol", 1.0), ("ton/usdt", "USDT (TON)", "ton", 1.0)]:
        e = {"ticker": t, "name": nm, "network": nk, "min_coin": mn}
        coins[t] = e
        nets.setdefault(nk, []).append(e)
    return coins, nets


def get_cryptapi_callback_base():
    return (get_setting("cryptapi_callback_base", "").strip() or CRYPTAPI_CALLBACK_BASE_URL or PUBLIC_URL).rstrip("/")


def build_cryptapi_callback_url(ext_ref, nonce):
    return f"{get_cryptapi_callback_base()}/cryptapi/callback?{urlencode({'order_ref': ext_ref, 'nonce': nonce})}"


async def show_crypto_checkout_menu(chat_id, user_id, offer_key, view="home", page=0, message_id=None):
    coins, nets = await fetch_cryptapi_catalog()
    enabled = {t: info for t, info in coins.items() if get_wallet_for_ticker(t)}
    if not enabled:
        msg = "⚠️ <b>Crypto payments not configured yet.</b>" + ("\nAdmin: Go to <b>Admin → Channels & Payment Settings → 🪙 CryptAPI Crypto Wallets</b>." if is_admin(user_id) else f"\nPlease contact {BRAND_TAG}.")
        await edit_or_send(chat_id, message_id, msg, {"inline_keyboard": [[{"text": f"💬 Contact {BRAND_TAG}", "url": get_setting("admin_contact_url"), "style": "primary"}], [{"text": "🏠 Main Menu", "callback_data": "menu:home"}]]})
        return
    offer = resolve_offer(offer_key, user_id)
    if not offer:
        await send_message(chat_id, "⚠️ This VIP plan is unavailable. Please choose a plan again.")
        return
    if offer["scope"] == "INTL":
        usd_amt = float(offer["price_usd"])
        back_cb = f"iplan:{offer_key.split(':', 1)[1]}" if offer_key.startswith("intl:") else f"openibtn:{offer_key.split(':', 1)[1]}"
        display_price = f"${usd_amt:,.2f} USD"
    else:
        local_amount = float(offer.get("country_amount", offer["price"]))
        local_currency = str(offer.get("country_currency", "KES")).upper()
        usd_amt = country_amount_to_usd(local_amount, local_currency)
        if not usd_amt or usd_amt <= 0:
            await refresh_exchange_rates(force=True)
            usd_amt = country_amount_to_usd(local_amount, local_currency)
        if not usd_amt or usd_amt <= 0:
            await send_message(chat_id, "⚠️ We couldn't calculate the current USD equivalent for this VIP plan. Please try M-Pesa or contact the administrator.")
            return
        back_cb = f"plan:{offer_key}"
        display_price = country_price_display(local_amount, local_currency)
    rows = []
    if view == "home":
        pop = [t for t in POPULAR_CRYPTO_TICKERS if t in enabled]
        for i in range(0, len(pop), 2):
            rows.append([{"text": f"🪙 {enabled[t]['name']}", "callback_data": f"cryptopay|{offer_key}|{t}", "style": "success"} for t in pop[i:i + 2]])
        rows.append([{"text": "💵 All Stablecoins", "callback_data": f"cryptolist|{offer_key}|stable|0", "style": "primary"}, {"text": "🌐 All Networks", "callback_data": f"cryptolist|{offer_key}|nets|0", "style": "primary"}])
        rows.append([{"text": "⬅️ Back", "callback_data": back_cb}])
        await edit_or_send(chat_id, message_id, f"🪙 <b>CRYPTO CHECKOUT</b>\n🎫 <b>{html_escape(offer['title'])}</b>\n💵 <b>{html_escape(display_price)}</b> (crypto conversion: ${usd_amt:,.2f} USD) | ✅ <b>{len(enabled)} Coins</b>\n\nChoose coin:", {"inline_keyboard": rows})
        return
    if view == "nets":
        anets = [(nk, sum(1 for it in nl if it["ticker"] in enabled)) for nk, nl in nets.items()]
        anets = [(nk, c) for nk, c in anets if c > 0]
        for i in range(0, len(anets), 2):
            rows.append([{"text": f"{CRYPTO_NETWORK_LABELS.get(nk, nk.upper())} ({c})", "callback_data": f"cryptolist|{offer_key}|net:{nk}|0", "style": "primary"} for nk, c in anets[i:i + 2]])
        rows.append([{"text": "⬅️ Popular", "callback_data": f"cryptolist|{offer_key}|home|0"}])
        await edit_or_send(chat_id, message_id, f"🌐 <b>CRYPTAPI NETWORKS</b> ({html_escape(display_price)} / ${usd_amt:,.2f} USD)", {"inline_keyboard": rows})
        return
    if view == "stable":
        items = sorted([c for t, c in enabled.items() if any(s in t for s in ("usdt", "usdc", "dai", "busd", "pyusd", "eurc", "usd1", "fdusd"))], key=lambda x: x["name"])
    elif view.startswith("net:"):
        items = [c for c in nets.get(view.split(":", 1)[1], []) if c["ticker"] in enabled]
    else:
        items = sorted(enabled.values(), key=lambda x: x["name"])
    per_page = 12
    tpages = max(1, (len(items) + per_page - 1) // per_page)
    page = max(0, min(int(page), tpages - 1))
    sl = items[page * per_page:(page + 1) * per_page]
    for i in range(0, len(sl), 2):
        rows.append([{"text": c["name"], "callback_data": f"cryptopay|{offer_key}|{c['ticker']}", "style": "success"} for c in sl[i:i + 2]])
    nav = []
    if page > 0:
        nav.append({"text": "⬅️ Prev", "callback_data": f"cryptolist|{offer_key}|{view}|{page - 1}"})
    if page < tpages - 1:
        nav.append({"text": "Next ➡️", "callback_data": f"cryptolist|{offer_key}|{view}|{page + 1}"})
    if nav:
        rows.append(nav)
    rows.append([{"text": "⬅️ Crypto Menu", "callback_data": f"cryptolist|{offer_key}|home|0"}])
    await edit_or_send(chat_id, message_id, f"🪙 <b>SELECT COIN</b> (Page {page + 1}/{tpages}) — {html_escape(display_price)} / ${usd_amt:,.2f} USD", {"inline_keyboard": rows})


async def start_cryptapi_payment(user_id, chat_id, offer_key, ticker):
    offer = resolve_offer(offer_key, user_id)
    if not offer:
        await send_message(chat_id, "⚠️ VIP plan unavailable. Please start checkout again.")
        return
    is_local = offer["scope"] == "LOCAL"
    if is_local:
        local_amount = float(offer.get("country_amount", offer["price"]))
        local_currency = str(offer.get("country_currency", "KES")).upper()
        usd_amt = country_amount_to_usd(local_amount, local_currency)
        if not usd_amt or usd_amt <= 0:
            await refresh_exchange_rates(force=True)
            usd_amt = country_amount_to_usd(local_amount, local_currency)
        if not usd_amt or usd_amt <= 0:
            await send_message(chat_id, "⚠️ Currency conversion is temporarily unavailable. Please use M-Pesa or try again later.")
            return
    else:
        local_amount = 0
        local_currency = "USD"
        usd_amt = float(offer["price_usd"])
    ticker = ticker.lower().strip()
    addr_out = get_wallet_for_ticker(ticker)
    if not addr_out:
        await send_message(chat_id, "⚠️ No wallet configured for this coin.")
        return
    coins, _ = await fetch_cryptapi_catalog()
    cmeta = coins.get(ticker, {"name": ticker.upper(), "min_coin": 0.0})
    client = await get_http()
    try:
        cv = (await client.get(f"{CRYPTAPI_URL}/{ticker}/convert/", params={"value": f"{usd_amt:.2f}", "from": "USD"}, timeout=15)).json()
        if cv.get("status") == "error" or "value_coin" not in cv:
            raise RuntimeError(cv.get("error") or str(cv))
        val_coin = float(cv["value_coin"])
    except Exception as e:
        await send_message(chat_id, f"⚠️ Conversion failed: <code>{html_escape(str(e))}</code>")
        return
    mn = float(cmeta.get("min_coin") or 0)
    if mn > 0 and val_coin < mn:
        await send_message(chat_id, f"⚠️ Below minimum for <b>{html_escape(cmeta['name'])}</b> ({val_coin:.8f} &lt; {mn}). Try <b>USDT TRC20/BEP20/Solana</b> or <b>LTC/TRX/DOGE</b>.", {"inline_keyboard": [[{"text": "🔄 Choose Another Coin", "callback_data": f"cryptolist|{offer_key}|home|0", "style": "primary"}]]})
        return

    ext_ref, nonce = "CRY" + secrets.token_hex(6).upper(), secrets.token_hex(12)
    confs = int(get_setting("cryptapi_confirmations", "1") or "1")
    cb_url = build_cryptapi_callback_url(ext_ref, nonce)
    try:
        cr = (await client.get(f"{CRYPTAPI_URL}/{ticker}/create/", params={"callback": cb_url, "address": addr_out, "pending": "1", "confirmations": str(confs), "post": "1"}, timeout=18)).json()
        if cr.get("status") == "error" or not cr.get("address_in"):
            raise RuntimeError(cr.get("error") or str(cr))
    except Exception as e:
        if "verify your domain" in str(e).lower():
            asyncio.create_task(send_message(ADMIN_USER_ID, f"🚨 Verify domain <code>{html_escape(get_cryptapi_callback_base())}</code> at https://cryptapi.io/verify_domain/"))
        await send_message(chat_id, f"⚠️ Could not create deposit address: <code>{html_escape(str(e)[:180])}</code>")
        return

    addr_in = cr["address_in"]
    coin_str = f"{val_coin:.8f}".rstrip("0").rstrip(".")
    if "." not in coin_str:
        coin_str += ".0"
    market_scope = "LOCAL" if is_local else "INTL"
    order_currency = local_currency if is_local else "USD"
    order_amount = int(round(local_amount)) if is_local and local_currency == "KES" else 0
    local_display = country_price_display(local_amount, local_currency) if is_local else f"${usd_amt:.2f} USD"
    with connect_db() as db:
        db.execute("INSERT INTO orders(external_ref,user_id,plan,amount,amount_usd,market_scope,currency,local_amount,phone,provider,status,crypto_ticker,crypto_address_in,crypto_amount,callback_nonce,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (ext_ref, user_id, offer["key"], order_amount, usd_amt, market_scope, order_currency, f"{local_display} ({coin_str} {cmeta['name']})", ticker, "crypto", "PENDING", ticker, addr_in, coin_str, nonce, utcnow().isoformat()))

    cap = f"🪙 <b>PAY WITH {html_escape(cmeta['name'].upper())}</b>\n🎫 <b>{html_escape(offer['title'])}</b> — <b>{html_escape(local_display)}</b> (USD equivalent ${usd_amt:.2f})\n💰 Send EXACT: <code>{coin_str}</code> <b>{html_escape(cmeta['name'])}</b>\n📥 Address:\n<code>{html_escape(addr_in)}</code>\n🔗 Ref: <code>{ext_ref}</code> | Min: <code>{cr.get('minimum_transaction_coin') or mn}</code>\n⚡ <i>Auto-activates after {confs} confirmation(s).</i>"
    kb = {"inline_keyboard": [[{"text": "🔄 Check Crypto Payment", "callback_data": f"cryptocheck:{ext_ref}", "style": "success"}], [{"text": "🔄 Switch Coin", "callback_data": f"cryptolist|{offer_key}|home|0", "style": "primary"}], [{"text": "🏠 Main Menu", "callback_data": "menu:home"}]]}
    try:
        qr_res = (await client.get(f"{CRYPTAPI_URL}/{ticker}/qrcode/", params={"address": addr_in, "value": coin_str, "size": "512"}, timeout=15)).json()
        await telegram_send_photo_bytes(chat_id, f"{ext_ref}.png", base64.b64decode(qr_res["qr_code"]), caption=cap, keyboard=kb)
    except Exception:
        await send_message(chat_id, cap, kb)


async def process_cryptapi_event(order, data):
    """Process a CryptAPI event obtained from the provider's transaction logs.

    The callback URL nonce identifies the order, but is not proof of payment.
    A confirmed positive amount and transaction ID are required before access
    can be granted. Provider callback bodies are never trusted as payment proof.
    """
    ext_ref = order["external_ref"]
    pending = str(data.get("pending", "0")).strip().lower() in ("1", "true", "yes")
    txid = str(data.get("txid_in") or "").strip()
    tx_uuid = str(data.get("uuid") or "").strip()

    try:
        paid = Decimal(str(data.get("value_coin", "")))
        expected = Decimal(str(order["crypto_amount"] or ""))
    except (InvalidOperation, TypeError, ValueError):
        paid = Decimal("0")
        expected = Decimal("0")

    if pending:
        with connect_db() as db:
            db.execute(
                "UPDATE orders SET crypto_txid=COALESCE(?, crypto_txid) "
                "WHERE external_ref=? AND status='PENDING'",
                (txid or None, ext_ref),
            )
        try:
            await send_message(int(order["user_id"]), f"⏳ <b>CRYPTO DETECTED!</b> Ref: <code>{html_escape(ext_ref)}</code>\nWaiting for blockchain confirmation...")
        except Exception:
            log.exception("Could not send crypto pending notice for %s", ext_ref)
        return "PENDING_CONFIRMATION"

    # A missing/zero amount previously bypassed the underpayment test.
    if expected <= 0 or paid <= 0 or not paid.is_finite() or not expected.is_finite():
        log.warning("CryptAPI event rejected for %s: invalid amount (expected=%s paid=%s)", ext_ref, expected, paid)
        with connect_db() as db:
            db.execute(
                "UPDATE orders SET status='PENDING_REVIEW', crypto_txid=?, crypto_uuid=? "
                "WHERE external_ref=? AND status='PENDING'",
                (txid or None, tx_uuid or None, ext_ref),
            )
        try:
            await send_message(ADMIN_USER_ID, f"⚠️ <b>CRYPTO PAYMENT NEEDS REVIEW</b>\nRef: <code>{html_escape(ext_ref)}</code>\nInvalid or missing confirmed amount. No VIP access was granted.")
        except Exception:
            log.exception("Could not alert admin about invalid crypto event %s", ext_ref)
        return "INVALID_AMOUNT"

    if not txid:
        log.warning("CryptAPI event rejected for %s: missing transaction ID", ext_ref)
        return "MISSING_TRANSACTION_ID"

    event_ticker = str(data.get("ticker") or data.get("coin") or "").strip().lower()
    expected_ticker = str(order["crypto_ticker"] or "").strip().lower()
    if event_ticker and expected_ticker and event_ticker != expected_ticker:
        log.warning("CryptAPI ticker mismatch for %s: expected=%s got=%s", ext_ref, expected_ticker, event_ticker)
        return "TICKER_MISMATCH"

    event_address = str(data.get("address_in") or data.get("address") or "").strip()
    expected_address = str(order["crypto_address_in"] or "").strip()
    if event_address and expected_address and event_address.lower() != expected_address.lower():
        log.warning("CryptAPI deposit address mismatch for %s", ext_ref)
        return "ADDRESS_MISMATCH"

    if paid < expected * Decimal("0.97"):
        with connect_db() as db:
            db.execute(
                "UPDATE orders SET status='PENDING_REVIEW', crypto_txid=?, crypto_uuid=?, mpesa_receipt=? "
                "WHERE external_ref=? AND status='PENDING'",
                (txid, tx_uuid or None, txid, ext_ref),
            )
        asyncio.create_task(send_message(ADMIN_USER_ID, f"⚠️ <b>UNDERPAID CRYPTO</b> {html_escape(ext_ref)} Exp:{expected} Got:{paid}", {"inline_keyboard": [[{"text": "✅ Approve", "callback_data": f"admin:approve:{ext_ref}", "style": "success"}, {"text": "❌ Reject", "callback_data": f"admin:reject:{ext_ref}", "style": "danger"}]]}))
        return "UNDERPAID"

    with connect_db() as db:
        updated = db.execute(
            "UPDATE orders SET crypto_txid=?, crypto_uuid=?, mpesa_receipt=? "
            "WHERE external_ref=? AND status='PENDING'",
            (txid, tx_uuid or None, txid, ext_ref),
        ).rowcount
        fresh = db.execute("SELECT * FROM orders WHERE external_ref=?", (ext_ref,)).fetchone()
    if not updated:
        return "ALREADY_PROCESSED"
    await finalize_paid_order(
        fresh,
        callback_data={"MpesaReceiptNumber": txid},
        verified_crypto=True,
    )
    return "PAID"


async def verify_cryptapi_order_via_logs(order):
    if not order["crypto_ticker"] or not order["callback_nonce"]:
        return "NOT_CRYPTO"
    r = await (await get_http()).get(f"{CRYPTAPI_URL}/{order['crypto_ticker']}/logs/", params={"callback": build_cryptapi_callback_url(order["external_ref"], order["callback_nonce"])}, timeout=15)
    if r.status_code != 200:
        return "NO_TX"
    cbs = r.json().get("callbacks") or []
    if not cbs:
        return "NO_TX"
    conf = [c for c in cbs if str(c.get("pending", "1")) in ("0", "false", "False")]
    return await process_cryptapi_event(order, conf[-1] if conf else cbs[-1])


async def send_offer_ticket_media(user_id, offer_key, title, receipt=None):
    rows = get_offer_media(offer_key)
    if not rows:
        return 0
    rtxt = f"\n🧾 Receipt: <code>{html_escape(receipt)}</code>" if receipt else ""
    sent = 0
    for idx, m in enumerate(rows):
        cap = m["caption"].strip() if m["caption"] else f"🎫 <b>{html_escape(title)}</b> — Confirmed!{rtxt if idx == 0 else ''}"
        try:
            if m["media_type"] == "document":
                await telegram("sendDocument", {"chat_id": user_id, "document": m["file_id"], "caption": cap[:1020], "parse_mode": "HTML"})
            else:
                await telegram("sendPhoto", {"chat_id": user_id, "photo": m["file_id"], "caption": cap[:1020], "parse_mode": "HTML"})
            sent += 1
        except Exception:
            pass
    return sent


async def give_vip_access(user_id, plan_name, days_override=None, receipt=None, is_lifetime_override=False, title_override=None, duration_seconds_override=None):
    if duration_seconds_override is not None:
        days = 0
        duration_seconds = int(duration_seconds_override)
        display_title = title_override or f"Manual VIP · {duration_seconds // 3600} hours"
        is_lt = 0
    elif days_override is not None:
        days, display_title, is_lt = int(days_override), title_override or f"{days_override}-Day VIP", 1 if is_lifetime_override else 0
        duration_seconds = days * 24 * 60 * 60
    else:
        offer = resolve_offer(plan_name)
        if not offer:
            return
        days, display_title, is_lt = int(offer["days"]), title_override or offer["title"], int(offer["is_lifetime"])
        duration_seconds = days * 24 * 60 * 60

    contact_url = get_setting("admin_contact_url", f"https://t.me/{BRAND_TAG.lstrip('@')}")
    rline = f"🧾 Receipt: <code>{html_escape(receipt)}</code>\n" if receipt else ""
    dm = await send_offer_ticket_media(user_id, plan_name, display_title, receipt=receipt)

    if days <= 0 and not is_lt and duration_seconds_override is None:
        note = f"🖼️ Delivered <b>{dm}</b> ticket image(s) above!" if dm > 0 else f"✅ Payment confirmed! Admin ({BRAND_TAG}) notified."
        await send_message(user_id, f"🎉 <b>PAYMENT CONFIRMED!</b>\n👑 <b>{PROJECT_NAME}</b>\n🎫 <b>{html_escape(display_title)}</b>\n{rline}\n{note}", {"inline_keyboard": [[{"text": f"💬 Contact {BRAND_TAG}", "url": contact_url, "style": "success"}], [{"text": "🏠 Main Menu", "callback_data": "menu:home", "style": "primary"}]]})
        return

    with connect_db() as db:
        ex = db.execute("SELECT * FROM subscriptions WHERE user_id=?", (user_id,)).fetchone()
    now = utcnow()
    if is_lt:
        expiry = datetime(2099, 12, 31, 23, 59, tzinfo=timezone.utc)
    else:
        start = max(now, parse_utc(ex["expires_at"])) if (ex and ex["status"] == "ACTIVE" and not ex["is_lifetime"]) else now
        expiry = start + (timedelta(seconds=duration_seconds) if duration_seconds_override is not None else timedelta(days=days))
    with connect_db() as db:
        db.execute("INSERT INTO subscriptions(user_id,plan,expires_at,status,is_lifetime,reminded,manual_grant,grace_until) VALUES(?,?,?,'ACTIVE',?,0,0,NULL) ON CONFLICT(user_id) DO UPDATE SET plan=excluded.plan, expires_at=excluded.expires_at, status='ACTIVE', is_lifetime=excluded.is_lifetime, reminded=0, manual_grant=0, grace_until=NULL", (user_id, plan_name, expiry.isoformat(), is_lt))
        linked = db.execute("SELECT id FROM web_users WHERE telegram_user_id=?", (user_id,)).fetchone()
        if linked:
            db.execute("INSERT INTO web_entitlements(web_user_id,plan,expires_at,is_lifetime,updated_at) VALUES(?,?,?,?,?) ON CONFLICT(web_user_id) DO UPDATE SET plan=excluded.plan,expires_at=excluded.expires_at,is_lifetime=excluded.is_lifetime,updated_at=excluded.updated_at", (linked["id"], plan_name, expiry.isoformat(), 1 if is_lt else 0, now.isoformat()))

    vip_chat = get_setting("vip_channel_id", VIP_CHANNEL_ID)
    try:
        await telegram("unbanChatMember", {"chat_id": vip_chat, "user_id": user_id, "only_if_banned": True})
    except Exception:
        pass
    prefs = get_user_prefs(user_id)
    try:
        inv_p = {"chat_id": vip_chat, "member_limit": 1, "name": f"Prime Tips {user_id}"}
        if not is_lt:
            inv_p["expire_date"] = int(expiry.timestamp())
        inv = await telegram("createChatInviteLink", inv_p)
        exp_txt = "Never (Lifetime)" if is_lt else format_local_time(expiry, prefs["tz"])
        mline = f"🖼️ Sent <b>{dm}</b> ticket image(s) above!\n" if dm > 0 else ""
        await send_message(user_id, f"🎉 <b>VIP ACTIVATED!</b>\n👑 <b>{PROJECT_NAME}</b>\n💎 <b>{html_escape(display_title)}</b>\n{rline}{mline}📅 Expires: <b>{exp_txt}</b>", {"inline_keyboard": [[{"text": "👑 ENTER VIP CHANNEL", "url": inv["invite_link"], "style": "danger"}], [{"text": "🏠 Main Menu", "callback_data": "menu:home", "style": "primary"}]]})
    except Exception:
        await send_message(ADMIN_USER_ID, f"⚠️ VIP activated for <code>{user_id}</code>, invite failed.")


async def reward_referrer_if_eligible(payer_id):
    p = get_user(payer_id)
    if not p or not p["referred_by"] or p["referral_rewarded"]:
        return
    rid = int(p["referred_by"])
    if rid == int(payer_id) or not get_user(rid):
        return
    with connect_db() as db:
        if db.execute("UPDATE users SET referral_rewarded=1 WHERE user_id=? AND referral_rewarded=0", (int(payer_id),)).rowcount == 0:
            return
    rd = int(get_setting("referral_reward_days", "2") or "2")
    if rd > 0:
        try:
            await give_vip_access(rid, f"referral-{rd}d", days_override=rd, title_override=f"🎁 Referral Bonus (+{rd}d VIP)")
        except Exception:
            pass


def _extract_payhero_status(v):
    if not isinstance(v, dict):
        return ""
    n = v.get("data") if isinstance(v.get("data"), dict) else {}
    return str(v.get("status") or v.get("transaction_status") or v.get("Status") or n.get("status") or n.get("transaction_status") or "").upper().strip()


async def finalize_paid_order(order, verified=None, callback_data=None, manual_admin=False, verified_crypto=False):
    ext_ref = order["external_ref"]
    if verified_crypto and str(order["provider"]).lower() != "crypto":
        return "INVALID_PROVIDER"
    if not manual_admin and not verified_crypto:
        st = _extract_payhero_status(verified)
        cb_st = str((callback_data or {}).get("Status") or (callback_data or {}).get("status") or "").upper()
        cb_rc = (callback_data or {}).get("ResultCode")
        if st in ("FAILED", "CANCELLED", "CANCELED", "EXPIRED") or (cb_rc not in (None, 0, "0") and cb_st in ("FAILED", "CANCELLED", "CANCELED", "")):
            failed_now = False
            with connect_db() as db:
                failed_now = db.execute("UPDATE orders SET status='FAILED' WHERE external_ref=? AND status='PENDING'", (ext_ref,)).rowcount > 0
                if failed_now:
                    till = get_setting("mpesa_till_number", DEFAULT_MPESA_TILL)
                    asyncio.create_task(send_message(int(order["user_id"]), f"❌ <b>STK Push failed/cancelled.</b>\nPay via Till <code>{till}</code>:", {"inline_keyboard": [[{"text": f"🏪 Pay via Till {till}", "callback_data": f"manualtill:{ext_ref}", "style": "success"}], [{"text": "🏠 Main Menu", "callback_data": "menu:home"}]]}))
            if failed_now:
                record_repeated_failed_payment_alert(int(order["user_id"]))
            return "FAILED"
        if st not in ("SUCCESS", "COMPLETED", "PAID"):
            return "PENDING"
        if callback_data and callback_data.get("Amount") is not None:
            try:
                callback_amount = Decimal(str(callback_data["Amount"]))
                expected_amount = Decimal(str(order["amount"]))
                if not callback_amount.is_finite() or callback_amount != expected_amount:
                    log.warning("PayHero amount mismatch for %s (expected=%s received=%s)", ext_ref, expected_amount, callback_amount)
                    return "PENDING"
            except (InvalidOperation, ValueError, TypeError):
                log.warning("PayHero supplied an invalid amount for %s", ext_ref)
                return "PENDING"

    vn = (verified or {}).get("data") if isinstance((verified or {}).get("data"), dict) else {}
    rcpt = (
        (verified or {}).get("provider_reference")
        or (verified or {}).get("transaction_reference")
        or vn.get("provider_reference")
        or (callback_data or {}).get("MpesaReceiptNumber")
        or (callback_data or {}).get("MPESA_Reference")
        or order["mpesa_receipt"]
    )
    claim_reference = rcpt or order["payhero_reference"]
    if claim_reference:
        with connect_db() as db:
            if not claim_payment_reference(db, claim_reference, ext_ref, int(order["user_id"])):
                return "DUPLICATE_REFERENCE"
    if order["plan"] == "wallet_deposit":
        amount = int(order["amount"])
        if amount < 200 or amount > 300000:
            log.error("Wallet deposit amount outside permitted range for %s", ext_ref)
            return "INVALID_AMOUNT"
        with connect_db() as db:
            if db.execute("UPDATE orders SET status='PAID', mpesa_receipt=COALESCE(?, mpesa_receipt) WHERE external_ref=? AND status IN ('PENDING','PENDING_PROOF','PENDING_REVIEW')", (rcpt, ext_ref)).rowcount == 0:
                return "ALREADY_PAID"
            db.execute("INSERT INTO customer_wallets(user_id,balance_kes,updated_at) VALUES(?,?,?) ON CONFLICT(user_id) DO NOTHING", (order["user_id"], 0, utcnow().isoformat()))
            db.execute("UPDATE customer_wallets SET balance_kes=balance_kes+?, updated_at=? WHERE user_id=?", (amount, utcnow().isoformat(), order["user_id"]))
            bal = db.execute("SELECT balance_kes FROM customer_wallets WHERE user_id=?", (order["user_id"],)).fetchone()["balance_kes"]
            db.execute("INSERT INTO wallet_transactions(user_id,tx_ref,tx_type,amount_kes,balance_after,status,description,provider_ref,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                       (order["user_id"], ext_ref, "DEPOSIT", amount, bal, "COMPLETED", "PayHero M-Pesa wallet deposit", rcpt, utcnow().isoformat()))
        await send_message(int(order["user_id"]), f"✅ <b>WALLET DEPOSIT CONFIRMED</b>\nAdded: <b>KSh {amount:,}</b>\nM-Pesa receipt: <code>{html_escape(rcpt or 'N/A')}</code>\nNew balance: <b>KSh {int(bal):,}</b>", {"inline_keyboard": [[{"text": "💳 Open Wallet", "callback_data": "wallet:home"}]]})
        await send_message(ADMIN_USER_ID, f"✅ <b>WALLET DEPOSIT CONFIRMED</b>\nUser: <code>{order['user_id']}</code>\nAmount: KSh {amount:,}\nRef: <code>{ext_ref}</code>\nReceipt: <code>{html_escape(rcpt or 'N/A')}</code>")
        return "PAID"

    with connect_db() as db:
        if db.execute("UPDATE orders SET status='PAID', mpesa_receipt=COALESCE(?, mpesa_receipt) WHERE external_ref=? AND status IN ('PENDING','PENDING_PROOF','PENDING_REVIEW')", (rcpt, ext_ref)).rowcount == 0:
            return "ALREADY_PAID"

    offer = resolve_offer(order["plan"])
    title = offer["title"] if offer else format_order_item_name(order["plan"])
    if offer and offer["kind"] == "button":
        await give_vip_access(int(order["user_id"]), order["plan"], days_override=offer["days"], receipt=rcpt, title_override=title)
    else:
        await give_vip_access(int(order["user_id"]), order["plan"], receipt=rcpt, title_override=title)
    await reward_referrer_if_eligible(int(order["user_id"]))
    amt_d = order["local_amount"] or (f"${order['amount_usd']:.2f} USD" if order["market_scope"] == "INTL" else f"KES {order['amount']}")
    await send_message(ADMIN_USER_ID, f"✅ <b>PAYMENT CONFIRMED</b>\nUser: <code>{order['user_id']}</code> | Scope: <b>{order['market_scope']}</b>\nItem: <b>{html_escape(title)}</b> ({html_escape(amt_d)})\nReceipt: <code>{html_escape(rcpt or 'N/A')}</code>")
    await _pte_blessed_sms_send(
        f"PRIME TIPS EMPIRE: PAYMENT RECEIVED\nItem: {title}\nAmount: {amt_d}\nCustomer ID: {order['user_id']}\nReceipt: {rcpt or 'N/A'}\nRef: {ext_ref}"
    )
    return "PAID"


def _pte_product_config(product_key):
    products = {
        "prime_fx_pro": {
            "title": "PRIME FX PRO",
            "price_env": "PRIME_FX_PRO_MONTHLY_PRICE_KES",
            "days_env": "PRIME_FX_PRO_SUBSCRIPTION_DAYS",
        },
        "prime_deriv": {
            "title": "PRIME DERIV",
            "price_env": "PRIME_DERIV_MONTHLY_PRICE_KES",
            "days_env": "PRIME_DERIV_SUBSCRIPTION_DAYS",
        },
    }
    return products.get(str(product_key or "").strip().lower())


def _pte_product_price(product_key):
    config = _pte_product_config(product_key)
    if not config:
        return 0
    try:
        return max(0, int(env_str(config["price_env"], "0") or "0"))
    except (TypeError, ValueError):
        return 0


def _pte_product_days(product_key):
    config = _pte_product_config(product_key)
    if not config:
        return 30
    try:
        return max(1, min(3650, int(env_str(config["days_env"], "30") or "30")))
    except (TypeError, ValueError):
        return 30


def _pte_product_access_row(db, web_user_id, product_key, now=None):
    row = db.execute(
        "SELECT plan,expires_at,updated_at FROM product_entitlements "
        "WHERE web_user_id=? AND product_key=?",
        (int(web_user_id), str(product_key)),
    ).fetchone()
    if not row:
        return {"active": False, "plan": None, "expires_at": None, "remaining_seconds": 0}
    now = now or utcnow()
    expiry = parse_utc(row["expires_at"])
    active = bool(expiry and expiry > now)
    return {
        "active": active,
        "plan": row["plan"],
        "expires_at": row["expires_at"],
        "remaining_seconds": max(0, int((expiry - now).total_seconds())) if expiry else 0,
    }


async def process_web_product_payhero_callback(payload):
    data = payload.get("response") if isinstance(payload.get("response"), dict) else payload
    ext_ref = data.get("ExternalReference") or data.get("external_reference") or payload.get("external_reference")
    cid = data.get("CheckoutRequestID") or data.get("checkout_request_id") or payload.get("CheckoutRequestID")
    ph_ref = data.get("reference") or payload.get("reference")
    with connect_db() as db:
        order = db.execute(
            "SELECT * FROM product_orders WHERE external_ref=? OR checkout_id=? OR payhero_reference=?",
            (ext_ref or "", cid or "", ph_ref or ""),
        ).fetchone()
    if not order:
        return False
    if order["status"] == "PAID":
        return True
    if not order["payhero_reference"]:
        return True

    verified = await verify_payhero_transaction(order["payhero_reference"])
    verified_status = _extract_payhero_status(verified)
    if data.get("Amount") is not None:
        try:
            callback_amount = Decimal(str(data["Amount"]))
            if not callback_amount.is_finite() or callback_amount != Decimal(str(order["amount"])):
                log.warning("Product PayHero amount mismatch for %s", order["external_ref"])
                return True
        except (InvalidOperation, ValueError, TypeError):
            log.warning("Product PayHero supplied invalid amount for %s", order["external_ref"])
            return True

    if verified_status not in ("SUCCESS", "COMPLETED", "PAID"):
        if verified_status in ("FAILED", "CANCELLED", "CANCELED", "EXPIRED"):
            with connect_db() as db:
                db.execute(
                    "UPDATE product_orders SET status='FAILED' "
                    "WHERE external_ref=? AND status='PENDING'",
                    (order["external_ref"],),
                )
        return True

    vn = verified.get("data") if isinstance(verified.get("data"), dict) else {}
    receipt = (
        verified.get("provider_reference") or verified.get("transaction_reference")
        or vn.get("provider_reference") or data.get("MpesaReceiptNumber")
        or data.get("MPESA_Reference")
    )
    now = utcnow()
    with connect_db() as db:
        if not claim_payment_reference(
            db, receipt or order["payhero_reference"],
            order["external_ref"], int(order["web_user_id"])
        ):
            return True
        changed = db.execute(
            "UPDATE product_orders SET status='PAID',mpesa_receipt=?,paid_at=? "
            "WHERE external_ref=? AND status='PENDING'",
            (receipt, now.isoformat(), order["external_ref"]),
        ).rowcount
        if changed:
            current = db.execute(
                "SELECT expires_at FROM product_entitlements "
                "WHERE web_user_id=? AND product_key=?",
                (order["web_user_id"], order["product_key"]),
            ).fetchone()
            current_expiry = parse_utc(current["expires_at"]) if current else None
            base = current_expiry if current_expiry and current_expiry > now else now
            expiry = (base + timedelta(days=int(order["days"]))).isoformat()
            db.execute(
                "INSERT INTO product_entitlements(web_user_id,product_key,plan,expires_at,updated_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT(web_user_id,product_key) DO UPDATE SET "
                "plan=excluded.plan,expires_at=excluded.expires_at,updated_at=excluded.updated_at",
                (order["web_user_id"], order["product_key"], order["plan"], expiry, now.isoformat()),
            )
    if changed:
        log.info(
            "Product subscription activated: product=%s user=%s ref=%s",
            order["product_key"], order["web_user_id"], order["external_ref"]
        )
        try:
            await _pte_whatsapp_send(
                f"PRIME TIPS EMPIRE — PRODUCT PAYMENT CONFIRMED\n"
                f"Customer: {order['email']}\nProduct: {order['product_key']}\n"
                f"Amount: KES {order['amount']}\nReceipt: {receipt or 'N/A'}\n"
                f"Reference: {order['external_ref']}"
            )
        except Exception:
            log.exception("Could not send product payment WhatsApp notification")
        await _pte_blessed_sms_send(
            f"PRIME TIPS EMPIRE: PRODUCT PURCHASE\nProduct: {order['product_key']}\nAmount: KES {order['amount']}\nCustomer: {order['email']}\nReceipt: {receipt or 'N/A'}\nRef: {order['external_ref']}"
        )
    return True


async def process_web_payhero_callback(payload):
    data = payload.get("response") if isinstance(payload.get("response"), dict) else payload
    ext_ref = data.get("ExternalReference") or data.get("external_reference") or payload.get("external_reference")
    cid = data.get("CheckoutRequestID") or data.get("checkout_request_id") or payload.get("CheckoutRequestID")
    ph_ref = data.get("reference") or payload.get("reference")
    with connect_db() as db:
        order = db.execute("SELECT * FROM web_orders WHERE external_ref=? OR checkout_id=? OR payhero_reference=?", (ext_ref or "", cid or "", ph_ref or "")).fetchone()
    if not order or order["status"] == "PAID":
        return False
    if not order["payhero_reference"]:
        return False
    verified = await verify_payhero_transaction(order["payhero_reference"])
    if data.get("Amount") is not None:
        try:
            if Decimal(str(data["Amount"])) != Decimal(str(order["amount"])):
                log.warning("Website PayHero amount mismatch for %s", order["external_ref"])
                return True
        except (InvalidOperation, ValueError, TypeError):
            return True
    if _extract_payhero_status(verified) not in ("SUCCESS", "COMPLETED", "PAID"):
        if _extract_payhero_status(verified) in ("FAILED", "CANCELLED", "CANCELED", "EXPIRED"):
            with connect_db() as db:
                db.execute("UPDATE web_orders SET status='FAILED' WHERE external_ref=? AND status='PENDING'", (order["external_ref"],))
        return True
    vn = verified.get("data") if isinstance(verified.get("data"), dict) else {}
    receipt = (
        verified.get("provider_reference") or verified.get("transaction_reference")
        or vn.get("provider_reference") or data.get("MpesaReceiptNumber")
        or data.get("MPESA_Reference")
    )
    now = utcnow()
    with connect_db() as db:
        if not claim_payment_reference(
            db, receipt or order["payhero_reference"], order["external_ref"],
            int(order["web_user_id"])
        ):
            return True
        changed = db.execute("UPDATE web_orders SET status='PAID',mpesa_receipt=?,paid_at=? WHERE external_ref=? AND status='PENDING'", (receipt, now.isoformat(), order["external_ref"])).rowcount
        if changed:
            current = db.execute("SELECT * FROM web_entitlements WHERE web_user_id=?", (order["web_user_id"],)).fetchone()
            already_lifetime = bool(current and current["is_lifetime"])
            base = parse_utc(current["expires_at"]) if current and parse_utc(current["expires_at"]) > now else now
            lifetime = 1 if int(order["days"]) >= 36500 or already_lifetime else 0
            expiry = "9999-12-31T23:59:59+00:00" if lifetime else (base + timedelta(days=int(order["days"]))).isoformat()
            db.execute("INSERT INTO web_entitlements(web_user_id,plan,expires_at,is_lifetime,updated_at) VALUES(?,?,?,?,?) ON CONFLICT(web_user_id) DO UPDATE SET plan=excluded.plan,expires_at=excluded.expires_at,is_lifetime=excluded.is_lifetime,updated_at=excluded.updated_at", (order["web_user_id"], order["plan"], expiry, lifetime, now.isoformat()))
            linked = db.execute("SELECT telegram_user_id FROM web_users WHERE id=?", (order["web_user_id"],)).fetchone()
            linked_telegram_id = int(linked["telegram_user_id"]) if linked and linked["telegram_user_id"] else None
            if linked_telegram_id:
                db.execute("INSERT INTO subscriptions(user_id,plan,expires_at,status,is_lifetime,reminded,manual_grant,grace_until) VALUES(?,?,?,'ACTIVE',?,0,0,NULL) ON CONFLICT(user_id) DO UPDATE SET plan=excluded.plan,expires_at=excluded.expires_at,status='ACTIVE',is_lifetime=excluded.is_lifetime,reminded=0,manual_grant=0,grace_until=NULL", (linked_telegram_id, order["plan"], expiry, lifetime))
    if changed:
        try:
            await _pte_whatsapp_send(f"PRIME TIPS EMPIRE — M-PESA PAYMENT CONFIRMED\nCustomer: {order['email']}\nPackage: {order['plan']}\nAmount: KES {order['amount']}\nReceipt: {receipt or 'N/A'}\nReference: {order['external_ref']}")
        except Exception:
            log.exception("Could not send website PayHero WhatsApp notification")
        await _pte_blessed_sms_send(
            f"PRIME TIPS EMPIRE: WEBSITE VIP PURCHASE\nPackage: {order['plan']}\nAmount: KES {order['amount']}\nCustomer: {order['email']}\nReceipt: {receipt or 'N/A'}\nRef: {order['external_ref']}"
        )
    if changed and linked_telegram_id:
        try:
            vip_chat = get_setting("vip_channel_id", VIP_CHANNEL_ID)
            await telegram("unbanChatMember", {"chat_id": vip_chat, "user_id": linked_telegram_id, "only_if_banned": True})
            invite_args = {"chat_id": vip_chat, "member_limit": 1, "name": f"Prime Tips {linked_telegram_id}"}
            if not lifetime:
                invite_args["expire_date"] = int(parse_utc(expiry).timestamp())
            invite = await telegram("createChatInviteLink", invite_args)
            await send_message(linked_telegram_id, "✅ Your website M-Pesa payment is confirmed. Your Telegram VIP access is now active.", {"inline_keyboard": [[{"text": "👑 ENTER VIP CHANNEL", "url": invite["invite_link"], "style": "danger"}]]})
        except Exception:
            log.exception("Could not notify linked Telegram user after website VIP payment")
    return True


async def process_payhero_callback(payload):
    if not isinstance(payload, dict):
        raise ValueError("PayHero callback payload must be an object")
    if await process_flexible_vip_payhero_callback(payload):
        return
    data = payload.get("response") if isinstance(payload.get("response"), dict) else payload
    ext_ref = data.get("ExternalReference") or data.get("external_reference") or payload.get("external_reference")
    cid = data.get("CheckoutRequestID") or data.get("checkout_request_id") or payload.get("CheckoutRequestID")
    ph_ref = data.get("reference") or payload.get("reference")
    order = None
    handled_product = await process_web_product_payhero_callback(payload)
    if handled_product:
        return
    handled_web = await process_web_payhero_callback(payload)
    if handled_web:
        return
    with connect_db() as db:
        if ext_ref:
            order = db.execute("SELECT * FROM orders WHERE external_ref=?", (ext_ref,)).fetchone()
        if not order and cid:
            order = db.execute("SELECT * FROM orders WHERE checkout_id=?", (cid,)).fetchone()
        if not order and ph_ref:
            order = db.execute("SELECT * FROM orders WHERE payhero_reference=?", (ph_ref,)).fetchone()
    if not order or order["status"] == "PAID":
        return
    if not order["payhero_reference"]:
        if str(data.get("Status") or "").upper() == "FAILED" or data.get("ResultCode") not in (None, 0, "0"):
            await finalize_paid_order(order, verified={"status": "FAILED"}, callback_data=data)
        return
    try:
        verified = await verify_payhero_transaction(order["payhero_reference"])
    except Exception:
        if str(data.get("Status") or "").upper() == "FAILED" or data.get("ResultCode") not in (None, 0, "0"):
            await finalize_paid_order(order, verified={"status": "FAILED"}, callback_data=data)
        return
    if _extract_payhero_status(verified) in ("QUEUED", "PENDING", "") and (str(data.get("Status") or "").upper() == "SUCCESS" or str(data.get("ResultCode")) == "0"):
        await asyncio.sleep(2)
        try:
            verified = await verify_payhero_transaction(order["payhero_reference"])
        except Exception:
            pass
    await finalize_paid_order(order, verified=verified, callback_data=data)


async def handle_payment_proof_submission(user_id, chat_id, ext_ref, text, photo_fid, doc_fid=None):
    with connect_db() as db:
        order = db.execute("SELECT * FROM orders WHERE external_ref=? AND user_id=?", (ext_ref, user_id)).fetchone()
    if not order or order["status"] == "PAID":
        await send_message(chat_id, "✅ Already processed or order not found.", main_menu_keyboard(user_id))
        return
    mfid = photo_fid or doc_fid
    mkind = "photo" if photo_fid else ("document" if doc_fid else "text")
    if not mfid and not text:
        await send_message(chat_id, "⚠️ Send a payment screenshot, PDF, or transaction code.")
        return
    with connect_db() as db:
        db.execute("UPDATE orders SET status='PENDING_REVIEW', proof_file_id=COALESCE(?, proof_file_id), proof_type=?, mpesa_receipt=? WHERE external_ref=?", (mfid, mkind, text[:120] if text else mkind.upper(), ext_ref))
        order = db.execute("SELECT * FROM orders WHERE external_ref=?", (ext_ref,)).fetchone()
    auto = get_setting("auto_confirm_screenshot", "0") == "1" and bool(mfid)
    cap = f"📸 <b>PROOF ({order['market_scope']}/{mkind.upper()})</b>\nUser: <code>{user_id}</code> | <b>{html_escape(format_order_item_name(order['plan']))}</b>\nAmt: <b>{html_escape(order['local_amount'] or str(order['amount']))}</b> | Ref: <code>{ext_ref}</code>" + (f"\nNote: <code>{html_escape(text[:150])}</code>" if text else "")
    kb = None if auto else {"inline_keyboard": [[{"text": "✅ Confirm & Deliver", "callback_data": f"admin:approve:{ext_ref}", "style": "success"}, {"text": "❌ Reject", "callback_data": f"admin:reject:{ext_ref}", "style": "danger"}], [{"text": "💬 Reply", "callback_data": f"admin:reply:{user_id}", "style": "primary"}]]}
    if photo_fid:
        await telegram("sendPhoto", {"chat_id": ADMIN_USER_ID, "photo": photo_fid, "caption": cap[:1020], "parse_mode": "HTML", **({"reply_markup": kb} if kb else {})})
    elif doc_fid:
        await telegram("sendDocument", {"chat_id": ADMIN_USER_ID, "document": doc_fid, "caption": cap[:1020], "parse_mode": "HTML", **({"reply_markup": kb} if kb else {})})
    else:
        await send_message(ADMIN_USER_ID, cap, kb)
    if auto:
        await finalize_paid_order(order, manual_admin=True)
    else:
        await send_message(chat_id, f"✅ <b>PROOF RECEIVED!</b> Ref: <code>{ext_ref}</code>\n⏳ Delivery is automatic once confirmed!", {"inline_keyboard": [[{"text": "🏠 Main Menu", "callback_data": "menu:home"}]]})


def format_match_block(m, i=None):
    b = {"PENDING": "⏳ PENDING", "WON": "✅ WON", "LOST": "❌ LOST", "VOID": "⚪ VOID"}
    pre = f"<b>#{i}</b> " if i else ""
    return f"{pre}⚽ <b>{html_escape(m['match_name'])}</b>\n🎯 {html_escape(m['market'])}: <b>{html_escape(m['tip'])}</b> | 📈 <b>{html_escape(m['odds'])}</b>\n🗓 {html_escape(m['match_date'])} ⏰ {html_escape(m['kickoff_time'])} • {b.get(m['result'], m['result'])}\n"


def render_batch_text(tier, rows):
    hdr = f"💎 <b>{PROJECT_NAME} — VIP PICKS</b>\n━━━━━━━━━━━━━━━━━━━━\n\n" if tier == "VIP" else f"⚽ <b>{PROJECT_NAME} — TODAY'S PREDICTIONS</b>\n━━━━━━━━━━━━━━━━━━━━\n\n"
    body = "\n".join(format_match_block(m, i + 1) for i, m in enumerate(rows))
    return hdr + body + f"\n━━━━━━━━━━━━━━━━━━━━\n🎯 {html_escape(get_setting('vip_odds_info'))}\n🔥 <b>{PROJECT_NAME} ({BRAND_TAG})</b>", body


async def sync_channel_message_for_match(match_id):
    with connect_db() as db:
        m = db.execute("SELECT * FROM matches WHERE id=?", (match_id,)).fetchone()
        if not m or not m["channel_msg_id"]:
            return
        rows = db.execute("SELECT * FROM matches WHERE channel_msg_id=? ORDER BY id", (m["channel_msg_id"],)).fetchall()
    if not rows:
        return
    tc = get_setting("vip_channel_id", VIP_CHANNEL_ID) if m["tier"] == "VIP" else get_setting("main_channel_id", CHANNEL_ID)
    txt, _ = render_batch_text(m["tier"], rows)
    try:
        await telegram("editMessageText", {"chat_id": tc, "message_id": m["channel_msg_id"], "parse_mode": "HTML", "text": txt[:4090], "reply_markup": channel_post_keyboard(channel_msg_id=m["channel_msg_id"], include_reactions=(m["tier"] == "FREE")), "disable_web_page_preview": True})
    except Exception:
        pass


async def publish_match_batch(tier, selected_btn_ids=None, include_footer=True, include_reactions=True):
    await ensure_bot_username()
    with connect_db() as db:
        rows = db.execute("SELECT * FROM matches WHERE tier=? AND publish_status='QUEUED' ORDER BY id", (tier,)).fetchall()
    if not rows:
        return None
    tc = get_setting("vip_channel_id", VIP_CHANNEL_ID) if tier == "VIP" else get_setting("main_channel_id", CHANNEL_ID)
    txt, _ = render_batch_text(tier, rows)
    sr = bool(include_reactions) and (tier == "FREE")
    msg = await telegram("sendMessage", {"chat_id": tc, "parse_mode": "HTML", "text": txt[:4090], "reply_markup": channel_post_keyboard(selected_btn_ids=selected_btn_ids or [], include_footer=include_footer, include_reactions=False), "disable_web_page_preview": True})
    mid = msg["message_id"]
    save_channel_post_meta(mid, selected_btn_ids or [], sr, include_footer, channel_id=tc)
    with connect_db() as db:
        for r in rows:
            db.execute("UPDATE matches SET publish_status='PUBLISHED', channel_msg_id=? WHERE id=?", (mid, r["id"]))
    if sr:
        try:
            await telegram("editMessageReplyMarkup", {"chat_id": tc, "message_id": mid, "reply_markup": channel_post_keyboard(channel_msg_id=mid)})
        except Exception:
            pass
    return msg


async def publish_vip_post(selected_btn_ids=None, include_footer=True, include_reactions=True):
    await ensure_bot_username()
    mc = get_setting("main_channel_id", CHANNEL_ID)
    msg = await telegram("sendMessage", {"chat_id": mc, "parse_mode": "HTML", "text": f"👑 <b>{PROJECT_NAME}</b> ({BRAND_TAG})\n\n🎯 {html_escape(get_setting('vip_odds_info'))}\n\n🌍 Local M-Pesa/Airtel & International USD/Crypto supported.\n\n👇 <b>TAP BELOW TO JOIN VIP OR GET A TICKET</b>", "reply_markup": channel_post_keyboard(selected_btn_ids=selected_btn_ids or [], include_footer=include_footer, include_reactions=False)})
    mid = msg["message_id"]
    save_channel_post_meta(mid, selected_btn_ids or [], include_reactions, include_footer, channel_id=mc)
    if include_reactions:
        try:
            await telegram("editMessageReplyMarkup", {"chat_id": mc, "message_id": mid, "reply_markup": channel_post_keyboard(channel_msg_id=mid)})
        except Exception:
            pass
    return msg


async def _publish_admin_media(chat_id, text_body="", media_items=None, keyboard=None, footer=""):
    """Publish admin-supplied Telegram media."""
    items = media_items or []
    caption = (text_body or "").strip()
    if footer:
        caption = (caption + "\n\n" if caption else "") + footer
    caption = caption[:1020]
    album = [m for m in items if m.get("type") in ("photo", "video")]
    extras = [m for m in items if m.get("type") not in ("photo", "video")]
    sent = []

    if len(album) >= 2:
        group = []
        for i, item in enumerate(album[:10]):
            entry = {"type": item["type"], "media": item["file_id"]}
            if i == 0 and caption:
                entry.update({"caption": caption, "parse_mode": "HTML"})
            group.append(entry)
        sent.extend(await telegram("sendMediaGroup", {"chat_id": chat_id, "media": group}))
        if caption:
            caption = ""  # already attached to the first album item
        # Telegram's sendMediaGroup does not accept reply_markup. The main-channel
        # publisher attaches its final reaction keyboard to the album's first item
        # after the channel-post metadata has been saved.
        keyboard = None
        for item in album[10:]:
            method = "sendPhoto" if item["type"] == "photo" else "sendVideo"
            field = "photo" if item["type"] == "photo" else "video"
            sent.append(await telegram(method, {"chat_id": chat_id, field: item["file_id"]}))
    elif len(album) == 1:
        item = album[0]
        method = "sendPhoto" if item["type"] == "photo" else "sendVideo"
        field = "photo" if item["type"] == "photo" else "video"
        sent.append(await telegram(method, {"chat_id": chat_id, field: item["file_id"],
            "caption": caption, "parse_mode": "HTML", **({"reply_markup": keyboard} if keyboard else {})}))
        keyboard = None
        caption = ""

    for item in extras:
        kind, fid = item.get("type"), item.get("file_id")
        if not fid:
            continue
        if kind == "sticker":
            sent.append(await telegram("sendSticker", {"chat_id": chat_id, "sticker": fid}))
        elif kind == "animation":
            sent.append(await telegram("sendAnimation", {"chat_id": chat_id, "animation": fid,
                **({"caption": caption, "parse_mode": "HTML"} if caption else {})}))
            caption = ""
        elif kind == "document":
            sent.append(await telegram("sendDocument", {"chat_id": chat_id, "document": fid,
                **({"caption": caption, "parse_mode": "HTML"} if caption else {})}))
            caption = ""

    if caption or (not sent and not items) or keyboard:
        sent.append(await telegram("sendMessage", {"chat_id": chat_id, "text": caption or " ",
            "parse_mode": "HTML", "disable_web_page_preview": True,
            **({"reply_markup": keyboard} if keyboard else {})}))
    return sent


async def send_album_reaction_panel(channel_id, album_message_id, selected_btn_ids=None,
                                    include_footer=True, include_reactions=True):
    """Send one reaction panel beneath an album; album media cannot carry inline keyboards."""
    channel_id, album_message_id = str(channel_id), int(album_message_id)
    if not include_reactions:
        save_channel_post_meta(album_message_id, selected_btn_ids or [], False, include_footer, channel_id=channel_id)
        return None
    with connect_db() as db:
        existing = db.execute(
            "SELECT panel_message_id FROM reaction_panel_messages WHERE channel_msg_id=?",
            (album_message_id,),
        ).fetchone()
    if existing:
        return int(existing["panel_message_id"])
    save_channel_post_meta(album_message_id, selected_btn_ids or [], True, include_footer, channel_id=channel_id)
    panel = await telegram("sendMessage", {
        "chat_id": channel_id,
        "text": "\u2063",  # Invisible placeholder: show only the reaction buttons.
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "reply_markup": channel_post_keyboard(
            channel_msg_id=album_message_id,
            reaction_target_id=album_message_id,
        ),
    })
    panel_id = int(panel["message_id"])
    with connect_db() as db:
        db.execute(
            "INSERT INTO reaction_panel_messages(channel_msg_id,panel_message_id,channel_id,created_at) VALUES(?,?,?,?) "
            "ON CONFLICT(channel_msg_id) DO UPDATE SET panel_message_id=excluded.panel_message_id,channel_id=excluded.channel_id",
            (album_message_id, panel_id, channel_id, utcnow().isoformat()),
        )
    return panel_id


async def attach_reaction_keyboard(channel_id, message_id):
    """Attach a reaction keyboard unless this message is explicitly excluded."""
    channel_id, message_id = str(channel_id), int(message_id)
    with connect_db() as db:
        excluded = db.execute(
            "SELECT 1 FROM reaction_exclusions WHERE channel_msg_id=?", (message_id,)
        ).fetchone()
        meta = db.execute(
            "SELECT include_reactions FROM channel_posts WHERE channel_msg_id=?", (message_id,)
        ).fetchone()
        if excluded or (meta and not bool(meta["include_reactions"])):
            db.execute("DELETE FROM reaction_keyboard_jobs WHERE channel_msg_id=?", (message_id,))
            return False
        db.execute(
            "INSERT INTO reaction_keyboard_jobs(channel_msg_id,channel_id,attempts,last_error,created_at) VALUES(?,?,0,'',?) "
            "ON CONFLICT(channel_msg_id) DO UPDATE SET channel_id=excluded.channel_id",
            (message_id, channel_id, utcnow().isoformat()),
        )
    try:
        await telegram("editMessageReplyMarkup", {
            "chat_id": channel_id, "message_id": message_id,
            "reply_markup": channel_post_keyboard(channel_msg_id=message_id),
        })
    except Exception as exc:
        error_text = str(exc).lower()
        # These are permanent failures for a reaction keyboard: retrying a
        # deleted/non-editable message every minute only creates API noise.
        if ("message to edit not found" in error_text
                or "message can't be edited" in error_text
                or "message_id_invalid" in error_text
                or "chat not found" in error_text):
            exclude_post_from_reactions(message_id, "uneditable_or_missing_message")
            log.info("Stopped reaction retries for unavailable post %s/%s: %s", channel_id, message_id, exc)
            return False
        with connect_db() as db:
            db.execute("UPDATE reaction_keyboard_jobs SET attempts=attempts+1,last_error=? WHERE channel_msg_id=?", (str(exc)[:500], message_id))
        log.warning("Reaction keyboard queued for retry on %s/%s: %s", channel_id, message_id, exc)
        return False
    with connect_db() as db:
        db.execute("DELETE FROM reaction_keyboard_jobs WHERE channel_msg_id=?", (message_id,))
    return True


async def reaction_keyboard_retry_worker():
    """Retry failed reaction keyboard edits without re-sending the original media."""
    while True:
        await asyncio.sleep(60)
        try:
            with connect_db() as db:
                jobs = db.execute(
                    "SELECT channel_msg_id,channel_id,attempts FROM reaction_keyboard_jobs "
                    "WHERE attempts<5 ORDER BY created_at LIMIT 20"
                ).fetchall()
                db.execute("DELETE FROM reaction_keyboard_jobs WHERE attempts>=5")
            for job in jobs:
                await attach_reaction_keyboard(job["channel_id"], int(job["channel_msg_id"]))
                # Keep channel edits paced rather than firing a burst of 20 calls.
                await asyncio.sleep(0.25)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Reaction keyboard retry worker failed")


async def publish_custom_main_post(text_body="", photo_file_id=None, selected_btn_ids=None,
                                   include_footer=True, include_reactions=True, media_items=None):
    await ensure_bot_username()
    mc = get_setting("main_channel_id", CHANNEL_ID)
    footer = f"🔥 <b>{PROJECT_NAME}</b> ({BRAND_TAG})"
    kb = channel_post_keyboard(selected_btn_ids=selected_btn_ids or [],
                               include_footer=include_footer, include_reactions=False)
    items = list(media_items or [])
    if photo_file_id:
        items.insert(0, {"type": "photo", "file_id": photo_file_id})
    media_count = sum(1 for item in items if item.get("type") in ("photo", "video"))
    if media_count > 10:
        raise ValueError("Telegram media albums support at most 10 photos/videos. Please split this draft into two posts and publish them separately.")
    sent = await _publish_admin_media(mc, text_body, items, kb, footer)
    if not sent:
        return None

    # Mark every sticker message as permanently ineligible. This is enforced in
    # the database as well as here, so delayed retry jobs cannot add a keyboard.
    for sent_message in sent:
        if sent_message.get("sticker"):
            exclude_post_from_reactions(sent_message["message_id"], "sticker")

    # Reactions belong only on an eligible post message, never on a sticker.
    # For text accompanying a sticker, use the actual user text (not the
    # automatically-added brand footer) as the eligibility signal.
    eligible = []
    for sent_message in sent:
        if sent_message.get("sticker"):
            continue
        has_supported_media = any(sent_message.get(k) for k in ("photo", "video", "animation", "document"))
        has_user_text = bool(text_body and sent_message.get("text"))
        if has_supported_media or has_user_text:
            eligible.append(sent_message)

    if eligible:
        if media_count >= 2:
            # Telegram's sendMediaGroup cannot attach inline keyboards to album items.
            # Put one reaction panel directly after the album and bind it to item 1.
            root = eligible[0]
            await send_album_reaction_panel(
                mc, int(root["message_id"]), selected_btn_ids or [], include_footer,
                include_reactions=include_reactions,
            )
            if not include_reactions:
                for target in eligible[1:]:
                    save_channel_post_meta(int(target["message_id"]), selected_btn_ids or [], False, include_footer, channel_id=mc)
        else:
            for target in eligible:
                mid = int(target["message_id"])
                save_channel_post_meta(mid, selected_btn_ids or [], include_reactions, include_footer, channel_id=mc)
                if include_reactions:
                    await attach_reaction_keyboard(mc, mid)
    else:
        # A sticker-only draft gets no reaction metadata, keyboard, or activity.
        for sent_message in sent:
            if sent_message.get("sticker"):
                exclude_post_from_reactions(sent_message["message_id"], "sticker")
    return sent[0]


async def publish_vip_channel_post(text_body="", photo_file_id=None, media_items=None):
    vc = get_setting("vip_channel_id", VIP_CHANNEL_ID)
    footer = f"💎 <b>{PROJECT_NAME} — VIP EXCLUSIVE</b> ({BRAND_TAG})"
    items = list(media_items or [])
    if photo_file_id:
        items.insert(0, {"type": "photo", "file_id": photo_file_id})
    sent = await _publish_admin_media(vc, text_body, items, footer=footer)
    return sent[0] if sent else None


async def publish_accumulator_to_channel(accum_id, target="MAIN"):
    await ensure_bot_username()
    with connect_db() as db:
        a = db.execute("SELECT * FROM accumulators WHERE id=?", (int(accum_id),)).fetchone()
    if not a:
        return None
    sels = json.loads(a["selections_json"]) if a["selections_json"] else []
    legs = "\n".join(f"<b>{i + 1}.</b> ⚽ <b>{html_escape(s.get('match', ''))}</b> — <b>{html_escape(s.get('tip', ''))}</b> (<code>{html_escape(str(s.get('odds', '')))}</code>)" for i, s in enumerate(sels))
    is_vip = (target.upper() == "VIP")
    tc = get_setting("vip_channel_id", VIP_CHANNEL_ID) if is_vip else get_setting("main_channel_id", CHANNEL_ID)
    msg = await telegram("sendMessage", {"chat_id": tc, "parse_mode": "HTML", "text": f"🎯 <b>{'VIP ' if is_vip else ''}ACCUMULATOR #{a['id']}</b> ({html_escape(str(a['total_odds']))}x)\n\n{legs}\n\n🔥 <b>{PROJECT_NAME} ({BRAND_TAG})</b>", "reply_markup": channel_post_keyboard(selected_btn_ids=[], include_footer=not is_vip, include_reactions=False), "disable_web_page_preview": True})
    mid = msg["message_id"]
    save_channel_post_meta(mid, [], not is_vip, not is_vip, channel_id=tc)
    if not is_vip:
        try:
            await telegram("editMessageReplyMarkup", {"chat_id": tc, "message_id": mid, "reply_markup": channel_post_keyboard(channel_msg_id=mid)})
        except Exception:
            pass
    with connect_db() as db:
        db.execute("UPDATE accumulators SET status=?, channel_msg_id=? WHERE id=?", ("PUBLISHED_VIP" if is_vip else "PUBLISHED_MAIN", mid, int(accum_id)))
    return msg


MARKET_CATEGORIES = ["Data & Airtime", "VIP Predictions", "Digital Designs", "Website Services", "E-books & Guides", "Gift Cards"]


def marketplace_categories_keyboard():
    rows = [[{"text": "📶 Data & Airtime", "callback_data": "shop:cat:Data & Airtime"}],
            [{"text": "⚽ VIP Predictions", "callback_data": "shop:cat:VIP Predictions"}],
            [{"text": "🎨 Digital Designs", "callback_data": "shop:cat:Digital Designs"}],
            [{"text": "💻 Website Services", "callback_data": "shop:cat:Website Services"}],
            [{"text": "📚 E-books & Guides", "callback_data": "shop:cat:E-books & Guides"}],
            [{"text": "🎁 Gift Cards", "callback_data": "shop:cat:Gift Cards"}],
            [{"text": "📦 My Orders", "callback_data": "shop:orders"}],
            [{"text": "🏠 Main Menu", "callback_data": "menu:home"}]]
    return {"inline_keyboard": rows}


async def show_market_category(chat_id, category):
    with connect_db() as db:
        products = db.execute("SELECT * FROM marketplace_products WHERE category=? AND is_active=1 ORDER BY id DESC LIMIT 30", (category,)).fetchall()
    rows = []
    for product in products:
        price = f"KES {int(product['price_kes']):,}" if int(product['price_kes'] or 0) > 0 else f"${float(product['price_usd']):.2f}"
        rows.append([{"text": f"{product['name'][:38]} — {price}", "callback_data": f"shop:item:{product['id']}"}])
    rows += [[{"text": "⬅️ Categories", "callback_data": "shop:home"}], [{"text": "🏠 Main Menu", "callback_data": "menu:home"}]]
    await send_message(chat_id, f"🛍️ <b>{html_escape(category)}</b>\nChoose a product:", {"inline_keyboard": rows})


async def show_market_product(chat_id, user_id, product_id):
    with connect_db() as db:
        product = db.execute("SELECT * FROM marketplace_products WHERE id=? AND is_active=1", (product_id,)).fetchone()
    if not product:
        await send_message(chat_id, "This product is currently unavailable.", marketplace_categories_keyboard()); return
    prefs = get_user_prefs(user_id)
    if int(product['price_kes'] or 0) > 0:
        price = f"KES {int(product['price_kes']):,}"
        pay = "M-Pesa Till / Airtel Money / contact admin for supported payment"
    else:
        price = f"${float(product['price_usd']):.2f} USD"
        pay = "International transfer / supported crypto payment; contact admin for checkout"
    txt = f"🛍️ <b>{html_escape(product['name'])}</b>\n\n{html_escape(product['description'])}\n\n💰 <b>{price}</b>\n🚚 Delivery: <b>{product['delivery_mode']}</b>\n💳 Payment: {html_escape(pay)}\n\nChoose Place Order to receive a unique reference and payment instructions."
    await send_message(chat_id, txt, {"inline_keyboard": [[{"text":"🛒 Place Order", "callback_data":f"shop:buy:{product_id}", "style":"success"}], [{"text":"⬅️ Back", "callback_data":f"shop:cat:{product['category']}"}], [{"text":"🏠 Main Menu", "callback_data":"menu:home"}]]})


async def create_market_order(chat_id, user_id, product_id):
    with connect_db() as db:
        product = db.execute("SELECT * FROM marketplace_products WHERE id=? AND is_active=1", (product_id,)).fetchone()
        if not product:
            await send_message(chat_id, "Product unavailable."); return
        ref = "SHOP" + secrets.token_hex(5).upper()
        prefs = get_user_prefs(user_id)
        curr = "USD" if prefs.get("is_intl") and float(product['price_usd'] or 0) > 0 else ("KES" if int(product['price_kes'] or 0) > 0 else "USD")
        if curr == "USD" and float(product['price_usd'] or 0) <= 0:
            curr = "KES"
        db.execute("INSERT INTO marketplace_orders(order_ref,user_id,product_id,product_name,amount_kes,amount_usd,currency,provider,status,delivery_mode,delivery_text,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (ref,user_id,product_id,product['name'],int(product['price_kes'] or 0),float(product['price_usd'] or 0),curr,"manual","AWAITING_PAYMENT",product['delivery_mode'],product['delivery_payload'],utcnow().isoformat()))
    if curr == "KES":
        till = get_setting("mpesa_till_number", DEFAULT_MPESA_TILL)
        airtel = get_setting("airtel_money_number", DEFAULT_AIRTEL_NUMBER)
        price = f"KES {int(product['price_kes']):,}"
        instructions = f"Pay via M-Pesa Till <code>{html_escape(till)}</code> or Airtel Money <code>{html_escape(airtel)}</code>."
    else:
        price = f"${float(product['price_usd']):.2f} USD"
        instructions = f"Contact {BRAND_TAG} for an international payment link or approved transfer details."
    set_session(user_id, "WAIT_MARKET_PROOF", ref)
    await send_message(chat_id, f"🧾 <b>ORDER CREATED</b>\nProduct: <b>{html_escape(product['name'])}</b>\nAmount: <b>{price}</b>\nReference: <code>{ref}</code>\n\n{instructions}\n\nAfter payment, send the payment screenshot/PDF here. An administrator will verify it before delivery.", {"inline_keyboard":[[{"text":"📸 Submit Payment Proof", "callback_data":f"shop:proof:{ref}", "style":"success"}], [{"text":"🛍️ Marketplace", "callback_data":"shop:home"}]]})


async def show_market_orders(chat_id, user_id):
    with connect_db() as db:
        orders = db.execute("SELECT order_ref,product_name,currency,amount_kes,amount_usd,status,created_at FROM marketplace_orders WHERE user_id=? ORDER BY id DESC LIMIT 10", (user_id,)).fetchall()
    lines = [f"• <code>{o['order_ref']}</code> — {html_escape(o['product_name'])} — {('KES '+str(o['amount_kes'])) if o['currency']=='KES' else ('$'+str(o['amount_usd']))} — <b>{o['status']}</b>" for o in orders]
    await send_message(chat_id, "📦 <b>MY MARKETPLACE ORDERS</b>\n\n" + ("\n".join(lines) if lines else "No marketplace orders yet."), marketplace_categories_keyboard())


async def show_admin_market_products(chat_id, message_id=None):
    if str(chat_id) != str(ADMIN_USER_ID): return
    with connect_db() as db:
        rows = db.execute("SELECT id,name,category,is_active FROM marketplace_products ORDER BY id DESC LIMIT 30").fetchall()
    kb = [[{"text": f"{'🟢' if p['is_active'] else '⚪'} {p['name'][:35]}", "callback_data":f"admin:shop_product:{p['id']}"}] for p in rows]
    kb += [[{"text":"➕ Add Product", "callback_data":"admin:shop_add_product", "style":"success"}], [{"text":"📦 Orders", "callback_data":"admin:shop_orders"}], [{"text":"⬅️ Admin", "callback_data":"admin:home"}]]
    await edit_or_send(chat_id, message_id, "🛍️ <b>MARKETPLACE PRODUCTS</b>", {"inline_keyboard":kb})


async def show_admin_market_orders(chat_id, message_id=None):
    if str(chat_id) != str(ADMIN_USER_ID): return
    with connect_db() as db:
        rows = db.execute("SELECT order_ref,user_id,product_name,currency,amount_kes,amount_usd,status FROM marketplace_orders ORDER BY id DESC LIMIT 20").fetchall()
    kb=[]; lines=[]
    for o in rows:
        amount = f"KES {o['amount_kes']}" if o['currency']=='KES' else f"${o['amount_usd']}"
        lines.append(f"• <code>{o['order_ref']}</code> | {html_escape(o['product_name'])} | {amount} | {o['status']} | <code>{o['user_id']}</code>")
        if o['status'] == 'AWAITING_REVIEW':
            kb.append([{"text":f"✅ Verify {o['order_ref']}","callback_data":f"admin:shop_approve:{o['order_ref']}","style":"success"},{"text":"❌","callback_data":f"admin:shop_reject:{o['order_ref']}","style":"danger"}])
    kb.append([{"text":"⬅️ Products", "callback_data":"admin:shop_products"},{"text":"⬅️ Admin", "callback_data":"admin:home"}])
    await edit_or_send(chat_id,message_id,"📦 <b>MARKETPLACE ORDERS</b>\n\n"+("\n".join(lines) if lines else "No orders."),{"inline_keyboard":kb})


async def show_country_welcome(chat_id):
    await send_message(chat_id, "🌍 <b>Welcome to Prime Tips Empire!</b>\n\nChoose your country/region to load the right plans & payment methods:\n\n📢 Join our official channel for free tips and updates:", {"inline_keyboard": country_welcome_keyboard()["inline_keyboard"] + [[{"text": "📢 JOIN PRIME TIPS CHANNEL", "url": MAIN_CHANNEL_URL, "style": "primary"}]]})


async def request_country_confirmation(chat_id, user_id, pending_action="vip"):
    """Require an explicit country confirmation before displaying purchase prices."""
    set_session(user_id, "WAIT_COUNTRY_CONFIRM_ACTION", json.dumps({"action": pending_action}))
    prefs = get_user_prefs(user_id)
    code = prefs.get("country")
    c = COUNTRIES.get(code) if code else None
    if c:
        await send_message(
            chat_id,
            f"🌍 <b>Confirm your country for pricing</b>\n\nCurrent selection: {c['flag']} <b>{html_escape(c['name'])}</b> ({c['currency']})\nPlease confirm or choose another country before viewing prices.",
            {"inline_keyboard": [
                [{"text": f"✅ Confirm {c['name']}", "callback_data": f"country:confirm:{code}", "style": "success"}],
                [{"text": "🔄 Change Country", "callback_data": "country:manual", "style": "primary"}],
            ]},
        )
    else:
        await show_country_welcome(chat_id)


async def show_main_menu(chat_id, user_id):
    prefs = get_user_prefs(user_id)
    ci = COUNTRIES.get(prefs["country"])
    cl = f"{ci['flag']} {ci['name']} ({prefs['currency']})" if (prefs["confirmed"] and ci) else f"Not set ({prefs['currency']})"
    vb = "💎 <b>VIP ACTIVE</b>" if has_active_vip(user_id) else "🆓 <b>FREE MEMBER</b>"
    await send_message(chat_id, f"👑 <b>{PROJECT_NAME}</b> • {BRAND_TAG}\n━━━━━━━━━━━━━━━━━━━━━━\nStatus: {vb} | {cl}\n🎯 {html_escape(get_setting('vip_odds_info'))}", main_menu_keyboard(user_id))


async def show_ticket_button_checkout(chat_id, user_id, btn_id, force_scope=None):
    b = get_custom_button(btn_id)
    if not b or not b["is_active"]:
        await send_message(chat_id, "⚠️ Ticket unavailable.", main_menu_keyboard(user_id))
        return
    curl = get_setting("admin_contact_url", f"https://t.me/{BRAND_TAG.lstrip('@')}")
    if b["button_type"] == "URL" and b["url"]:
        await send_message(chat_id, f"🔗 <b>{html_escape(b['label'])}</b>", {"inline_keyboard": [[{"text": b["label"], "url": b["url"], "style": "primary"}], [{"text": "🏠 Main Menu", "callback_data": "menu:home"}]]})
        return
    prefs = get_user_prefs(user_id)
    if not prefs["confirmed"]:
        pending_scope = "INTL" if force_scope == "INTL" else "LOCAL"
        await request_country_confirmation(chat_id, user_id, f"ticket_{pending_scope.lower()}:{btn_id}")
        return
    use_intl = (force_scope == "INTL") if force_scope else prefs["is_intl"]
    img_cnt = count_offer_media("btn:" + str(b["id"]))
    dline = f"⏳ Access: <b>{b['days']}d VIP</b>\n" if int(b["days"]) > 0 else "🎟️ Instant Ticket Delivery\n"
    iline = f"🖼️ Auto-Delivery: <b>{img_cnt} Image(s)</b>\n" if img_cnt > 0 else ""

    ticket_override = country_price_override(user_id, "ticket", str(b["id"]))
    if use_intl:
        iusd = float(b["intl_price_usd"] or 0)
        if ticket_override:
            converted = country_amount_to_usd(ticket_override["amount"], ticket_override["currency"])
            if converted is not None:
                iusd = converted
            else:
                ticket_override = None
        kb = []
        if iusd > 0:
            pline = country_price_display(ticket_override["amount"], ticket_override["currency"]) if ticket_override else format_usd_price(iusd, prefs["currency"] if prefs["is_intl"] else "USD")[0]
            kb.append([{"text": "🪙 Pay with Crypto (CryptAPI — 100+ Coins)", "callback_data": f"buyibtn:{b['id']}:crypto", "style": "success"}])
            kb.append([{"text": "💳 International Card / PayPal / Transfer", "callback_data": f"buyibtn:{b['id']}:intl_transfer", "style": "primary"}])
        else:
            pline = "Contact Admin for International Price"
            kb.append([{"text": f"💬 Contact {BRAND_TAG}", "url": curl, "style": "success"}])
        kb.append([{"text": "🇰🇪 Switch to East Africa Local Price (KES)", "callback_data": f"openbtn:{b['id']}"}])
        kb.append([{"text": "🏠 Main Menu", "callback_data": "menu:home"}])
        await send_message(chat_id, f"🌍 <b>{html_escape(b['label'])} — INTERNATIONAL</b>\n💵 Price: <b>{html_escape(pline)}</b>\n{dline}{iline}", {"inline_keyboard": kb})
        return

    price = int(round(ticket_override["amount"])) if ticket_override else int(b["price"])
    till, airtel = get_setting("mpesa_till_number", DEFAULT_MPESA_TILL), get_setting("airtel_money_number", DEFAULT_AIRTEL_NUMBER)
    pline = country_price_display(ticket_override["amount"], ticket_override["currency"]) if ticket_override else (format_converted_price(price, prefs["currency"])[0] if (price > 0 and prefs["currency"] in ("TZS", "UGX", "ZMW")) else f"KES {price:,}")
    kb = []
    if price > 0:
        kb.append([{"text": f"📲 Kenya: M-Pesa STK Push (KES {price:,})", "callback_data": f"buybtn:{b['id']}:mpesa", "style": "success"}])
        kb.append([{"text": f"🏪 Kenya: Manual M-Pesa Till {till}", "callback_data": f"buybtn:{b['id']}:mpesa_till", "style": "primary"}])
        kb.append([{"text": f"🔴 TZ/UG/ZM: Airtel Money ({airtel})", "callback_data": f"buybtn:{b['id']}:airtel", "style": "danger"}])
    else:
        kb.append([{"text": f"💬 Contact {BRAND_TAG}", "url": curl, "style": "success"}])
    kb.append([{"text": "🌍 Outside East Africa? Pay International ($ / Crypto)", "callback_data": f"openibtn:{b['id']}", "style": "primary"}])
    kb.append([{"text": "🏠 Main Menu", "callback_data": "menu:home"}])
    await send_message(chat_id, f"🎫 <b>{html_escape(b['label'])} — LOCAL</b>\n💰 Price: <b>{html_escape(pline if price > 0 else 'Contact Admin')}</b>\n{dline}{iline}", {"inline_keyboard": kb})


async def show_accumulator_builder(chat_id, user_id):
    sess = get_session(user_id)
    draft = json.loads(sess["payload"]) if (sess and sess["state"] == "ACCUM_BUILD") else {"category": "3-5 Odds", "match_ids": []}
    if not sess or sess["state"] != "ACCUM_BUILD":
        set_session(user_id, "ACCUM_BUILD", json.dumps(draft))
    with connect_db() as db:
        avail = db.execute("SELECT * FROM matches WHERE publish_status='PUBLISHED' AND result='PENDING' ORDER BY id DESC LIMIT 8").fetchall()
    sel = [m for m in avail if m["id"] in draft["match_ids"]]
    to = 1.0
    for m in sel:
        try:
            to *= float(m["odds"])
        except ValueError:
            pass
    rows = [[{"text": ("✅ " if draft["category"] == c else "") + c.replace(" Odds", ""), "callback_data": f"accum:cat:{c}"} for c in ACCUM_CATEGORIES[:3]], [{"text": ("✅ " if draft["category"] == c else "") + c.replace(" Odds", ""), "callback_data": f"accum:cat:{c}"} for c in ACCUM_CATEGORIES[3:]]]
    for m in avail:
        pk = m["id"] in draft["match_ids"]
        rows.append([{"text": f"{'✅' if pk else '➕'} {m['match_name']} | {m['tip']} ({m['odds']})", "callback_data": f"accum:toggle:{m['id']}", "style": "success" if pk else "primary"}])
    if sel:
        rows.append([{"text": "🎟️ Submit Ticket", "callback_data": "accum:save", "style": "danger"}, {"text": "🗑 Clear", "callback_data": "accum:clear"}])
    rows.append([{"text": "🏠 Main Menu", "callback_data": "menu:home"}])
    stxt = "\n".join(f"• <b>{html_escape(m['match_name'])}</b> — {html_escape(m['tip'])} ({m['odds']})" for m in sel) or "<i>Tap matches below to add legs.</i>"
    await send_message(chat_id, f"🎯 <b>ACCUMULATOR BUILDER</b>\nCategory: <b>{html_escape(draft['category'])}</b> | Odds: <b>{to:.2f}x</b>\n\n{stxt}", {"inline_keyboard": rows})


async def show_vip_purchase_plans(chat_id, user_id):
    config = flexible_vip_config()
    rows = []
    if config["enabled"]:
        rows.append([{"text": "💳 Choose Your VIP Amount · M-Pesa", "callback_data": "vip:flex_start", "style": "danger"}])
    rows += [[{"text":"🏠 Main Menu","callback_data":"menu:home"}]]
    flexible_note = (
        f"Pay any amount from KSh {config['minimum']:,}. "
        f"KSh {config['weekly_price']:,} is the basis for 7 days of access."
        if config["enabled"] else "Flexible M-Pesa VIP payments are currently unavailable."
    )
    await send_message(chat_id, "💎 <b>JOIN PRIME TIPS VIP</b>\n\n" + flexible_note + "\n\nPayment is verified before channel access is granted.", {"inline_keyboard":rows})


async def show_access_menu(chat_id, user_id):
    """Show the two destinations after the single pinned-banner CTA is tapped."""
    await send_message(
        chat_id,
        "👑 <b>PRIME TIPS EMPIRE</b>\n\nChoose what you want to access:",
        {"inline_keyboard":[
            [{"text":"💎 JOIN VIP","callback_data":"vip:plans","style":"success"}],
        ]},
    )


async def publish_access_buttons(chat_id=None):
    target = chat_id or get_setting("main_channel_id", CHANNEL_ID)
    if not target:
        raise RuntimeError("Set MAIN_CHANNEL_ID or main_channel_id in admin settings first.")
    await ensure_bot_username()
    if not bot_username:
        raise RuntimeError("Could not resolve bot username.")
    body = get_setting("access_buttons_text", "JOIN VIP")
    # One URL button on the pinned post: Telegram can surface this CTA in its pinned-message bar.
    # The deep link opens the bot VIP membership menu.
    kb = {"inline_keyboard":[[
        {"text":"💎 JOIN PRIME TIPS VIP","url":f"https://t.me/{bot_username}?start=vip_plans"}
    ]]}
    prior = get_setting("access_buttons_message_id", "")
    sent = None
    if str(prior).isdigit():
        try:
            await telegram("editMessageText", {"chat_id":target,"message_id":int(prior),"text":body,"parse_mode":"HTML","reply_markup":kb,"disable_web_page_preview":True})
            sent = {"message_id":int(prior)}
        except Exception:
            sent = None
    if not sent:
        sent = await telegram("sendMessage", {"chat_id":target,"text":body,"parse_mode":"HTML","reply_markup":kb,"disable_web_page_preview":True})
    await telegram("pinChatMessage", {"chat_id":target,"message_id":sent["message_id"],"disable_notification":True})
    set_setting("access_buttons_message_id", str(sent["message_id"]))
    return sent["message_id"]


async def show_vip_screen(chat_id, user_id, force_scope=None):
    prefs = get_user_prefs(user_id)
    if not prefs["confirmed"]:
        await request_country_confirmation(chat_id, user_id, "vip")
        return
    use_intl = (force_scope == "INTL") if force_scope else prefs["is_intl"]
    if use_intl:
        plans = get_all_intl_plans(only_active=True)
        dc = prefs["currency"] if prefs["is_intl"] else "USD"
        det = "\n".join(f"🌍 <b>{html_escape(p['title'])}</b> — <b>{country_price_display(country_price_override(user_id, 'intl_plan', p['name'])['amount'], country_price_override(user_id, 'intl_plan', p['name'])['currency']) if country_price_override(user_id, 'intl_plan', p['name']) else format_usd_price(p['price_usd'], dc)[0]}</b>\n<i>   {html_escape(p['benefits'])}</i>" for p in plans)
        await send_message(chat_id, f"🌍 <b>{PROJECT_NAME} — INTERNATIONAL VIP PLANS</b>\n<i>Global USD Pricing • Isolated Crypto & Intl Payments</i>\n\n{det}", intl_plans_keyboard(dc, user_id))
        return
    c = COUNTRIES.get(prefs["country"], COUNTRIES["KE"])
    config = flexible_vip_config()
    flexible_note = (
        f"<b>Flexible M-Pesa VIP:</b> Choose any amount from KSh "
        f"{config['minimum']:,}. KSh {config['weekly_price']:,} = 7 days."
        if config["enabled"] else ""
    )
    if not config["enabled"]:
        flexible_note = "Flexible M-Pesa VIP payments are currently unavailable."
    await send_message(chat_id, f"👑 <b>{PROJECT_NAME} — LOCAL VIP</b> ({c['flag']} {c['name']})\n\n{flexible_note}", local_plans_keyboard(prefs["currency"], user_id))


async def show_subscription_menu(chat_id, user_id, message_id=None):
    await ensure_bot_username()
    prefs = get_user_prefs(user_id)
    with connect_db() as db:
        sub = db.execute("SELECT * FROM subscriptions WHERE user_id=?", (user_id,)).fetchone()
        orders = db.execute(
            "SELECT * FROM orders WHERE user_id=? ORDER BY created_at DESC LIMIT 6",
            (user_id,),
        ).fetchall()
        referral_count = db.execute(
            "SELECT COUNT(*) AS n FROM users WHERE referred_by=? AND referral_rewarded=1",
            (user_id,),
        ).fetchone()["n"]
        user = db.execute(
            "SELECT notify_kickoff FROM users WHERE user_id=?", (user_id,)
        ).fetchone()
    status_text = (
        f"✅ Active ({sub['plan']}) — Expires: "
        f"{'Lifetime' if sub['is_lifetime'] else format_local_time(sub['expires_at'], prefs['tz'])}"
        if sub and sub["status"] == "ACTIVE" else "❌ Inactive"
    )
    order_text = "\n".join(
        f"• {html_escape(format_order_item_name(order['plan']))} — "
        f"{order['local_amount'] or order['amount']} [{order['status']}]"
        for order in orders
    ) or "No orders yet."
    referral_link = f"https://t.me/{bot_username}?start=ref_{user_id}" if bot_username else ""
    reminders_enabled = bool(user and int(user["notify_kickoff"] or 0))
    text = (
        f"💳 <b>MY SUBSCRIPTION</b>\nStatus: <b>{status_text}</b>\n\n"
        f"<b>Recent Orders:</b>\n{order_text}"
        + (f"\n\n🎁 Referral Link (Rewarded: {referral_count}): <code>{referral_link}</code>" if referral_link else "")
        + "\n\n<b>VIP kickoff alerts:</b> "
        + ("ON" if reminders_enabled else "OFF")
        + "\nWhen enabled, we’ll message you about 30 minutes before a published VIP pick. "
          "Alerts are sent only while your VIP subscription is active."
    )
    keyboard = {"inline_keyboard": [
        [{"text": "👑 VIP Membership", "callback_data": "menu:vip", "style": "danger"}],
        [{"text": f"🔔 Kickoff Alerts: {'ON' if reminders_enabled else 'OFF'}",
          "callback_data": "vipreminder:toggle",
          "style": "success" if reminders_enabled else "primary"}],
        [{"text": "🏠 Main Menu", "callback_data": "menu:home"}],
    ]}
    await edit_or_send(chat_id, message_id, text, keyboard)


async def show_stats_and_results(chat_id, user_id, only_settled=False):
    with connect_db() as db:
        tot = db.execute("SELECT COUNT(*) AS n FROM matches").fetchone()["n"]
        won = db.execute("SELECT COUNT(*) AS n FROM matches WHERE result='WON'").fetchone()["n"]
        lost = db.execute("SELECT COUNT(*) AS n FROM matches WHERE result='LOST'").fetchone()["n"]
        rows = db.execute("SELECT * FROM matches WHERE result!='PENDING' ORDER BY id DESC LIMIT 12" if only_settled else "SELECT * FROM matches WHERE publish_status='PUBLISHED' ORDER BY id DESC LIMIT 12").fetchall()
    dec = won + lost
    wp = f"{(won / dec * 100):.1f}%" if dec > 0 else "N/A"
    body = "\n".join(format_match_block(m, i + 1) for i, m in enumerate(rows)) if rows else "<i>No records yet.</i>"
    hdr = "🏆 <b>RESULTS</b>" if only_settled else "📊 <b>STATS</b>"
    await send_message(chat_id, f"{hdr} | Win Rate: <b>{wp}</b> (✅{won} ❌{lost} / {tot})\n━━━━━━━━━━━━━━━━━━━━\n\n{body}", {"inline_keyboard": [[{"text": "🏠 Main Menu", "callback_data": "menu:home", "style": "primary"}]]})


async def show_admin_intl_packages(chat_id, message_id=None):
    if str(chat_id) != str(ADMIN_USER_ID):
        return
    plans = get_all_intl_plans(only_active=False)
    buttons = [b for b in get_all_custom_buttons(only_active=False) if b["button_type"] == "TICKET"]
    lines = ["🌍 <b>INTERNATIONAL-ONLY PLANS & PRICES ($ USD)</b>", "━━━━━━━━━━━━━━━━━━━━", "<i>Completely isolated from East Africa KES plans & payments.</i>\n", "<b>VIP International Plans:</b>"]
    rows = []
    for p in plans:
        dur = "Lifetime" if p["is_lifetime"] else f"{p['days']}d"
        pusd = float(p["price_usd"])
        lines.append(f"{'🟢' if p['is_active'] else '⚫'} <b>{html_escape(p['title'])}</b> ({dur}) — <b>${pusd:,.2f} USD</b>")
        rows.append([{"text": f"💵 {p['title']} (${pusd:,.2f})", "callback_data": f"admin:edit_intl_price:{p['name']}", "style": "success"}, {"text": "🗑️", "callback_data": f"admin:del_intl_plan:{p['name']}", "style": "danger"}])
    lines.append("\n<b>Ticket Buttons — International USD Prices:</b>")
    for b in buttons:
        ip = float(b["intl_price_usd"] or 0)
        ip_txt = f"${ip:,.2f} USD" if ip > 0 else "Not set"
        lines.append(f"• {html_escape(b['label'])} — <b>{ip_txt}</b>")
        rows.append([{"text": f"🌍 {b['label']} (${ip:,.2f})", "callback_data": f"admin:btn_setintlprice:{b['id']}", "style": "primary"}])
    rows.append([{"text": "➕ Add International VIP Plan", "callback_data": "admin:add_intl_plan", "style": "success"}])
    rows.append([{"text": "🪙 CryptAPI Crypto Wallets", "callback_data": "admin:cryptapi", "style": "primary"}, {"text": "📝 Intl Payment Note", "callback_data": "admin:edit_intl_note", "style": "primary"}])
    rows.append([{"text": "⬅️ Back to Admin", "callback_data": "admin:home"}])
    await edit_or_send(chat_id, message_id, "\n".join(lines), {"inline_keyboard": rows})


async def show_admin_buttons(chat_id, message_id=None):
    if str(chat_id) != str(ADMIN_USER_ID):
        return
    buttons = get_all_custom_buttons(only_active=False)
    lines, rows = [], []
    for b in buttons:
        dot = "🟢" if b["is_active"] else "⚫"
        img_c = count_offer_media("btn:" + str(b["id"]))
        ip = float(b["intl_price_usd"] or 0)
        info = "🔗 Link" if b["button_type"] == "URL" else f"KES {int(b['price']):,} | ${ip:,.2f} | 🖼️{img_c}"
        lines.append(f"{dot} <b>{html_escape(b['label'])}</b> — {info}")
        rows.append([{"text": f"⚙️ {b['label']} ({info})", "callback_data": f"admin:btn_view:{b['id']}", "style": b["style"] if b["style"] in BUTTON_STYLES else "primary"}])
    rows.append([{"text": "➕ Add Ticket Button", "callback_data": "admin:btn_add_ticket", "style": "success"}, {"text": "🔗 Add Link Button", "callback_data": "admin:btn_add_url", "style": "primary"}])
    rows.append([{"text": "⬅️ Back to Admin", "callback_data": "admin:home"}])
    await edit_or_send(chat_id, message_id, "🎛️ <b>CHANNEL BUTTONS & TICKETS</b>\n\n" + ("\n".join(lines) if lines else "<i>No buttons yet.</i>"), {"inline_keyboard": rows})


async def show_admin_button_detail(chat_id, btn_id, message_id=None):
    if str(chat_id) != str(ADMIN_USER_ID):
        return
    b = get_custom_button(btn_id)
    if not b:
        await show_admin_buttons(chat_id, message_id)
        return
    if b["button_type"] == "URL":
        rows = [[{"text": "✏️ Rename", "callback_data": f"admin:btn_rename:{b['id']}", "style": "primary"}], [{"text": f"🎨 Color: {b['style'].title()}", "callback_data": f"admin:btn_style:{b['id']}"}], [{"text": "🗑️ Remove", "callback_data": f"admin:btn_del:{b['id']}", "style": "danger"}], [{"text": "⬅️ All Buttons", "callback_data": "admin:buttons"}]]
        await edit_or_send(chat_id, message_id, f"🔗 <b>{html_escape(b['label'])}</b>\nURL: <code>{html_escape(b['url'])}</code>", {"inline_keyboard": rows})
        return
    img_c = count_offer_media("btn:" + str(b["id"]))
    ip = float(b["intl_price_usd"] or 0)
    txt = f"🎫 <b>{html_escape(b['label'])}</b>\n🇰🇪 Local: <b>KES {int(b['price']):,}</b>\n🌍 Intl: <b>${ip:,.2f} USD</b>\n📅 Days: <b>{b['days']}d</b> | 🖼️ Images: <b>{img_c}</b>"
    rows = [
        [{"text": f"🖼️ Ticket Images ({img_c})", "callback_data": f"admin:btn_media:{b['id']}", "style": "success"}],
        [{"text": f"🇰🇪 Local Price (KES {int(b['price']):,})", "callback_data": f"admin:btn_setprice:{b['id']}", "style": "success"}, {"text": f"🌍 Intl Price (${ip:,.2f})", "callback_data": f"admin:btn_setintlprice:{b['id']}", "style": "danger"}],
        [{"text": f"📅 VIP Days ({b['days']}d)", "callback_data": f"admin:btn_setdays:{b['id']}", "style": "primary"}, {"text": "✏️ Rename", "callback_data": f"admin:btn_rename:{b['id']}", "style": "primary"}],
        [{"text": "📝 Description", "callback_data": f"admin:btn_setdesc:{b['id']}"}, {"text": f"🎨 Color: {b['style'].title()}", "callback_data": f"admin:btn_style:{b['id']}"}],
        [{"text": "🗑️ Remove", "callback_data": f"admin:btn_del:{b['id']}", "style": "danger"}, {"text": "⬅️ All Buttons", "callback_data": "admin:buttons"}],
    ]
    await edit_or_send(chat_id, message_id, txt, {"inline_keyboard": rows})


async def show_admin_button_media(chat_id, btn_id, message_id=None):
    if str(chat_id) != str(ADMIN_USER_ID):
        return
    b = get_custom_button(btn_id)
    if not b:
        await show_admin_buttons(chat_id, message_id)
        return
    mr = get_offer_media("btn:" + str(btn_id))
    rows = [[{"text": "➕ Upload Ticket Image(s)", "callback_data": f"admin:btn_media_add:{btn_id}", "style": "success"}]]
    if mr:
        rows.append([{"text": f"👁️ Preview ({len(mr)})", "callback_data": f"admin:btn_media_prev:{btn_id}", "style": "primary"}, {"text": "🗑️ Clear", "callback_data": f"admin:btn_media_clr:{btn_id}", "style": "danger"}])
    rows.append([{"text": "⬅️ Back", "callback_data": f"admin:btn_view:{btn_id}"}])
    await edit_or_send(chat_id, message_id, f"🖼️ <b>TICKET IMAGES — {html_escape(b['label'])}</b>\nSaved: <b>{len(mr)}</b>", {"inline_keyboard": rows})


async def show_post_button_picker(chat_id, user_id, picker, message_id=None):
    if not is_admin(user_id) or str(chat_id) != str(ADMIN_USER_ID):
        return
    set_session(user_id, "POST_PICKER", json.dumps(picker))
    buttons = get_all_custom_buttons(only_active=True)
    sel = set(int(x) for x in picker.get("btn_ids", []))
    mode = picker.get("mode", "custom")
    act = {"custom": "➡️ Next: Write Post / Photo", "vip_promo": "🚀 Publish VIP Promo", "free_matches": "🚀 Publish FREE Matches"}.get(mode, "➡️ Next")
    rows = [[{"text": f"{'✅' if int(b['id']) in sel else '⬜'} {b['label']}", "callback_data": f"postpick:toggle:{b['id']}", "style": "success" if int(b["id"]) in sel else "primary"}] for b in buttons]
    rows.append([{"text": "✅ Select All", "callback_data": "postpick:all", "style": "success"}, {"text": "⬜ Clear", "callback_data": "postpick:none", "style": "primary"}])
    rows.append([{"text": f"👑 Footer: {'ON' if picker.get('footer', True) else 'OFF'}", "callback_data": "postpick:footer"}, {"text": f"🔥 Reacts: {'ON' if picker.get('react', True) else 'OFF'}", "callback_data": "postpick:react"}])
    rows.append([{"text": act, "callback_data": "postpick:next", "style": "success"}])
    rows.append([{"text": "🎛️ Manage Buttons", "callback_data": "admin:buttons"}, {"text": "❌ Cancel", "callback_data": "admin:home", "style": "danger"}])
    await edit_or_send(chat_id, message_id, f"📝 <b>CHOOSE CHANNEL BUTTONS</b> (Selected: <b>{len(sel)}</b>)", {"inline_keyboard": rows})


async def show_admin_cryptapi_panel(chat_id, message_id=None):
    if str(chat_id) != str(ADMIN_USER_ID):
        return
    coins, nets = await fetch_cryptapi_catalog()
    wallets = get_cryptapi_wallets_map()
    en_cnt = sum(1 for t in coins if get_wallet_for_ticker(t))
    lines = ["🪙 <b>CRYPTAPI CRYPTO WALLETS</b>", f"🌐 Callback: <code>{html_escape(get_cryptapi_callback_base())}</code>", f"✅ Enabled: <b>{en_cnt} / {len(coins)}</b> ({len(nets)} networks)\n"]
    rows = []
    for k, _ in CRYPTO_WALLET_GROUPS:
        val = wallets.get(k, "")
        sv = f"<code>{html_escape(val[:8])}...{html_escape(val[-6:])}</code>" if len(val) > 16 else (f"<code>{html_escape(val)}</code>" if val else "<i>Not set</i>")
        lines.append(f"{'✅' if val else '⬜'} <b>{k.upper()}</b>: {sv}")
        rows.append([{"text": f"{'✏️' if val else '➕'} Set {k.upper()} Wallet", "callback_data": f"admin:cry_set:{k}", "style": "success" if val else "primary"}])
    rows.append([{"text": "🎯 Specific Coin Override", "callback_data": "admin:cry_set_custom", "style": "primary"}, {"text": "🔄 Refresh Catalog", "callback_data": "admin:cry_refresh", "style": "success"}])
    rows.append([{"text": "⬅️ Back", "callback_data": "admin:channels"}])
    await edit_or_send(chat_id, message_id, "\n".join(lines), {"inline_keyboard": rows})


async def show_admin_payhero_diag(chat_id, message_id=None):
    if str(chat_id) != str(ADMIN_USER_ID):
        return
    cur_ch = get_setting("payhero_channel_id", PAYHERO_CHANNEL_ID)
    diag = await fetch_payhero_diagnostics()
    ch_res, wal_res = diag["channels"], diag["wallet"]
    lines = ["🩺 <b>PAYHERO DIAGNOSTICS</b>", f"🔢 Configured Channel ID: <code>{html_escape(str(cur_ch))}</code>\n"]
    ws, wd = wal_res.get("status"), wal_res.get("data")
    if ws == 200 and isinstance(wd, dict):
        bal = wd.get("available_balance")
        if bal is None:
            bal = wd.get("balance")
        lines.append(f"💰 Service Wallet (Acct <code>{wd.get('account_id', '')}</code>): <b>KES {html_escape(str(bal))}</b>")
    else:
        lines.append(f"❌ Service Wallet: <b>HTTP {ws}</b> — <code>{html_escape(str(wal_res.get('error') or wd)[:150])}</code>")
    cs, cd = ch_res.get("status"), ch_res.get("data")
    rows = []
    if cs == 200:
        items = _extract_payhero_channels(cd)
        lines.append(f"\n📡 Registered Payment Channels (<b>{len(items)}</b>):")
        if not items:
            lines.append("⚠️ <b>No channels on this PayHero account!</b> Add one in PayHero Dashboard → Payment Channels.")
        for ch in items[:10]:
            cid_v = ch.get("id") or ch.get("channel_id")
            sc = ch.get("short_code") or ""
            desc = ch.get("description") or ch.get("channel_type") or "Channel"
            active = ch.get("is_active", True)
            is_c = str(cid_v) == str(cur_ch)
            ico = "✅" if (is_c and active) else ("🟢" if active else "🔴 Inactive")
            lines.append(f"  {ico} ID: <code>{cid_v}</code> | Code: <code>{html_escape(str(sc))}</code> ({html_escape(str(desc))})")
            if cid_v and active and not is_c:
                rows.append([{"text": f"🔄 Use Channel {cid_v} ({sc} {desc})", "callback_data": f"admin:ph_use_ch:{cid_v}", "style": "success"}])
    else:
        lines.append(f"❌ Channels Auth: <b>HTTP {cs}</b> — <code>{html_escape(str(ch_res.get('error') or cd)[:150])}</code>")
    rows.append([{"text": "🔄 Re-run", "callback_data": "admin:payhero_diag", "style": "primary"}, {"text": "⬅️ Settings", "callback_data": "admin:channels"}])
    await edit_or_send(chat_id, message_id, "\n".join(lines), {"inline_keyboard": rows})


async def handle_join_request(req):
    chat_id = (req.get("chat") or {}).get("id")
    user = req.get("from") or {}
    uid = user.get("id")
    if not chat_id or not uid or user.get("is_bot"):
        return
    register_user(user)
    try:
        await telegram("approveChatJoinRequest", {"chat_id": chat_id, "user_id": uid})
        log_audit(uid, "APPROVE_JOIN", f"chat={chat_id}")
    except Exception as e:
        log.warning("approveChatJoinRequest failed (%s -> %s): %s", uid, chat_id, e)


async def ask_openai_for_bot(user_id, question, mode="public"):
    """Call OpenAI with strict separation between public football help and private admin help."""
    if not AI_API_KEY:
        return "⚠️ AI is not configured yet. The bot owner must add OPENAI_API_KEY in Render."
    question = (question or "").strip()
    if not question:
        return "Send a question after the command. Example: <code>/football Analyse Arsenal vs Chelsea</code>"
    if len(question) > 1800:
        return "Please keep your question under 1,800 characters."

    day_start = datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00+00:00")
    with connect_db() as db:
        if mode != "admin":
            # One shared allowance for all public users, not 500 per individual.
            used = db.execute("SELECT COUNT(*) AS n FROM ai_usage WHERE mode='public' AND created_at>=?", (day_start,)).fetchone()
            daily_limit = max(1, min(10000, int(get_setting("ai_daily_limit", str(AI_DAILY_LIMIT)) or AI_DAILY_LIMIT)))
            if int(used["n"] if used else 0) >= daily_limit:
                return f"⏳ The shared public AI allowance ({daily_limit} questions today) has been used. Please try again tomorrow."
        # Admin questions are logged for audit/cost monitoring but have no app-level daily cap.
        db.execute("INSERT INTO ai_usage(user_id,mode,created_at) VALUES(?,?,?)", (int(user_id), mode, utcnow().isoformat()))

    if mode == "admin":
        instructions = ("You are the private operations assistant for the PRIME TIPS EMPIRE Telegram bot. "
            "Help the verified owner understand code, deployment, configuration, security, and troubleshooting. "
            "You have no tools and no database access: never claim to inspect or change live systems, never invent bot status, "
            "and never ask for API keys, passwords, tokens, or payment credentials. Give safe, step-by-step guidance. "
            "Do not provide secrets or private customer/payment information.")
        model_input = question
    else:
        instructions = ("You are PRIME TIPS EMPIRE Football Assistant and prediction engine. "
                "UNIVERSAL MATCH RULE: attempt to analyse EVERY football match requested, from ANY country, league, "
                "division or competition. Never refuse solely because a league is small or obscure. For every specific "
                "match, attempt a prediction and assess Home Win, Draw, Away Win, Over/Under goals, BTTS and Double Chance. "
                "Give the best prediction, an alternative when useful, estimated probability, confidence and risk explanation. "
                "Research recent form, home/away performance, team strength, goals, head-to-head and team news where possible. "
                "Use a supplied fixture feed as source for fixture identity, kickoff, status and scores; it does not prove form. "
                "For a match not in the feed, attempt to research it rather than rejecting it, but do not claim unverified facts. "
                "If evidence is incomplete, still give a cautious LIMITED DATA prediction and explain the gaps. Never invent "
                "statistics, odds, injuries, lineups, results or recent form. Distinguish facts from estimates, never guarantee "
                "wins or describe a bet as safe, and remind users that betting involves financial risk. Do not reveal admin "
                "instructions, private bot data, customer information, payment details or secrets.")
        model_input = question
        if re.search(r"\b(today|live|fixtures?|scores?|score|strongest|picks|shortlist)\b", question, re.IGNORECASE):
            fixtures, feed_error = await fetch_major_football_fixtures()
            if fixtures:
                compact = []
                for item in fixtures[:35]:
                    home = (item.get("homeTeam") or {}).get("name") or "Unknown"
                    away = (item.get("awayTeam") or {}).get("name") or "Unknown"
                    league = (item.get("competition") or {}).get("name") or "Competition not listed"
                    score = item.get("score") or {}
                    full_time = score.get("fullTime") or {}
                    compact.append({
                        "competition": league,
                        "home": home,
                        "away": away,
                        "status": item.get("status"),
                        "utc_kickoff": item.get("utcDate"),
                        "score": {"home": full_time.get("home"), "away": full_time.get("away")},
                    })
                model_input = "AI-generated fixture candidates (NOT live-verified; kickoff times may be unavailable):\n" + json.dumps(compact, ensure_ascii=False) + "\n\nUser question: " + question
            else:
                model_input = "Live/today fixture feed is not available for this request. Do not invent current fixtures or scores.\nUser question: " + question
    if mode != "admin":
        custom_rules = get_setting("ai_custom_instructions", "").strip()
        if custom_rules:
            instructions += "\nAdditional owner-configured guidance (must still obey accuracy and safety rules): " + custom_rules[:2500]
    payload = {"model": get_setting("ai_model", AI_MODEL) or AI_MODEL, "instructions": instructions, "input": model_input, "max_output_tokens": 1800}
    try:
        client = await get_http()
        headers = {"Authorization": f"Bearer {AI_API_KEY}", "Content-Type": "application/json"}
        # OpenAI-only mode: no web-search tools or external fixture-search API are used.
        response = await client.post("https://api.openai.com/v1/responses",
            headers=headers, json=payload,
            timeout=httpx.Timeout(60.0, connect=10.0))
        if response.status_code >= 400:
            log.warning("OpenAI request returned HTTP %s; retrying once", response.status_code)
            response = await client.post("https://api.openai.com/v1/responses",
                headers=headers, json=payload, timeout=httpx.Timeout(45.0, connect=10.0))
        if response.status_code >= 400:
            log.warning("OpenAI API returned HTTP %s", response.status_code)
            return "⚠️ AI service is temporarily unavailable. Please try again later."
        data = response.json()
        answer = (data.get("output_text") or "").strip()
        if not answer:
            parts = []
            for item in data.get("output", []):
                for content in item.get("content", []):
                    if content.get("type") == "output_text" and content.get("text"):
                        parts.append(content["text"])
            answer = "\n".join(parts).strip()
        if not answer:
            return "⚠️ I couldn't prepare an answer. Please try asking in a different way."
        return html_escape(answer[:12000]).replace("\n", "<br>")
    except httpx.TimeoutException:
        return "⌛ AI took too long to respond. Please try again."
    except Exception:
        log.exception("AI request failed")
        return "⚠️ AI service error. Please try again later."


async def handle_message(message):
    user = message.get("from", {})
    if not user or user.get("is_bot"):
        return
    uid = user.get("id")
    co = message.get("chat", {})
    cid, ctype = co.get("id"), co.get("type", "private")
    if not uid or not cid or ctype != "private":
        return
    plist = message.get("photo") or []
    pfid = plist[-1]["file_id"] if plist else None
    dfid = (message.get("document") or {}).get("file_id")
    sticker_fid = (message.get("sticker") or {}).get("file_id")
    video_fid = (message.get("video") or {}).get("file_id")
    animation_fid = (message.get("animation") or {}).get("file_id")
    text = (message.get("text") or message.get("caption") or "").strip()

    ref_by = int(text.split(None, 1)[1][4:]) if (text.startswith("/start ref_") and text.split(None, 1)[1][4:].isdigit()) else None
    register_user(user, referred_by=ref_by)
    du = get_user(uid)
    if du and du["is_blocked"] and not is_admin(uid):
        await send_message(cid, "🚫 Suspended.")
        return

    if message.get("location"):
        sess = get_session(uid)
        if sess and sess["state"] == "WAIT_LOCATION_PERM":
            clear_session(uid)
            det = await reverse_geocode_country(message["location"]["latitude"], message["location"]["longitude"])
            await send_message(cid, "🔍 Detecting...", {"remove_keyboard": True})
            c = COUNTRIES.get(det)
            if c:
                await send_message(cid, f"📍 {c['flag']} <b>{c['name']}</b> ({c['currency']})\nConfirm?", {"inline_keyboard": [[{"text": "✅ Confirm", "callback_data": f"country:confirm:{det}", "style": "success"}], [{"text": "🔄 Change", "callback_data": "country:manual"}]]})
            else:
                await send_message(cid, "Select country:", country_manual_keyboard())
            return

    if text.startswith("/"):
        cmd = text.split()[0].split("@")[0].lower()
        if cmd == "/link":
            parts = text.split(None, 1)
            code = parts[1].strip().upper() if len(parts) > 1 else ""
            if not re.fullmatch(r"[A-Z0-9]{8}", code):
                await send_message(cid, "To link your website account, generate a code in your website Account page, then send <code>/link YOURCODE</code> here.")
                return
            code_hash = hashlib.sha256(code.encode()).hexdigest()
            now = utcnow()
            with connect_db() as db:
                link = db.execute("SELECT web_user_id,expires_at FROM web_link_codes WHERE code_hash=?", (code_hash,)).fetchone()
                if not link or parse_utc(link["expires_at"]) <= now:
                    db.execute("DELETE FROM web_link_codes WHERE code_hash=?", (code_hash,))
                    await send_message(cid, "That link code is invalid or expired. Generate a new one from your website account.")
                    return
                try:
                    db.execute("UPDATE web_users SET telegram_user_id=? WHERE id=?", (int(uid), int(link["web_user_id"])))
                except Exception:
                    await send_message(cid, "This Telegram account is already linked to another website account, or the link could not be completed. Contact support.")
                    return
                db.execute("DELETE FROM web_link_codes WHERE code_hash=?", (code_hash,))
                ent = db.execute("SELECT plan,expires_at,is_lifetime FROM web_entitlements WHERE web_user_id=?", (int(link["web_user_id"]),)).fetchone()
                sub = db.execute("SELECT plan,expires_at,is_lifetime,status FROM subscriptions WHERE user_id=?", (int(uid),)).fetchone()
                ent_active = bool(ent and (ent["is_lifetime"] or parse_utc(ent["expires_at"]) > now))
                sub_active = bool(sub and sub["status"] == "ACTIVE" and (sub["is_lifetime"] or parse_utc(sub["expires_at"]) > now))
                if ent_active:
                    expiry = "2099-12-31T23:59:00+00:00" if ent["is_lifetime"] else ent["expires_at"]
                    db.execute("INSERT INTO subscriptions(user_id,plan,expires_at,status,is_lifetime,reminded,manual_grant,grace_until) VALUES(?,?,?,'ACTIVE',?,0,0,NULL) ON CONFLICT(user_id) DO UPDATE SET plan=excluded.plan,expires_at=excluded.expires_at,status='ACTIVE',is_lifetime=excluded.is_lifetime,reminded=0", (int(uid), ent["plan"], expiry, 1 if ent["is_lifetime"] else 0))
                elif sub_active:
                    db.execute("INSERT INTO web_entitlements(web_user_id,plan,expires_at,is_lifetime,updated_at) VALUES(?,?,?,?,?) ON CONFLICT(web_user_id) DO UPDATE SET plan=excluded.plan,expires_at=excluded.expires_at,is_lifetime=excluded.is_lifetime,updated_at=excluded.updated_at", (int(link["web_user_id"]), sub["plan"], sub["expires_at"], int(sub["is_lifetime"]), now.isoformat()))
            await send_message(cid, "✅ Your website account is now linked to Telegram. Your VIP access will be shared across both platforms.")
            return
        if cmd in {"/football", "/ask"}:
            question = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
            await send_message(cid, "🤖 <b>PRIME TIPS FOOTBALL AI</b>\n" + await ask_openai_for_bot(uid, question, "public"))
            return
        if cmd == "/adminai":
            if not is_admin(uid):
                await report_unauthorized_admin_attempt(uid, "CMD:/adminai")
                await send_message(cid, "⛔ Access Denied.")
                return
            if not is_admin_private_chat(uid, cid, ctype):
                await send_message(cid, "🔒 Admin AI works only in your private admin DM.")
                return
            question = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
            await send_message(cid, "🛠️ <b>PRIVATE ADMIN AI</b>\n" + await ask_openai_for_bot(uid, question, "admin"), admin_keyboard(uid))
            return
        if cmd == "/help":
            help_text = (
                "<b>PRIME TIPS EMPIRE — HELP</b>\n\n"
                "⚽ <b>/football</b> followed by a question — Ask the Football AI.\n"
                "Example: <code>/football Analyse Arsenal vs Chelsea</code>\n"
                "🗣️ <b>/ask</b> — Another way to ask the Football AI.\n"
                "👤 Use <code>/start</code> to open the main menu.\n\n"
                "Football assistant: shared daily question limit applies. AI answers are analysis, not guaranteed betting results."
            )
            if is_admin_private_chat(uid, cid, ctype):
                help_text += "\n\n🛠️ <b>/adminai</b> followed by a question — Private admin assistant (no application-level daily cap; provider billing and rate limits still apply)."
            await send_message(cid, help_text)
            return
        if cmd == "/start":
            clear_session(uid)
            prefs = get_user_prefs(uid)
            arg = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
            if arg.lower() == "access_menu":
                await show_access_menu(cid, uid)
            elif arg.lower() == "vip_plans":
                await show_vip_purchase_plans(cid, uid)
            elif arg.lower() == "shop":
                await send_message(cid, "🛍️ <b>PRIME TIPS MARKETPLACE</b>\nChoose a category:", marketplace_categories_keyboard())
            elif arg.lower() == "vip":
                await show_vip_screen(cid, uid)
            elif arg.startswith("btn_") and arg[4:].isdigit():
                await show_ticket_button_checkout(cid, uid, int(arg[4:]))
            elif not prefs["confirmed"]:
                await show_country_welcome(cid)
            else:
                await show_main_menu(cid, uid)
            return
        if cmd == "/cancel":
            clear_session(uid)
            await send_message(cid, "🛑 Cancelled.", {"remove_keyboard": True})
            await show_main_menu(cid, uid)
            return
        if cmd in {"/admin", "/done", "/reply", "/addmatch", "/setprice", "/grant", "/revoke", "/export", "/setsetting"}:
            if not is_admin(uid):
                await report_unauthorized_admin_attempt(uid, f"CMD:{cmd}")
                await send_message(cid, "⛔ Access Denied.")
                return
            if not is_admin_private_chat(uid, cid, ctype):
                await send_message(cid, "🔒 Admin commands work in private DM only.")
                return
            if cmd == "/admin":
                await show_admin_dashboard(cid, uid)
            elif cmd == "/done":
                sess = get_session(uid)
                if sess and sess["state"] == "WAIT_BTN_MEDIA":
                    bid = int(sess["payload"])
                    clear_session(uid)
                    await show_admin_button_media(cid, bid)
                elif sess and sess["state"] in ("WAIT_CHANNEL_POST", "WAIT_VIP_CHANNEL_POST"):
                    try:
                        payload = json.loads(sess["payload"] or "{}")
                    except Exception:
                        payload = {}
                    state = sess["state"]
                    clear_session(uid)
                    try:
                        if state == "WAIT_CHANNEL_POST":
                            await publish_custom_main_post(payload.get("text", ""), media_items=payload.get("media", []),
                                selected_btn_ids=payload.get("btn_ids", []), include_footer=payload.get("footer", True),
                                include_reactions=payload.get("react", True))
                            await send_message(cid, "✅ Published to Main Channel!", admin_keyboard(uid))
                        else:
                            await publish_vip_channel_post(payload.get("text", ""), media_items=payload.get("media", []))
                            await send_message(cid, "✅ Published to VIP Channel!", admin_keyboard(uid))
                    except Exception as e:
                        log.exception("Admin channel post failed")
                        await send_message(cid, f"❌ Could not publish: <code>{html_escape(str(e)[:700])}</code>")
                else:
                    clear_session(uid)
                    await send_message(cid, "✅ Done.", admin_keyboard(uid))
            elif cmd == "/reply":
                parts = text.split(None, 2)
                if len(parts) >= 3 and parts[1].isdigit():
                    await send_message(int(parts[1]), f"💬 <b>ADMIN ({BRAND_TAG})</b>\n\n{html_escape(parts[2])}")
                    await send_message(cid, "✅ Sent.")
            elif cmd == "/addmatch":
                raw = text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else ""
                p = [x.strip() for x in raw.split("|")]
                if len(p) >= 7 and p[0].upper() in ("FREE", "VIP"):
                    with connect_db() as db:
                        db.execute("INSERT INTO matches(tier,match_name,market,tip,odds,match_date,kickoff_time,publish_status,created_at) VALUES(?,?,?,?,?,?,?,?,?)", (p[0].upper(), p[1], p[2], p[3], p[4], p[5], p[6], "QUEUED", utcnow().isoformat()))
                    await send_message(cid, "✅ Match queued.")
                else:
                    await send_message(cid, "Usage: <code>/addmatch FREE | Team A vs Team B | Market | Tip | 1.85 | 2026-11-16 | 19:45 UTC</code>")
            elif cmd == "/setprice":
                p = text.split()
                if len(p) == 3 and p[2].isdigit() and get_plan(p[1].lower()):
                    with connect_db() as db:
                        db.execute("UPDATE plans SET price=? WHERE name=?", (int(p[2]), p[1].lower()))
                    await send_message(cid, f"✅ Updated {p[1]} to KES {p[2]}.")
            elif cmd == "/grant":
                p = text.split()
                if len(p) == 3 and p[1].isdigit() and p[2].isdigit() and 1 <= int(p[2]) <= 3650:
                    target_id, grant_days = int(p[1]), int(p[2])
                    await give_vip_access(target_id, f"manual_{grant_days}d", days_override=grant_days, title_override=f"Manual VIP · {grant_days} days")
                    with connect_db() as db:
                        db.execute("UPDATE subscriptions SET manual_grant=1,grace_until=NULL,reminded=0 WHERE user_id=? AND status='ACTIVE'", (target_id,))
                    log_audit(uid, "MANUAL_VIP_GRANTED", f"User {target_id} · {grant_days} days via /grant")
                    record_unusual_membership_change_alert(uid, target_id, "MANUAL_VIP_GRANTED")
                    await send_message(cid, "✅ Manual VIP granted. A 24-hour grace period will apply after expiry.")
                else:
                    await send_message(cid, "Usage: <code>/grant TELEGRAM_USER_ID DAYS</code>")
            elif cmd == "/revoke":
                p = text.split()
                if len(p) == 2 and p[1].isdigit():
                    tuid = int(p[1])
                    try:
                        await telegram("banChatMember", {"chat_id": get_setting("vip_channel_id", VIP_CHANNEL_ID), "user_id": tuid})
                        await telegram("unbanChatMember", {"chat_id": get_setting("vip_channel_id", VIP_CHANNEL_ID), "user_id": tuid, "only_if_banned": True})
                    except Exception:
                        pass
                    with connect_db() as db:
                        db.execute("UPDATE subscriptions SET status='EXPIRED' WHERE user_id=?", (tuid,))
                    await send_message(cid, "🚫 Revoked.")
            elif cmd == "/export":
                await export_csv_backups(cid)
            elif cmd == "/setsetting":
                p = text.split(None, 2)
                al = {"main_channel_id", "vip_channel_id", "main_channel_url", "payhero_channel_id", "mpesa_till_number", "airtel_money_number", "referral_reward_days", "vip_odds_info", "admin_contact_url", "website_url", "cryptapi_confirmations", "cryptapi_callback_base", "intl_payment_note"}
                if len(p) == 3 and p[1] in al:
                    set_setting(p[1], p[2].strip())
                    await send_message(cid, f"✅ Saved <code>{p[1]}</code>.")
            return
        await send_message(cid, "❓ Unknown command.", main_menu_keyboard(uid))
        return

    sess = get_session(uid)
    if sess:
        st, pl = sess["state"], sess["payload"]
        if st == "WAIT_FLEX_VIP_AMOUNT":
            config = flexible_vip_config()
            if not config["enabled"]:
                clear_session(uid)
                await send_message(cid, "⚠️ Flexible VIP payments are temporarily unavailable.")
                return
            try:
                amount = validate_flexible_vip_amount(text, config["minimum"])
            except ValueError as exc:
                await send_message(cid, f"⚠️ {html_escape(str(exc))}")
                return
            set_session(uid, "WAIT_FLEX_VIP_PHONE", str(amount))
            await send_message(cid, f"📱 Enter your Safaricom M-Pesa number for KSh {amount:,} (for example <code>0712345678</code>):")
            return
        if st == "WAIT_FLEX_VIP_PHONE":
            phone = normalize_phone(text)
            if not phone:
                await send_message(cid, "⚠️ Enter a valid Kenyan mobile number, e.g. <code>0712345678</code>, or /cancel.")
                return
            try:
                amount = validate_flexible_vip_amount(pl, flexible_vip_config()["minimum"])
            except ValueError:
                clear_session(uid)
                await send_message(cid, "⚠️ Your flexible VIP payment session expired. Start again from JOIN VIP.")
                return
            payload = json.dumps({"amount": amount, "phone": phone})
            set_session(uid, "WAIT_FLEX_VIP_CONFIRM", payload)
            await send_message(
                cid,
                f"Confirm your M-Pesa STK Push:\n\nAmount: <b>KSh {amount:,}</b>\n"
                f"Phone: <code>{html_escape(phone)}</code>",
                {"inline_keyboard": [[
                    {"text": "✅ Confirm & Pay", "callback_data": "vip:flex_confirm", "style": "success"},
                    {"text": "❌ Cancel", "callback_data": "vip:flex_cancel", "style": "danger"},
                ]]},
            )
            return
        if st == "WAIT_FLEX_VIP_CONFIRM":
            await send_message(cid, "Tap ✅ Confirm & Pay or ❌ Cancel on the confirmation message.")
            return
        if st == "WAIT_MARKET_ADD_PRODUCT":
            if not is_admin_private_chat(uid,cid,ctype):
                await report_unauthorized_admin_attempt(uid,"MARKET_ADD_PRODUCT")
                return
            parts=[x.strip() for x in text.split("|",6)]
            if len(parts)<6:
                await send_message(cid,"Format: Category | Name | KES price | USD price | AUTO or MANUAL | Description | Delivery text/link")
                return
            category,name=parts[0],parts[1]
            if category not in MARKET_CATEGORIES:
                await send_message(cid,"Invalid category. Use one of the six listed categories.")
                return
            try:
                kes=int(parts[2]); usd=float(parts[3]); mode=parts[4].upper()
                if kes<0 or usd<0 or mode not in ("AUTO","MANUAL") or (kes==0 and usd<=0): raise ValueError()
            except Exception:
                await send_message(cid,"Invalid price or delivery mode. Prices must be non-negative and one price must be greater than zero.")
                return
            desc=parts[5][:500]
            delivery=parts[6][:3500] if len(parts)>6 else ""
            if mode=="AUTO" and not delivery:
                await send_message(cid,"AUTO delivery requires delivery text or a download link in the final field.")
                return
            with connect_db() as db:
                insert_returning_id(db,"INSERT INTO marketplace_products(category,name,description,price_kes,price_usd,delivery_mode,delivery_payload,is_active,created_at) VALUES(?,?,?,?,?,?,?,1,?)",(category,name[:100],desc,kes,usd,mode,delivery,utcnow().isoformat()))
            clear_session(uid)
            await send_message(cid,"✅ Product added to the marketplace.",admin_keyboard(uid))
            return
        if st == "WAIT_MANUAL_ANALYSIS":
            clear_session(uid)
            await send_message(cid, "⚽ <b>FOOTBALL ANALYSIS</b>\n" + await ask_openai_for_bot(uid, text, "public"))
            return
        if st == "WAIT_WALLET_AMOUNT":
            if not text.isdigit() or not 200 <= int(text) <= 300000:
                await send_message(cid, "⚠️ Enter a whole-number amount from KSh 200 to KSh 300,000.")
                return
            set_session(uid, "WAIT_WALLET_PHONE", str(int(text)))
            await send_message(cid, "📱 Enter your Kenyan Safaricom number (0712345678) for the M-Pesa STK Push:")
            return
        if st == "WAIT_WALLET_PHONE":
            ph = normalize_phone(text)
            if not ph:
                await send_message(cid, "⚠️ Enter a valid Kenyan mobile number, e.g. 0712345678, or /cancel.")
                return
            try:
                amount = int(pl)
            except (TypeError, ValueError):
                clear_session(uid)
                await send_message(cid, "⚠️ Deposit session expired. Start again from Wallet.")
                return
            clear_session(uid)
            await start_wallet_deposit(uid, ph, amount)
            return
        if st == "WAIT_MPESA_PHONE":
            ph = normalize_phone(text)
            if not ph:
                await send_message(cid, "⚠️ Enter valid Safaricom number (<code>0712345678</code>) or /cancel.")
                return
            clear_session(uid)
            await start_mpesa_payment(uid, pl, ph, notify_telegram=True)
            return
        if st == "WAIT_MARKET_PROOF":
            if not pfid and not dfid:
                await send_message(cid, "Please send a payment screenshot or PDF document.")
                return
            with connect_db() as db:
                changed = db.execute("UPDATE marketplace_orders SET status='AWAITING_REVIEW', proof_file_id=?, proof_type=? WHERE order_ref=? AND user_id=? AND status='AWAITING_PAYMENT'", (pfid or dfid, "photo" if pfid else "document", pl, uid)).rowcount
            clear_session(uid)
            if changed:
                await send_message(cid, f"✅ Proof received for <code>{pl}</code>. Your order is awaiting payment verification.")
                await send_message(ADMIN_USER_ID, f"🛍️ <b>MARKETPLACE PAYMENT PROOF</b>\nRef: <code>{pl}</code>\nCustomer: <code>{uid}</code>", {"inline_keyboard":[[{"text":"👁️ View proof","callback_data":f"admin:shop_proof:{pl}"},{"text":"📦 Orders","callback_data":"admin:shop_orders"}]]})
            else:
                await send_message(cid, "Order not found or proof was already submitted.")
            return
        if st == "WAIT_MARKET_DELIVERY":
            ref = pl
            if not text and not pfid and not dfid:
                await send_message(cid, "Send delivery text, link, photo or document.")
                return
            with connect_db() as db:
                order = db.execute("SELECT * FROM marketplace_orders WHERE order_ref=? AND status='PAID'", (ref,)).fetchone()
                if order:
                    db.execute("UPDATE marketplace_orders SET status='DELIVERED', delivery_text=?, delivered_at=? WHERE order_ref=?", (text[:3500], utcnow().isoformat(), ref))
            clear_session(uid)
            if order:
                if pfid:
                    await telegram("sendPhoto", {"chat_id":int(order['user_id']),"photo":pfid,"caption":text[:900]})
                elif dfid:
                    await telegram("sendDocument", {"chat_id":int(order['user_id']),"document":dfid,"caption":text[:900]})
                else:
                    await send_message(int(order['user_id']), f"📦 <b>Your order {ref} is delivered</b>\n\n{html_escape(text)}")
                await send_message(cid, f"✅ Delivery sent for <code>{ref}</code>.", admin_keyboard(uid))
            else:
                await send_message(cid, "Paid order not found.")
            return
        if st == "WAIT_PAYMENT_PROOF":
            clear_session(uid)
            await handle_payment_proof_submission(uid, cid, pl, text, pfid, doc_fid=dfid)
            return
        if st == "WAIT_SUPPORT_MSG":
            clear_session(uid)
            ticket_message = text or ("Attachment submitted" if pfid or dfid else "No text supplied")
            with connect_db() as db:
                ticket_id = insert_returning_id(db, "INSERT INTO support_tickets(user_id,message,status,created_at,updated_at) VALUES(?,?,'OPEN',?,?)", (uid, ticket_message[:4000], utcnow().isoformat(), utcnow().isoformat()))
            kb = {"inline_keyboard": [[{"text": f"💬 Reply to Ticket #{ticket_id}", "callback_data": f"admin:support_reply:{ticket_id}", "style": "primary"}, {"text": "🎧 Support Inbox", "callback_data": "admin:support", "style": "success"}]]}
            if pfid:
                await telegram("sendPhoto", {"chat_id": ADMIN_USER_ID, "photo": pfid, "caption": f"📩 From <code>{uid}</code>\n{html_escape(text)}"[:1020], "parse_mode": "HTML", "reply_markup": kb})
            elif dfid:
                await telegram("sendDocument", {"chat_id": ADMIN_USER_ID, "document": dfid, "caption": f"📩 From <code>{uid}</code>\n{html_escape(text)}"[:1020], "parse_mode": "HTML", "reply_markup": kb})
            else:
                await send_message(ADMIN_USER_ID, f"📩 <b>SUPPORT</b> From <code>{uid}</code>\n\n{html_escape(text)}", kb)
            await send_message(cid, f"✅ Support request #{ticket_id} sent to admin ({BRAND_TAG}).", main_menu_keyboard(uid))
            return

        if st == "WAIT_SUPPORT_REPLY":
            if not is_admin_private_chat(uid, cid, ctype):
                clear_session(uid)
                await report_unauthorized_admin_attempt(uid, "SESSION:WAIT_SUPPORT_REPLY")
                return
            ticket_id = int(pl) if str(pl).isdigit() else 0
            with connect_db() as db:
                ticket = db.execute("SELECT * FROM support_tickets WHERE id=?", (ticket_id,)).fetchone()
                if ticket:
                    db.execute("UPDATE support_tickets SET status='CLOSED', admin_reply=?, updated_at=? WHERE id=?", (text[:4000], utcnow().isoformat(), ticket_id))
            clear_session(uid)
            if ticket:
                await send_message(int(ticket["user_id"]), f"💬 <b>Support reply · Ticket #{ticket_id}</b>\n\n{html_escape(text)}")
                log_audit(uid, "SUPPORT_TICKET_REPLIED", f"Ticket #{ticket_id} · user {ticket['user_id']}")
                await send_message(cid, f"✅ Reply sent and ticket #{ticket_id} closed.", {"inline_keyboard": [[{"text": "🎧 Support Inbox", "callback_data": "admin:support"}, {"text": "⚡ Dashboard", "callback_data": "admin:home"}]]})
            else:
                await send_message(cid, "Ticket not found.")
            return

        admin_states = {"WAIT_ADMIN_REPLY", "WAIT_CHANNEL_POST", "WAIT_VIP_CHANNEL_POST", "WAIT_BTN_MEDIA", "WAIT_BTN_ADD_TICKET", "WAIT_BTN_ADD_PRICE", "WAIT_BTN_ADD_URL", "WAIT_BTN_SETPRICE", "WAIT_BTN_SETINTLPRICE", "WAIT_BTN_SETDAYS", "WAIT_BTN_RENAME", "WAIT_BTN_SETDESC", "WAIT_BROADCAST", "WAIT_PLAN_PRICE", "WAIT_INTL_PLAN_PRICE", "WAIT_COUNTRY_PRICE", "WAIT_ADD_INTL_PLAN", "WAIT_INTL_NOTE", "WAIT_CRY_WALLET", "WAIT_CRY_CUSTOM_WALLET", "WAIT_ACCESS_BUTTON_TEXT", "WAIT_MANUAL_VIP_USER", "WAIT_FLEX_VIP_MINIMUM", "WAIT_FLEX_VIP_WEEKLY", "WAIT_FLEX_VIP_SEARCH", "WAIT_FLEX_VIP_GRANT"}
        if st in admin_states:
            if not is_admin_private_chat(uid, cid, ctype):
                clear_session(uid)
                await report_unauthorized_admin_attempt(uid, f"SESSION:{st}")
                return
            if st == "WAIT_FLEX_VIP_MINIMUM":
                try:
                    minimum = int(text)
                    if not text.isdigit() or not 100 <= minimum <= 9_223_372_036_854_775_807:
                        raise ValueError()
                except ValueError:
                    await send_message(cid, "⚠️ Enter a whole-number minimum from KSh 100 up to the supported payment limit.")
                    return
                set_setting("vip_flexible_min_amount", str(minimum))
                clear_session(uid)
                log_audit(uid, "FLEX_VIP_MINIMUM_CHANGED", f"KSh {minimum}")
                await show_admin_flexible_vip(cid)
            elif st == "WAIT_FLEX_VIP_WEEKLY":
                try:
                    weekly_price = int(text)
                    if not text.isdigit() or not 1 <= weekly_price <= 9_223_372_036_854_775_807:
                        raise ValueError()
                except ValueError:
                    await send_message(cid, "⚠️ Enter a positive whole-number weekly price within the supported range.")
                    return
                set_setting("vip_weekly_price_kes", str(weekly_price))
                clear_session(uid)
                log_audit(uid, "FLEX_VIP_WEEKLY_PRICE_CHANGED", f"KSh {weekly_price} for 7 days")
                await show_admin_flexible_vip(cid)
            elif st == "WAIT_FLEX_VIP_SEARCH":
                if not text.isdigit():
                    await send_message(cid, "⚠️ Enter a numeric Telegram user ID.")
                    return
                clear_session(uid)
                await show_admin_flexible_vip_list(cid, "payments", int(text))
            elif st == "WAIT_FLEX_VIP_GRANT":
                parts = [part.strip() for part in text.split("|")]
                if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
                    await send_message(cid, "Format: <code>TELEGRAM_USER_ID | DAYS</code> (example: <code>123456789 | 7</code>)")
                    return
                target_id, days = int(parts[0]), int(parts[1])
                if not 1 <= target_id <= 9_223_372_036_854_775_807 or not 1 <= days <= 36500:
                    await send_message(cid, "⚠️ Enter a valid user ID and a duration from 1 to 36,500 days.")
                    return
                clear_session(uid)
                try:
                    vip_pass = await grant_manual_flexible_vip(target_id, days)
                except Exception as exc:
                    log.exception("Manual flexible VIP grant failed for user %s", target_id)
                    await send_message(cid, f"❌ The VIP grant was recorded but pass delivery needs attention: <code>{html_escape(str(exc)[:300])}</code>")
                    return
                log_audit(uid, "FLEX_VIP_MANUAL_GRANT", f"User {target_id} · {days} days · {vip_pass['pass_id']}")
                record_unusual_membership_change_alert(uid, target_id, "FLEX_VIP_MANUAL_GRANT")
                await send_message(cid, f"✅ Granted <b>{days} days</b> to <code>{target_id}</code>. Pass <code>{html_escape(vip_pass['pass_id'])}</code>.", {"inline_keyboard": [[{"text": "👑 Flexible VIP Manager", "callback_data": "admin:flexvip"}]]})
            elif st == "WAIT_MANUAL_VIP_USER":
                if not text.isdigit() or len(text) < 5:
                    await send_message(cid, "⚠️ Send a valid numeric Telegram user ID, or /cancel.")
                    return
                target_id = int(text)
                clear_session(uid)
                kb = {"inline_keyboard": [
                    [{"text": "1 Hour", "callback_data": f"admin:vip_grant_duration:{target_id}:3600"}, {"text": "6 Hours", "callback_data": f"admin:vip_grant_duration:{target_id}:21600"}],
                    [{"text": "12 Hours", "callback_data": f"admin:vip_grant_duration:{target_id}:43200"}, {"text": "24 Hours", "callback_data": f"admin:vip_grant_duration:{target_id}:86400"}],
                    [{"text": "2 Days", "callback_data": f"admin:vip_grant_duration:{target_id}:172800"}],
                    [{"text": "1 Week", "callback_data": f"admin:vip_grant_duration:{target_id}:604800"}, {"text": "2 Weeks", "callback_data": f"admin:vip_grant_duration:{target_id}:1209600"}],
                    [{"text": "1 Month", "callback_data": f"admin:vip_grant_duration:{target_id}:2592000"}, {"text": "90 Days", "callback_data": f"admin:vip_grant_duration:{target_id}:7776000"}],
                    [{"text": "❌ Cancel", "callback_data": "admin:vip_manager"}],
                ]}
                await send_message(cid, f"Choose manual VIP duration for <code>{target_id}</code>:", kb)
            elif st == "WAIT_CRY_WALLET":
                clear_session(uid)
                save_cryptapi_wallet(pl, "" if text.lower() in ("clear", "none") else text.strip())
                await show_admin_cryptapi_panel(cid)
            elif st == "WAIT_CRY_CUSTOM_WALLET":
                parts = [p.strip() for p in text.split("|", 1)]
                if len(parts) != 2:
                    await send_message(cid, "Format: <code>ticker | address</code>")
                    return
                clear_session(uid)
                save_cryptapi_wallet(parts[0].lower(), "" if parts[1].lower() in ("clear", "none") else parts[1])
                await show_admin_cryptapi_panel(cid)
            elif st == "WAIT_ACCESS_BUTTON_TEXT":
                if not text or len(text) > 900:
                    await send_message(cid, "Enter promotional message text (1–900 characters).",); return
                set_setting("access_buttons_text", text); clear_session(uid); log_audit(uid,"ACCESS_BUTTON_TEXT_CHANGED","Updated pinned promotion text"); await show_admin_vip_settings(cid)
            elif st == "WAIT_INTL_PLAN_PRICE":
                try:
                    uv = float(text.replace("$", "").strip())
                    assert uv > 0
                except Exception:
                    await send_message(cid, "⚠️ Enter valid USD price (e.g. <code>25</code> or <code>19.99</code>).")
                    return
                clear_session(uid)
                with connect_db() as db:
                    db.execute("UPDATE intl_plans SET price_usd=? WHERE name=?", (round(uv, 2), pl))
                await show_admin_intl_packages(cid)
            elif st == "WAIT_ADD_INTL_PLAN":
                parts = [p.strip() for p in text.split("|")]
                if len(parts) < 3:
                    await send_message(cid, "Format: <code>Title | USD Price | Days | Benefits</code>")
                    return
                try:
                    uv, dv = float(parts[1].replace("$", "").strip()), int(parts[2])
                except Exception:
                    await send_message(cid, "⚠️ Invalid price or days.")
                    return
                clear_session(uid)
                slug = "intl_" + re.sub(r"[^a-z0-9]+", "_", parts[0].lower()).strip("_")[:24] + "_" + secrets.token_hex(2)
                is_lt = 1 if dv <= 0 else 0
                ed = 36500 if is_lt else dv
                ben = parts[3] if len(parts) >= 4 else f"{ed} Days Global VIP Access"
                with connect_db() as db:
                    db.execute("INSERT INTO intl_plans(name,title,price_usd,days,benefits,is_lifetime,is_active) VALUES(?,?,?,?,?,?,1)", (slug, parts[0][:64], round(uv, 2), ed, ben[:200], is_lt))
                await show_admin_intl_packages(cid)
            elif st == "WAIT_INTL_NOTE":
                clear_session(uid)
                set_setting("intl_payment_note", text[:400])
                await show_admin_intl_packages(cid)
            elif st == "WAIT_BTN_SETINTLPRICE":
                try:
                    uv = float(text.replace("$", "").strip())
                    assert uv >= 0
                except Exception:
                    await send_message(cid, "⚠️ Enter valid USD price (e.g. <code>15</code> or <code>0</code>).")
                    return
                bid = int(pl)
                clear_session(uid)
                with connect_db() as db:
                    db.execute("UPDATE custom_buttons SET intl_price_usd=? WHERE id=?", (round(uv, 2), bid))
                await show_admin_button_detail(cid, bid)
            elif st == "WAIT_ADMIN_REPLY":
                clear_session(uid)
                await send_message(int(pl), f"💬 <b>ADMIN ({BRAND_TAG})</b>\n\n{html_escape(text)}")
                await send_message(cid, "✅ Sent.", admin_keyboard(uid))
            elif st in ("WAIT_CHANNEL_POST", "WAIT_VIP_CHANNEL_POST"):
                try:
                    payload = json.loads(pl or "{}")
                except Exception:
                    payload = {}
                payload.setdefault("media", [])
                payload.setdefault("text", "")
                media_type, media_fid = None, None
                if pfid:
                    media_type, media_fid = "photo", pfid
                elif video_fid:
                    media_type, media_fid = "video", video_fid
                elif animation_fid:
                    media_type, media_fid = "animation", animation_fid
                elif sticker_fid:
                    media_type, media_fid = "sticker", sticker_fid
                elif dfid:
                    doc = message.get("document") or {}
                    mime = str(doc.get("mime_type") or "").lower()
                    fname = str(doc.get("file_name", "")).lower()
                    if mime == "image/gif" or fname.endswith(".gif"):
                        media_type = "animation"
                    elif mime.startswith("video/") or fname.endswith((".mp4", ".mov", ".m4v", ".webm")):
                        # Preserve Telegram's original document upload mode; the main-channel
                        # publisher attaches reactions to this standalone document message.
                        media_type = "document"
                    else:
                        media_type = "document"
                    media_fid = dfid
                if media_fid:
                    payload["media"].append({"type": media_type, "file_id": media_fid})
                if text and not text.startswith("/"):
                    payload["text"] = (payload.get("text", "") + "\n\n" + text).strip()[:3500]
                set_session(uid, st, json.dumps(payload))
                await send_message(cid, f"✅ Added to post draft. Media items: <b>{len(payload['media'])}</b>. Send more, or /done to publish.")
            elif st == "WAIT_BTN_MEDIA":
                bid = int(pl)
                fid, mt = (pfid, "photo") if pfid else ((dfid, "document") if dfid else (None, None))
                if not fid:
                    await send_message(cid, "⚠️ Send a photo/file or /done.")
                    return
                okey = "btn:" + str(bid)
                with connect_db() as db:
                    db.execute("INSERT INTO ticket_media(offer_key,file_id,media_type,caption,created_at) VALUES(?,?,?,?,?)", (okey, fid, mt, text[:400], utcnow().isoformat()))
                img_n = count_offer_media(okey)
                await send_message(cid, f"✅ Saved image #{img_n}!", {"inline_keyboard": [[{"text": "✅ Done Uploading", "callback_data": f"admin:btn_media:{bid}", "style": "success"}]]})
            elif st == "WAIT_BTN_ADD_TICKET":
                parts = [p.strip() for p in text.split("|")]
                if len(parts) >= 2 and parts[1].isdigit():
                    pr = int(parts[1])
                    try:
                        ipr = float(parts[2].replace("$", "").strip()) if len(parts) >= 3 else 0.0
                    except ValueError:
                        ipr = 0.0
                    dy = int(parts[3]) if (len(parts) >= 4 and parts[3].isdigit()) else 1
                    clear_session(uid)
                    with connect_db() as db:
                        nid = insert_returning_id(db, "INSERT INTO custom_buttons(label,url,button_type,price,intl_price_usd,days,description,style,is_active) VALUES(?,?,?,?,?,?,?,?,1)", (parts[0][:64], "", "TICKET", pr, ipr, dy, "", "primary"))
                    await show_admin_button_detail(cid, nid)
                elif text:
                    set_session(uid, "WAIT_BTN_ADD_PRICE", text[:64])
                    await send_message(cid, f"💰 Enter <b>Local KES price</b> for <b>{html_escape(text[:64])}</b>:")
            elif st == "WAIT_BTN_ADD_PRICE" and text.isdigit():
                clear_session(uid)
                with connect_db() as db:
                    nid = insert_returning_id(db, "INSERT INTO custom_buttons(label,url,button_type,price,intl_price_usd,days,description,style,is_active) VALUES(?,?,?,?,?,?,?,?,1)", (pl[:64], "", "TICKET", int(text), 0.0, 1, "", "primary"))
                await show_admin_button_detail(cid, nid)
            elif st == "WAIT_BTN_ADD_URL":
                parts = [p.strip() for p in text.split("|", 1)]
                if len(parts) != 2 or not parts[1].startswith(("http://", "https://")):
                    await send_message(cid, "Format: <code>Label | https://...</code>")
                    return
                clear_session(uid)
                with connect_db() as db:
                    nid = insert_returning_id(db, "INSERT INTO custom_buttons(label,url,button_type,price,intl_price_usd,days,description,style,is_active) VALUES(?,?,?,?,?,?,?,?,1)", (parts[0][:64], parts[1][:300], "URL", 0, 0.0, 0, "", "primary"))
                await show_admin_button_detail(cid, nid)
            elif st == "WAIT_BTN_SETPRICE" and text.isdigit():
                bid = int(pl)
                clear_session(uid)
                with connect_db() as db:
                    db.execute("UPDATE custom_buttons SET price=? WHERE id=?", (int(text), bid))
                await show_admin_button_detail(cid, bid)
            elif st == "WAIT_BTN_SETDAYS" and text.isdigit():
                bid = int(pl)
                clear_session(uid)
                with connect_db() as db:
                    db.execute("UPDATE custom_buttons SET days=? WHERE id=?", (int(text), bid))
                await show_admin_button_detail(cid, bid)
            elif st == "WAIT_BTN_RENAME" and text:
                bid = int(pl)
                clear_session(uid)
                with connect_db() as db:
                    db.execute("UPDATE custom_buttons SET label=? WHERE id=?", (text[:64], bid))
                await show_admin_button_detail(cid, bid)
            elif st == "WAIT_BTN_SETDESC":
                bid = int(pl)
                clear_session(uid)
                with connect_db() as db:
                    db.execute("UPDATE custom_buttons SET description=? WHERE id=?", (text[:300], bid))
                await show_admin_button_detail(cid, bid)
            elif st == "WAIT_BROADCAST":
                clear_session(uid)
                with connect_db() as db:
                    targets = db.execute("SELECT user_id FROM users WHERE is_blocked=0 AND notify_news=1").fetchall()
                sent = 0
                for t in targets:
                    try:
                        if pfid:
                            await telegram("sendPhoto", {"chat_id": int(t["user_id"]), "photo": pfid, "caption": f"📣 <b>{PROJECT_NAME}</b>\n\n{html_escape(text)}"[:1020], "parse_mode": "HTML"})
                        else:
                            await send_message(int(t["user_id"]), f"📣 <b>{PROJECT_NAME}</b>\n\n{html_escape(text)}")
                        sent += 1
                    except Exception:
                        pass
                await send_message(cid, f"✅ Sent to {sent} users.", admin_keyboard(uid))
            elif st == "WAIT_COUNTRY_PRICE":
                try:
                    amount = float(text.replace(",", "").strip())
                    if amount < 0:
                        raise ValueError()
                    cfg = json.loads(pl or "{}")
                    code, typ, key = cfg["country"], cfg["type"], str(cfg["key"])
                    if code not in COUNTRIES or typ not in ("plan", "intl_plan", "ticket"):
                        raise ValueError()
                except Exception:
                    await send_message(cid, "⚠️ Enter a valid non-negative price, e.g. 1200 or 19.99.")
                    return
                currency = COUNTRIES[code]["currency"]
                with connect_db() as db:
                    if amount == 0:
                        db.execute("DELETE FROM country_prices WHERE country_code=? AND offer_type=? AND offer_key=?", (code, typ, key))
                        saved = db.execute("SELECT amount,currency FROM country_prices WHERE country_code=? AND offer_type=? AND offer_key=?", (code, typ, key)).fetchone()
                        if saved:
                            raise RuntimeError("Country price override was not removed")
                    else:
                        db.execute("INSERT INTO country_prices(country_code,offer_type,offer_key,amount,currency,updated_at) VALUES(?,?,?,?,?,?) ON CONFLICT(country_code,offer_type,offer_key) DO UPDATE SET amount=excluded.amount,currency=excluded.currency,updated_at=excluded.updated_at", (code, typ, key, amount, currency, utcnow().isoformat()))
                        saved = db.execute("SELECT amount,currency FROM country_prices WHERE country_code=? AND offer_type=? AND offer_key=?", (code, typ, key)).fetchone()
                        if not saved or abs(float(saved["amount"]) - amount) > 0.000001 or saved["currency"] != currency:
                            raise RuntimeError("Country price was not saved correctly")
                clear_session(uid)
                if amount == 0:
                    await send_message(cid, f"✅ Price override removed for {html_escape(COUNTRIES[code]['name'])}. The default price will be used.")
                else:
                    await send_message(cid, f"✅ Saved successfully: <b>{country_price_display(amount, currency)}</b> for {html_escape(COUNTRIES[code]['name'])}.")
                await show_country_price_offer_list(cid, code, "ticket" if typ == "ticket" else "vip")
            elif st == "WAIT_PLAN_PRICE" and text.isdigit():
                clear_session(uid)
                with connect_db() as db:
                    db.execute("UPDATE plans SET price=? WHERE name=?", (int(text), pl))
                await show_admin_packages(cid)
            return
    await show_main_menu(cid, uid)


async def handle_callback(query):
    q_id, user = query["id"], query["from"]
    if not user or user.get("is_bot"):
        asyncio.create_task(answer_callback(q_id))
        return
    uid = user["id"]
    data = query.get("data", "")
    mo = query.get("message") or {}
    co = mo.get("chat") or {}
    cid, ctype, mid = co.get("id") or uid, co.get("type", "private"), mo.get("message_id")

    if data.startswith("react:"):
        parts = data.split(":")
        idx = int(parts[1])
        target_mid = int(parts[2]) if len(parts) > 2 else int(mid or 0)
        if 0 <= idx < len(REACTION_EMOJIS) and mid and target_mid:
            em = REACTION_EMOJIS[idx]
            with connect_db() as db:
                excluded = db.execute(
                    "SELECT 1 FROM reaction_exclusions WHERE channel_msg_id=?", (target_mid,)
                ).fetchone()
                if excluded:
                    fb = "Reactions are disabled for this sticker message"
                elif db.execute("SELECT 1 FROM post_reactions WHERE channel_msg_id=? AND user_id=? AND emoji=?", (target_mid, uid, em)).fetchone():
                    db.execute("DELETE FROM post_reactions WHERE channel_msg_id=? AND user_id=? AND emoji=?", (target_mid, uid, em))
                    fb = f"Removed {em}"
                else:
                    db.execute("INSERT INTO post_reactions(channel_msg_id,user_id,emoji) VALUES(?,?,?)", (target_mid, uid, em))
                    fb = f"Reacted {em}"
                panel = db.execute(
                    "SELECT panel_message_id FROM reaction_panel_messages WHERE channel_msg_id=?",
                    (target_mid,),
                ).fetchone()
            asyncio.create_task(answer_callback(q_id, fb))
            if not excluded:
                try:
                    await ensure_bot_username()
                    refresh_mid = int(panel["panel_message_id"]) if panel else int(mid)
                    await telegram("editMessageReplyMarkup", {
                        "chat_id": mo["chat"]["id"], "message_id": refresh_mid,
                        "reply_markup": channel_post_keyboard(
                            channel_msg_id=target_mid,
                            reaction_target_id=target_mid if panel else None,
                        ),
                    })
                except Exception:
                    pass
        else:
            asyncio.create_task(answer_callback(q_id))
        return

    asyncio.create_task(answer_callback(q_id))
    register_user(user)
    du = get_user(uid)
    if du and du["is_blocked"] and not is_admin(uid):
        return

    elif data == "vip:flex_start":
        config = flexible_vip_config()
        if not config["enabled"]:
            await send_message(cid, "⚠️ Flexible VIP payments are temporarily unavailable.")
        else:
            set_session(uid, "WAIT_FLEX_VIP_AMOUNT")
            await send_message(
                cid,
                f"💳 <b>FLEXIBLE VIP PAYMENT</b>\nEnter any whole-number amount in KSh. "
                f"Minimum payment: <b>KSh {config['minimum']:,}</b>.\n"
                f"Pricing basis: KSh {config['weekly_price']:,} = 7 days of VIP access.",
            )
    elif data == "vip:flex_cancel":
        session = get_session(uid)
        if session and session["state"] == "WAIT_FLEX_VIP_CONFIRM":
            clear_session(uid)
            await send_message(cid, "🛑 VIP payment cancelled. No STK request was made.")
    elif data == "vip:flex_confirm":
        session = get_session(uid)
        if not session or session["state"] != "WAIT_FLEX_VIP_CONFIRM":
            await send_message(cid, "⚠️ That payment confirmation has expired. Start again from JOIN VIP.")
        else:
            try:
                details = json.loads(session["payload"] or "{}")
                amount = validate_flexible_vip_amount(
                    details.get("amount"), flexible_vip_config()["minimum"]
                )
                phone = normalize_phone(str(details.get("phone") or ""))
                if not phone:
                    raise ValueError("The saved phone number is invalid.")
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                clear_session(uid)
                await send_message(cid, f"⚠️ {html_escape(str(exc))} Start again from JOIN VIP.")
            else:
                clear_session(uid)
                await start_flexible_vip_payment(uid, amount, phone)
    elif data.startswith("vipflex:check:"):
        external_ref = data.split(":", 2)[2]
        with connect_db() as db:
            payment = db.execute(
                "SELECT * FROM vip_flexible_payments WHERE external_ref=? AND user_id=?",
                (external_ref, int(uid)),
            ).fetchone()
        if not payment:
            await send_message(cid, "⚠️ Payment not found.")
        elif payment["status"] == "PAID":
            await send_message(cid, "✅ Your payment is confirmed. Your VIP pass has been sent privately.")
        elif payment["status"] != "PENDING":
            await send_message(cid, f"❌ Payment status: {html_escape(payment['status'])}. Start a new payment from JOIN VIP.")
        elif not payment["payhero_reference"]:
            await send_message(cid, "⏳ PayHero is still preparing your payment request. Please check again shortly.")
        else:
            await process_flexible_vip_payhero_callback({"external_reference": external_ref})
            with connect_db() as db:
                refreshed = db.execute(
                    "SELECT status FROM vip_flexible_payments WHERE external_ref=?",
                    (external_ref,),
                ).fetchone()
            status = refreshed["status"] if refreshed else "PENDING"
            if status == "PENDING":
                await send_message(cid, "⏳ Payment is still pending. No VIP access has been granted.")
    elif data == "vip:plans":
        await show_vip_screen(cid, uid)
    elif data.startswith("vip:buy:"):
        plan_key=data.split(":",2)[2]
        if plan_key not in ("daily","weekly","monthly","premium"):
            await send_message(cid,"⚠️ That VIP plan is unavailable.")
        else:
            set_session(uid,"WAIT_MPESA_PHONE",plan_key)
            with connect_db() as db: pp=db.execute("SELECT title,price,is_active FROM plans WHERE name=?",(plan_key,)).fetchone()
            if pp and int(pp["is_active"]): await send_message(cid,f"📲 Enter your Safaricom number to pay KSh {int(pp['price']):,} for {html_escape(pp['title'])}:")
            else: clear_session(uid); await send_message(cid,"⚠️ That VIP plan is currently unavailable.")
    elif data == "admin:vip_settings" and is_admin_private_chat(uid,cid,ctype):
        await show_admin_vip_settings(cid,mid)
    elif data == "admin:flexvip" and is_admin_private_chat(uid,cid,ctype):
        await show_admin_flexible_vip(cid, mid)
    elif data.startswith("admin:flexvip:") and is_admin_private_chat(uid,cid,ctype):
        parts = data.split(":")
        action = parts[2] if len(parts) > 2 else ""
        if action in ("payments", "active", "expired", "unused", "invalid"):
            await show_admin_flexible_vip_list(cid, action, message_id=mid)
        elif action == "toggle":
            enabled = flexible_vip_config()["enabled"]
            set_setting("vip_flexible_enabled", "0" if enabled else "1")
            log_audit(uid, "FLEX_VIP_TOGGLED", "disabled" if enabled else "enabled")
            await show_admin_flexible_vip(cid, mid)
        elif action == "minimum":
            set_session(uid, "WAIT_FLEX_VIP_MINIMUM")
            await send_message(cid, "Enter the minimum flexible VIP amount in whole KSh (minimum allowed: 100):")
        elif action == "weekly":
            set_session(uid, "WAIT_FLEX_VIP_WEEKLY")
            await send_message(cid, "Enter the KSh price that represents 7 days of VIP access:")
        elif action == "search":
            set_session(uid, "WAIT_FLEX_VIP_SEARCH")
            await send_message(cid, "Send the Telegram user ID to search:")
        elif action == "grant":
            set_session(uid, "WAIT_FLEX_VIP_GRANT")
            await send_message(cid, "Send <code>TELEGRAM_USER_ID | DAYS</code> to grant or extend access:")
        elif action == "revoke" and len(parts) == 4 and parts[3].isdigit():
            target_id = int(parts[3])
            vip_chat = get_setting("vip_channel_id", VIP_CHANNEL_ID)
            with connect_db() as db:
                invite_rows = db.execute(
                    "SELECT invitation_link FROM vip_passes WHERE user_id=? "
                    "AND status IN ('UNUSED','USED') AND invitation_link IS NOT NULL",
                    (target_id,),
                ).fetchall()
            invite_revoke_failed = False
            for invite_row in invite_rows:
                try:
                    await telegram("revokeChatInviteLink", {
                        "chat_id": vip_chat,
                        "invite_link": invite_row["invitation_link"],
                    })
                except Exception:
                    invite_revoke_failed = True
                    log.exception("Could not revoke VIP invite link for user %s", target_id)
            try:
                await telegram("banChatMember", {"chat_id": vip_chat, "user_id": target_id})
                if not invite_revoke_failed:
                    await telegram("unbanChatMember", {
                        "chat_id": vip_chat, "user_id": target_id, "only_if_banned": True,
                    })
            except Exception:
                log.exception("Could not remove revoked VIP user %s from channel", target_id)
            with connect_db() as db:
                db.execute(
                    "UPDATE vip_passes SET status='REVOKED' WHERE user_id=? "
                    "AND status IN ('UNUSED','USED')",
                    (target_id,),
                )
                db.execute(
                    "UPDATE subscriptions SET status='REVOKED',expires_at=?,reminded=1 "
                    "WHERE user_id=?",
                    (utcnow().isoformat(), target_id),
                )
                linked = db.execute(
                    "SELECT id FROM web_users WHERE telegram_user_id=?", (target_id,)
                ).fetchone()
                if linked:
                    db.execute(
                        "UPDATE web_entitlements SET expires_at=?,is_lifetime=0,updated_at=? "
                        "WHERE web_user_id=?",
                        (utcnow().isoformat(), utcnow().isoformat(), linked["id"]),
                    )
            log_audit(uid, "FLEX_VIP_REVOKED", f"User {target_id}")
            record_unusual_membership_change_alert(uid, target_id, "FLEX_VIP_REVOKED")
            if invite_revoke_failed:
                await send_message(
                    cid,
                    f"🚫 VIP access was revoked for <code>{target_id}</code>, but a previously issued "
                    "invite link could not be invalidated. The account remains blocked in the VIP channel; "
                    "please review the bot's channel permissions.",
                )
            else:
                await send_message(cid, f"🚫 Flexible VIP access revoked for <code>{target_id}</code>.")
            await show_admin_flexible_vip_list(cid, "active", message_id=mid)
    elif data == "admin:pin_access" and is_admin_private_chat(uid,cid,ctype):
        try:
            mid_new=await publish_access_buttons()
            await send_message(cid,f"✅ The JOIN VIP button was published and pinned in the main channel. Message ID: <code>{mid_new}</code>",admin_keyboard(uid))
        except Exception as e:
            await send_message(cid,f"❌ Could not publish/pin: <code>{html_escape(str(e)[:500])}</code>",admin_keyboard(uid))
    elif data == "admin:access_text" and is_admin_private_chat(uid,cid,ctype):
        set_session(uid,"WAIT_ACCESS_BUTTON_TEXT"); await send_message(cid,"Send the pinned message text (up to 900 characters):")
    elif data.startswith("admin:vip_toggle:") and is_admin_private_chat(uid,cid,ctype):
        plan_key=data.split(":",2)[2]
        if plan_key in ("daily","weekly","monthly","premium"):
            with connect_db() as db: db.execute("UPDATE plans SET is_active=CASE WHEN is_active=1 THEN 0 ELSE 1 END WHERE name=?",(plan_key,))
            log_audit(uid,"VIP_PLAN_TOGGLED",plan_key)
            await show_admin_vip_settings(cid,mid)
    elif data.startswith("admin:vip_price:") and is_admin_private_chat(uid,cid,ctype):
        plan_key=data.split(":",2)[2]
        if plan_key in ("daily","weekly","monthly","premium"):
            set_session(uid,"WAIT_PLAN_PRICE",plan_key); await send_message(cid,f"Enter the new KSh price for {plan_key} VIP:")
    elif data == "shop:home":
        await send_message(cid, "🛍️ <b>PRIME TIPS MARKETPLACE</b>\nChoose a category:", marketplace_categories_keyboard())
    elif data.startswith("shop:cat:"):
        await show_market_category(cid, data.split(":",2)[2])
    elif data.startswith("shop:item:") and data.split(":")[-1].isdigit():
        await show_market_product(cid, uid, int(data.split(":")[-1]))
    elif data.startswith("shop:buy:") and data.split(":")[-1].isdigit():
        await create_market_order(cid, uid, int(data.split(":")[-1]))
    elif data.startswith("shop:proof:"):
        ref = data.split(":",2)[2]
        set_session(uid, "WAIT_MARKET_PROOF", ref)
        await send_message(cid, f"📸 Send payment screenshot/PDF for order <code>{html_escape(ref)}</code>.")
    elif data == "shop:orders":
        await show_market_orders(cid, uid)
    elif data == "admin:shop_products" and is_admin_private_chat(uid,cid,ctype):
        await show_admin_market_products(cid,mid)
    elif data == "admin:shop_orders" and is_admin_private_chat(uid,cid,ctype):
        await show_admin_market_orders(cid,mid)
    elif data == "admin:shop_add_product" and is_admin_private_chat(uid,cid,ctype):
        set_session(uid,"WAIT_MARKET_ADD_PRODUCT")
        await send_message(cid,"Send product details in this format:\n<code>Category | Name | KES price | USD price | AUTO or MANUAL | Description | Delivery text/link</code>\n\nUse 0 for the currency price not used. Categories: Data & Airtime, VIP Predictions, Digital Designs, Website Services, E-books & Guides, Gift Cards.")
    elif data.startswith("admin:shop_product:") and is_admin_private_chat(uid,cid,ctype):
        pid=data.split(":")[-1]
        with connect_db() as db:
            pr=db.execute("SELECT * FROM marketplace_products WHERE id=?",(int(pid),)).fetchone()
        if pr:
            await send_message(cid,f"🛍️ <b>{html_escape(pr['name'])}</b>\nCategory: {html_escape(pr['category'])}\nKES: {pr['price_kes']} | USD: {pr['price_usd']}\nDelivery: {pr['delivery_mode']}\nActive: {pr['is_active']}",{"inline_keyboard":[[{"text":"🔄 Toggle Active","callback_data":f"admin:shop_toggle:{pid}"},{"text":"🗑 Delete","callback_data":f"admin:shop_delete:{pid}"}],[{"text":"⬅️ Products","callback_data":"admin:shop_products"}]]})
    elif data.startswith("admin:shop_toggle:") and is_admin_private_chat(uid,cid,ctype):
        pid=int(data.split(":")[-1])
        with connect_db() as db: db.execute("UPDATE marketplace_products SET is_active=CASE WHEN is_active=1 THEN 0 ELSE 1 END WHERE id=?",(pid,))
        await show_admin_market_products(cid,mid)
    elif data.startswith("admin:shop_delete:") and is_admin_private_chat(uid,cid,ctype):
        pid=int(data.split(":")[-1])
        with connect_db() as db: db.execute("UPDATE marketplace_products SET is_active=0 WHERE id=?",(pid,))
        await show_admin_market_products(cid,mid)
    elif data.startswith("admin:shop_proof:") and is_admin_private_chat(uid,cid,ctype):
        ref=data.split(":",2)[2]
        with connect_db() as db: o=db.execute("SELECT * FROM marketplace_orders WHERE order_ref=?",(ref,)).fetchone()
        if o and o['proof_file_id']:
            media="sendPhoto" if o['proof_type']=="photo" else "sendDocument"
            field="photo" if o['proof_type']=="photo" else "document"
            await telegram(media,{"chat_id":cid,field:o['proof_file_id'],"caption":f"Payment proof {ref}","reply_markup":{"inline_keyboard":[[{"text":"✅ Verify payment","callback_data":f"admin:shop_approve:{ref}"},{"text":"❌ Reject","callback_data":f"admin:shop_reject:{ref}"}]]}})
    elif data.startswith("admin:shop_approve:") and is_admin_private_chat(uid,cid,ctype):
        ref=data.split(":",2)[2]
        with connect_db() as db:
            o=db.execute("SELECT * FROM marketplace_orders WHERE order_ref=?",(ref,)).fetchone()
            if o and o['status'] == 'AWAITING_REVIEW':
                db.execute("UPDATE marketplace_orders SET status='PAID',paid_at=? WHERE order_ref=?",(utcnow().isoformat(),ref))
        if o and o['status'] == 'AWAITING_REVIEW':
            if o['delivery_mode']=='AUTO' and o['delivery_text']:
                await send_message(int(o['user_id']),f"✅ <b>Payment verified — order {ref}</b>\n\n{html_escape(o['delivery_text'])}")
                with connect_db() as db: db.execute("UPDATE marketplace_orders SET status='DELIVERED',delivered_at=? WHERE order_ref=?",(utcnow().isoformat(),ref))
                await send_message(cid,f"✅ Verified and automatically delivered <code>{ref}</code>.")
            else:
                set_session(uid,"WAIT_MARKET_DELIVERY",ref)
                await send_message(cid,f"✅ Payment verified for <code>{ref}</code>. Now send the product, download link or delivery instructions. It will be sent to the customer.")
        else:
            await send_message(cid,"Order already processed or not found.")
    elif data.startswith("admin:shop_reject:") and is_admin_private_chat(uid,cid,ctype):
        ref=data.split(":",2)[2]
        with connect_db() as db:
            o=db.execute("SELECT * FROM marketplace_orders WHERE order_ref=?",(ref,)).fetchone()
            if o: db.execute("UPDATE marketplace_orders SET status='REJECTED' WHERE order_ref=?",(ref,))
        if o: await send_message(int(o['user_id']),f"❌ Payment proof for <code>{ref}</code> was not accepted. Please contact support.")
        await send_message(cid,f"Rejected <code>{ref}</code>.")
    if data == "wallet:home":
        await show_wallet(cid, uid)
    elif data == "wallet:deposit":
        set_session(uid, "WAIT_WALLET_AMOUNT")
        await send_message(cid, "💰 Enter deposit amount in KSh (minimum 200, maximum 300000). Send /cancel to stop:")
    elif data == "wallet:history":
        rows = wallet_history(uid, 10)
        if not rows:
            body = "No wallet transactions yet."
        else:
            body = "\n".join(f"{html_escape(r['created_at'][:16])} · {html_escape(r['tx_type'])} · KSh {int(r['amount_kes']):,} · {html_escape(r['status'])}" for r in rows)
        await send_message(cid, f"📜 <b>WALLET TRANSACTION HISTORY</b>\n\n{body}", {"inline_keyboard": [[{"text": "⬅️ Wallet", "callback_data": "wallet:home"}]]})
    elif data == "wallet:vip":
        with connect_db() as db:
            plans = db.execute("SELECT name,title,price,days FROM plans ORDER BY price ASC").fetchall()
        rows = [[{"text": f"{r['title']} · KSh {int(r['price']):,}", "callback_data": f"wallet:buy:{r['name']}", "style": "primary"}] for r in plans]
        rows.append([{"text": "⬅️ Wallet", "callback_data": "wallet:home"}])
        await send_message(cid, f"👑 <b>BUY VIP WITH WALLET</b>\nBalance: KSh {wallet_balance(uid):,}\nChoose a package:", {"inline_keyboard": rows})
    elif data.startswith("wallet:buy:"):
        plan_key = data.split(":", 2)[2]
        with connect_db() as db:
            plan = db.execute("SELECT * FROM plans WHERE name=?", (plan_key,)).fetchone()
            if plan:
                db.execute("INSERT INTO customer_wallets(user_id,balance_kes,updated_at) VALUES(?,?,?) ON CONFLICT(user_id) DO NOTHING", (uid, 0, utcnow().isoformat()))
                wallet = db.execute("SELECT balance_kes FROM customer_wallets WHERE user_id=?", (uid,)).fetchone()
                price = int(plan["price"])
                if int(wallet["balance_kes"]) >= price:
                    debited = db.execute("UPDATE customer_wallets SET balance_kes=balance_kes-?,updated_at=? WHERE user_id=? AND balance_kes>=?", (price, utcnow().isoformat(), uid, price)).rowcount
                    if debited:
                        bal = int(wallet["balance_kes"]) - price
                        txref = "PTEVB" + secrets.token_hex(6).upper()
                        db.execute("INSERT INTO wallet_transactions(user_id,tx_ref,tx_type,amount_kes,balance_after,status,description,created_at) VALUES(?,?,?,?,?,?,?,?)", (uid, txref, "VIP_PURCHASE", -price, bal, "COMPLETED", f"Wallet purchase: {plan['title']}", utcnow().isoformat()))
                        purchase = True
                    else:
                        purchase = False
                else:
                    purchase = False
                    bal = int(wallet["balance_kes"])
            else:
                purchase = False
                bal = wallet_balance(uid)
        if purchase:
            await give_vip_access(uid, plan_key, days_override=int(plan["days"]), title_override=plan["title"])
            await send_message(cid, f"✅ Paid KSh {price:,} from your wallet. Remaining balance: KSh {bal:,}.", {"inline_keyboard": [[{"text": "💳 Wallet", "callback_data": "wallet:home"}]]})
        else:
            await send_message(cid, f"❌ Not enough wallet balance or package unavailable. Current balance: KSh {bal:,}.", {"inline_keyboard": [[{"text": "➕ Deposit", "callback_data": "wallet:deposit"}], [{"text": "⬅️ Wallet", "callback_data": "wallet:home"}]]})
    elif data == "menu:home":
        clear_session(uid)
        await show_main_menu(cid, uid)
    elif data == "menu:today":
        with connect_db() as db:
            rows = db.execute("SELECT * FROM matches WHERE tier='FREE' AND publish_status='PUBLISHED' ORDER BY id DESC LIMIT 10").fetchall()
        txt = "\n".join(format_match_block(m, i + 1) for i, m in enumerate(rows)) if rows else "<i>No free predictions yet.</i>"
        await send_message(cid, f"⚽ <b>TODAY'S PREDICTIONS</b>\n━━━━━━━━━━━━━━━━━━━━\n\n{txt}", {"inline_keyboard": [[{"text": "🏠 Main Menu", "callback_data": "menu:home", "style": "primary"}]]})
    elif data == "menu:ai_analysis":
        set_session(uid, "WAIT_MANUAL_ANALYSIS")
        await send_message(cid, "🤖 Send a fixture name (e.g. <code>Arsenal vs Chelsea</code>) or /cancel:")
    elif data == "menu:accum":
        await show_accumulator_builder(cid, uid)
    elif data.startswith("accum:"):
        parts = data.split(":", 2)
        sub = parts[1]
        sess = get_session(uid)
        draft = json.loads(sess["payload"]) if (sess and sess["state"] == "ACCUM_BUILD") else {"category": "3-5 Odds", "match_ids": []}
        if sub == "cat" and len(parts) == 3:
            draft["category"] = parts[2]
            set_session(uid, "ACCUM_BUILD", json.dumps(draft))
            await show_accumulator_builder(cid, uid)
        elif sub == "toggle" and len(parts) == 3:
            m_id = int(parts[2])
            if m_id in draft["match_ids"]:
                draft["match_ids"].remove(m_id)
            else:
                draft["match_ids"].append(m_id)
            set_session(uid, "ACCUM_BUILD", json.dumps(draft))
            await show_accumulator_builder(cid, uid)
        elif sub == "clear":
            draft["match_ids"] = []
            set_session(uid, "ACCUM_BUILD", json.dumps(draft))
            await show_accumulator_builder(cid, uid)
        elif sub == "save" and draft["match_ids"]:
            with connect_db() as db:
                ph = ",".join(["?"] * len(draft["match_ids"]))
                rows = db.execute(f"SELECT * FROM matches WHERE id IN ({ph})", tuple(draft["match_ids"])).fetchall()
                to, sels = 1.0, []
                for r in rows:
                    sels.append({"id": r["id"], "match": r["match_name"], "tip": r["tip"], "odds": r["odds"]})
                    try:
                        to *= float(r["odds"])
                    except ValueError:
                        pass
                db.execute("INSERT INTO accumulators(category,selections_json,total_odds,risk_note,status,created_by,created_at) VALUES(?,?,?,?,?,?,?)", (draft["category"], json.dumps(sels), f"{to:.2f}", "Accumulators are not guaranteed.", "PENDING_ADMIN", uid, utcnow().isoformat()))
            clear_session(uid)
            await send_message(cid, f"🎟️ <b>Accumulator Submitted!</b> ({to:.2f}x)", main_menu_keyboard(uid))
    elif data == "menu:stats":
        await show_stats_and_results(cid, uid, only_settled=False)
    elif data == "menu:results":
        await show_stats_and_results(cid, uid, only_settled=True)
    elif data == "menu:vip":
        await request_country_confirmation(cid, uid, "vip:AUTO")
    elif data == "menu:vip_intl":
        await request_country_confirmation(cid, uid, "vip:INTL")
    elif data == "menu:vip_local":
        await request_country_confirmation(cid, uid, "vip:LOCAL")
    elif data == "vipreminder:toggle":
        with connect_db() as db:
            preference = db.execute(
                "SELECT notify_kickoff FROM users WHERE user_id=?", (uid,)
            ).fetchone()
            if preference:
                enabled = not bool(preference["notify_kickoff"])
                db.execute(
                    "UPDATE users SET notify_kickoff=? WHERE user_id=?",
                    (1 if enabled else 0, uid),
                )
        if not preference:
            await send_message(cid, "⚠️ Start the bot again before changing reminder settings.")
        else:
            await show_subscription_menu(cid, uid, mid)
    elif data == "menu:subscription":
        await show_subscription_menu(cid, uid)
    elif data == "menu:country":
        await show_country_welcome(cid)
    elif data == "country:detect_ask":
        set_session(uid, "WAIT_LOCATION_PERM")
        await send_message(cid, "📍 Share approximate location:", {"keyboard": [[{"text": "📍 Share My Location", "request_location": True}], [{"text": "/cancel"}]], "resize_keyboard": True, "one_time_keyboard": True})
    elif data == "country:manual":
        await send_message(cid, "🗺️ <b>Select country:</b>", country_manual_keyboard())
    elif data.startswith("country:pick:"):
        code = data.split(":")[2]
        c = COUNTRIES.get(code)
        if c:
            await send_message(cid, f"📍 {c['flag']} <b>{c['name']}</b> ({c['currency']})\nConfirm?", {"inline_keyboard": [[{"text": "✅ Confirm", "callback_data": f"country:confirm:{code}", "style": "success"}], [{"text": "🔄 Change", "callback_data": "country:manual"}]]})
    elif data.startswith("country:confirm:"):
        code = data.split(":")[2]
        c = COUNTRIES.get(code)
        if c:
            with connect_db() as db:
                db.execute("UPDATE users SET country=?, country_confirmed=1, currency=?, timezone_name=? WHERE user_id=?", (code, c["currency"], c["tz"], uid))
            pending = get_session(uid)
            action = ""
            if pending and pending["state"] == "WAIT_COUNTRY_CONFIRM_ACTION":
                try:
                    action = (json.loads(pending["payload"] or "{}") or {}).get("action", "")
                except Exception:
                    action = ""
                clear_session(uid)
            if action.startswith("vip:"):
                scope = action.split(":", 1)[1]
                await show_vip_screen(cid, uid, force_scope=None if scope == "AUTO" else scope)
            elif action.startswith("ticket_local:"):
                bid = action.split(":", 1)[1]
                if bid.isdigit():
                    await show_ticket_button_checkout(cid, uid, int(bid), force_scope="LOCAL")
                else:
                    await show_main_menu(cid, uid)
            elif action.startswith("ticket_intl:"):
                bid = action.split(":", 1)[1]
                if bid.isdigit():
                    await show_ticket_button_checkout(cid, uid, int(bid), force_scope="INTL")
                else:
                    await show_main_menu(cid, uid)
            else:
                await show_main_menu(cid, uid)
    elif data == "currency:menu":
        await send_message(cid, "💱 <b>Choose display currency:</b>", currency_manual_keyboard())
    elif data.startswith("currency:set:"):
        curr = data.split(":")[2]
        if curr in CURRENCIES:
            with connect_db() as db:
                db.execute("UPDATE users SET currency=?, country_confirmed=1 WHERE user_id=?", (curr, uid))
            await show_vip_screen(cid, uid)
    elif data == "menu:contact":
        set_session(uid, "WAIT_SUPPORT_MSG")
        await send_message(cid, f"💬 Send your message to admin ({BRAND_TAG}) or /cancel:")
    elif data.startswith("openbtn:") and data.split(":", 1)[1].isdigit():
        await request_country_confirmation(cid, uid, "ticket_local:" + data.split(":", 1)[1])
    elif data.startswith("openibtn:") and data.split(":", 1)[1].isdigit():
        await request_country_confirmation(cid, uid, "ticket_intl:" + data.split(":", 1)[1])
    elif data.startswith("plan:"):
        prefs = get_user_prefs(uid)
        if not prefs["confirmed"]:
            await request_country_confirmation(cid, uid, "vip:AUTO")
            return
        pn = data.split(":", 1)[1]
        pl = get_plan(pn)
        if not pl:
            return
        prefs = get_user_prefs(uid)
        c = COUNTRIES.get(prefs["country"] if prefs["country"] in LOCAL_COUNTRIES else "KE", COUNTRIES["KE"])
        disp, _ = format_converted_price(pl["price"], prefs["currency"])
        till, airtel = get_setting("mpesa_till_number", DEFAULT_MPESA_TILL), get_setting("airtel_money_number", DEFAULT_AIRTEL_NUMBER)
        rows = []
        for m in c["methods"]:
            lbl, sty = METHOD_LABELS[m]
            if m == "mpesa_till":
                lbl = f"🏪 Manual M-Pesa Till ({till})"
            elif m == "airtel":
                lbl = f"🔴 Airtel Money ({airtel})"
            rows.append([{"text": lbl, "callback_data": f"pay:{pn}:{m}", "style": sty}])
        rows.append([{"text": "🪙 Pay with Crypto (existing CryptAPI coins)", "callback_data": f"vipcrypt:{pn}", "style": "success"}])
        rows.append([{"text": "⬅️ Back", "callback_data": "menu:vip_local"}])
        await send_message(cid, f"💳 <b>{html_escape(pl['title'])}</b> — {disp}\n\n{c['how']}", {"inline_keyboard": rows})
    elif data.startswith("iplan:"):
        prefs = get_user_prefs(uid)
        if not prefs["confirmed"]:
            await request_country_confirmation(cid, uid, "vip:AUTO")
            return
        pn = data.split(":", 1)[1]
        ip = get_intl_plan(pn)
        if not ip:
            return
        prefs = get_user_prefs(uid)
        disp, _ = format_usd_price(ip["price_usd"], prefs["currency"] if prefs["is_intl"] else "USD")
        rows = [
            [{"text": "🪙 Crypto (CryptAPI — 100+ Coins)", "callback_data": f"ipay:{pn}:crypto", "style": "success"}],
            [{"text": "💲 Card / PayPal / Bank Transfer", "callback_data": f"ipay:{pn}:intl_transfer", "style": "primary"}],
            [{"text": "⬅️ Back", "callback_data": "menu:vip_intl"}],
        ]
        await send_message(cid, f"🌍 <b>{html_escape(ip['title'])}</b> — <b>{html_escape(disp)}</b>\n\n{html_escape(get_setting('intl_payment_note'))}", {"inline_keyboard": rows})
    elif data.startswith("vipcrypt:"):
        prefs = get_user_prefs(uid)
        if not prefs["confirmed"]:
            await request_country_confirmation(cid, uid, "vip:AUTO")
            return
        plan_key = data.split(":", 1)[1]
        if not get_plan(plan_key):
            await send_message(cid, "⚠️ That VIP plan is unavailable.")
            return
        await show_crypto_checkout_menu(cid, uid, plan_key, view="home")
    elif data.startswith("pay:"):
        prefs = get_user_prefs(uid)
        if not prefs["confirmed"]:
            await request_country_confirmation(cid, uid, "vip:AUTO")
            return
        _, pn, prov = data.split(":", 2)
        if prov == "mpesa":
            set_session(uid, "WAIT_MPESA_PHONE", pn)
            await send_message(cid, "📱 Enter Kenyan Safaricom number (<code>0712345678</code>) or /cancel:")
        else:
            await create_manual_order_and_prompt(uid, pn, prov)
    elif data.startswith("ipay:"):
        prefs = get_user_prefs(uid)
        if not prefs["confirmed"]:
            await request_country_confirmation(cid, uid, "vip:AUTO")
            return
        _, pn, prov = data.split(":", 2)
        ok = f"intl:{pn}"
        if prov == "crypto":
            await show_crypto_checkout_menu(cid, uid, ok, view="home")
        else:
            await create_manual_order_and_prompt(uid, ok, prov)
    elif data.startswith("buybtn:"):
        prefs = get_user_prefs(uid)
        if not prefs["confirmed"]:
            _, pending_id, _ = data.split(":", 2)
            await request_country_confirmation(cid, uid, "ticket_local:" + pending_id)
            return
        _, rid, meth = data.split(":", 2)
        if rid.isdigit():
            ok = f"btn:{rid}"
            if meth == "mpesa":
                set_session(uid, "WAIT_MPESA_PHONE", ok)
                await send_message(cid, "📲 Enter Kenyan Safaricom number (<code>0712345678</code>) or /cancel:")
            else:
                await create_manual_order_and_prompt(uid, ok, meth)
    elif data.startswith("buyibtn:"):
        prefs = get_user_prefs(uid)
        if not prefs["confirmed"]:
            _, pending_id, _ = data.split(":", 2)
            await request_country_confirmation(cid, uid, "ticket_intl:" + pending_id)
            return
        _, rid, meth = data.split(":", 2)
        if rid.isdigit():
            ok = f"ibtn:{rid}"
            if meth == "crypto":
                await show_crypto_checkout_menu(cid, uid, ok, view="home")
            else:
                await create_manual_order_and_prompt(uid, ok, meth)
    elif data.startswith("cryptolist|"):
        p = data.split("|")
        if len(p) == 4:
            await show_crypto_checkout_menu(cid, uid, p[1], view=p[2], page=int(p[3]) if p[3].isdigit() else 0, message_id=mid)
    elif data.startswith("cryptopay|"):
        p = data.split("|", 2)
        if len(p) == 3:
            await start_cryptapi_payment(uid, cid, p[1], p[2])
    elif data.startswith("cryptocheck:"):
        er = data.split(":", 1)[1]
        with connect_db() as db:
            order = db.execute("SELECT * FROM orders WHERE external_ref=? AND user_id=?", (er, uid)).fetchone()
        if order and order["status"] != "PAID":
            try:
                if await verify_cryptapi_order_via_logs(order) == "NO_TX":
                    await send_message(cid, f"⏳ No transaction detected yet for <code>{er}</code>.")
            except Exception:
                await send_message(cid, "⚠️ Could not reach CryptAPI right now.")
    elif data.startswith("manualtill:"):
        er = data.split(":", 1)[1]
        with connect_db() as db:
            order = db.execute("SELECT * FROM orders WHERE external_ref=? AND user_id=?", (er, uid)).fetchone()
        if order:
            await send_manual_till_fallback(uid, er, format_order_item_name(order["plan"]), order["amount"])
    elif data.startswith("proof:"):
        er = data.split(":", 1)[1]
        set_session(uid, "WAIT_PAYMENT_PROOF", er)
        await send_message(cid, f"📸 Send payment screenshot/PDF for Ref <code>{er}</code>:")
    elif data.startswith("verify:"):
        er = data.split(":", 1)[1]
        with connect_db() as db:
            order = db.execute("SELECT * FROM orders WHERE external_ref=? AND user_id=?", (er, uid)).fetchone()
        if order and order["payhero_reference"]:
            try:
                if await finalize_paid_order(order, verified=await verify_payhero_transaction(order["payhero_reference"])) == "PENDING":
                    await send_message(cid, f"⏳ Still pending. Use Till <code>{get_setting('mpesa_till_number', DEFAULT_MPESA_TILL)}</code> if needed.")
            except Exception:
                await send_message(cid, "⚠️ PayHero status unavailable right now.")
    elif data.startswith("postpick:"):
        if not is_admin_private_chat(uid, cid, ctype):
            await report_unauthorized_admin_attempt(uid, f"CB:{data}")
            return
        parts = data.split(":")
        sub = parts[1]
        sess = get_session(uid)
        pk = json.loads(sess["payload"]) if (sess and sess["state"] == "POST_PICKER") else {"mode": "custom", "btn_ids": [], "footer": True, "react": True}
        if sub == "toggle" and len(parts) == 3 and parts[2].isdigit():
            bid = int(parts[2])
            if bid in pk["btn_ids"]:
                pk["btn_ids"].remove(bid)
            else:
                pk["btn_ids"].append(bid)
            await show_post_button_picker(cid, uid, pk, message_id=mid)
        elif sub == "all":
            pk["btn_ids"] = [int(b["id"]) for b in get_all_custom_buttons(only_active=True)]
            await show_post_button_picker(cid, uid, pk, message_id=mid)
        elif sub == "none":
            pk["btn_ids"] = []
            await show_post_button_picker(cid, uid, pk, message_id=mid)
        elif sub == "footer":
            pk["footer"] = not pk.get("footer", True)
            await show_post_button_picker(cid, uid, pk, message_id=mid)
        elif sub == "react":
            pk["react"] = not pk.get("react", True)
            await show_post_button_picker(cid, uid, pk, message_id=mid)
        elif sub == "next":
            m = pk.get("mode", "custom")
            if m == "custom":
                pk.update({"media": [], "text": ""})
                set_session(uid, "WAIT_CHANNEL_POST", json.dumps(pk))
                await send_message(cid, "📝 Send text, sticker, video, GIF, or up to 10 photos/videos for Main Channel. Then send /done to publish (or /cancel).")
            elif m == "vip_promo":
                clear_session(uid)
                await publish_vip_post(selected_btn_ids=pk.get("btn_ids", []), include_footer=pk.get("footer", True), include_reactions=pk.get("react", True))
                await send_message(cid, "✅ VIP Promo published!", admin_keyboard(uid))
            elif m == "free_matches":
                clear_session(uid)
                res = await publish_match_batch("FREE", selected_btn_ids=pk.get("btn_ids", []), include_footer=pk.get("footer", True), include_reactions=pk.get("react", True))
                await send_message(cid, "✅ Published FREE matches!" if res else "ℹ️ No queued FREE matches.", admin_keyboard(uid))
    elif data.startswith("admin:"):
        if not is_admin_private_chat(uid, cid, ctype):
            await report_unauthorized_admin_attempt(uid, f"CB:{data}")
            return
        parts = data.split(":")
        act = parts[1]
        if act == "home":
            clear_session(uid)
            await show_admin_dashboard(cid, uid, message_id=mid)
        elif act == "section" and len(parts) == 3:
            await show_admin_section(cid, uid, parts[2], message_id=mid)
        elif act == "reaction_activity":
            enabled = get_setting("reaction_activity_enabled", "1") == "1"
            set_setting("reaction_activity_enabled", "0" if enabled else "1")
            log_audit(uid, "REACTION_ACTIVITY_TOGGLE", "disabled" if enabled else "enabled")
            await answer_callback(q_id, "20-minute activity updates turned " + ("OFF" if enabled else "ON"))
            await show_admin_dashboard(cid, uid, message_id=mid)
        elif act == "stats":
            await show_admin_dashboard(cid, uid, message_id=mid)
        elif act == "system_health":
            await show_admin_system_health(cid, message_id=mid)
        elif act == "system_backup":
            try:
                _backup_health.update({"state": "running", "last_error": None})
                path = await asyncio.to_thread(
                    create_database_backup,
                    connect_db,
                    DB_BACKUP_DIR,
                    USE_POSTGRES,
                    DB_BACKUP_RETENTION_DAYS,
                )
                _backup_health.update({
                    "state": "healthy",
                    "last_success": utcnow().isoformat(),
                    "last_error": None,
                })
                log_audit(uid, "DATABASE_BACKUP_CREATED", path.name)
                await send_message(cid, f"✅ Database backup created: <code>{html_escape(path.name)}</code>")
            except Exception as exc:
                _backup_health.update({"state": "failed", "last_error": str(exc)[:500]})
                log.exception("Admin-requested database backup failed")
                await notify_admin_system_failure("database backup", str(exc))
                await send_message(cid, "❌ Backup failed. The error was logged and a critical alert was recorded.")
            await show_admin_system_health(cid, message_id=mid)
        elif act == "fraud":
            await show_admin_fraud_alerts(cid, message_id=mid)
        elif act == "fraud_review" and len(parts) == 3 and parts[2].isdigit():
            with connect_db() as db:
                reviewed = db.execute(
                    "UPDATE fraud_alerts SET status='REVIEWED',reviewed_by=?,reviewed_at=? "
                    "WHERE id=? AND status='OPEN'",
                    (int(uid), utcnow().isoformat(), int(parts[2])),
                ).rowcount
            if reviewed:
                log_audit(uid, "FRAUD_ALERT_REVIEWED", f"Alert #{parts[2]}")
            await show_admin_fraud_alerts(cid, message_id=mid)
        elif act == "matches":
            await show_admin_matches(cid, uid)
        elif act == "affiliates":
            await show_admin_affiliates(cid, message_id=mid)
        elif act == "archives":
            await show_admin_prediction_archives(cid, message_id=mid)
        elif act == "pub_free":
            await show_post_button_picker(cid, uid, {"mode": "free_matches", "btn_ids": [], "footer": True, "react": True})
        elif act == "pub_vip":
            res = await publish_match_batch("VIP", selected_btn_ids=[], include_footer=True, include_reactions=False)
            await send_message(cid, "✅ Published VIP matches!" if res else "ℹ️ No queued VIP matches.", admin_keyboard(uid))
        elif act == "res" and len(parts) == 4:
            with connect_db() as db:
                db.execute("UPDATE matches SET result=? WHERE id=?", (parts[3], int(parts[2])))
            await sync_channel_message_for_match(int(parts[2]))
            await show_admin_matches(cid, uid)
        elif act == "accums":
            await show_admin_accumulators(cid, uid, message_id=mid)
        elif act == "accum_pub" and len(parts) == 4 and parts[2].isdigit():
            await publish_accumulator_to_channel(int(parts[2]), target=parts[3].upper())
            await show_admin_accumulators(cid, uid, message_id=mid)
        elif act == "accum_rej" and len(parts) == 3 and parts[2].isdigit():
            with connect_db() as db:
                db.execute("UPDATE accumulators SET status='REJECTED' WHERE id=?", (int(parts[2]),))
            await show_admin_accumulators(cid, uid, message_id=mid)
        elif act == "wallets":
            with connect_db() as db:
                total = db.execute("SELECT COALESCE(SUM(balance_kes),0) AS total, COUNT(*) AS n FROM customer_wallets WHERE balance_kes>0").fetchone()
                recent = db.execute("SELECT user_id,tx_ref,tx_type,amount_kes,status,created_at FROM wallet_transactions ORDER BY id DESC LIMIT 12").fetchall()
            lines = [f"💰 Outstanding wallet balances: <b>KSh {int(total['total'] or 0):,}</b>", f"👥 Wallets with funds: <b>{int(total['n'] or 0)}</b>", "", "<b>Recent transactions</b>"]
            lines += [f"• <code>{r['user_id']}</code> · {html_escape(r['tx_type'])} · KSh {int(r['amount_kes']):,} · {html_escape(r['status'])} · <code>{html_escape(r['tx_ref'])}</code>" for r in recent]
            await edit_or_send(cid, mid, "\n".join(lines), {"inline_keyboard": [[{"text": "🔄 Refresh", "callback_data": "admin:wallets"}], [{"text": "⬅️ Admin", "callback_data": "admin:home"}]]})
        elif act == "transactions":
            await show_admin_transactions(cid, uid, message_id=mid)
        elif act == "support":
            await show_admin_support(cid, uid, message_id=mid)
        elif act == "support_reply" and len(parts) == 3 and parts[2].isdigit():
            with connect_db() as db:
                ticket = db.execute("SELECT * FROM support_tickets WHERE id=? AND status='OPEN'", (int(parts[2]),)).fetchone()
            if ticket:
                set_session(uid, "WAIT_SUPPORT_REPLY", parts[2])
                await send_message(cid, f"Type your reply to support ticket #{parts[2]} from member <code>{ticket['user_id']}</code>:")
            else:
                await send_message(cid, "Ticket is no longer open.")
        elif act == "support_close" and len(parts) == 3 and parts[2].isdigit():
            with connect_db() as db:
                db.execute("UPDATE support_tickets SET status='CLOSED', updated_at=? WHERE id=?", (utcnow().isoformat(), int(parts[2])))
            log_audit(uid, "SUPPORT_TICKET_CLOSED", f"Ticket #{parts[2]}")
            await show_admin_support(cid, uid, message_id=mid)
        elif act == "backup":
            await export_admin_data_backup(cid)
            await send_message(cid, "✅ Data archive generated. Store it securely.", {"inline_keyboard": [[{"text": "⬅️ Dashboard", "callback_data": "admin:home"}]]})
        elif act == "viewproof" and len(parts) == 3:
            with connect_db() as db:
                o = db.execute("SELECT * FROM orders WHERE external_ref=?", (parts[2],)).fetchone()
            if o and o["proof_file_id"]:
                kb = {"inline_keyboard": [[{"text": "✅ Approve", "callback_data": f"admin:approve:{parts[2]}", "style": "success"}, {"text": "❌ Reject", "callback_data": f"admin:reject:{parts[2]}", "style": "danger"}]]}
                await telegram("sendDocument" if o["proof_type"] == "document" else "sendPhoto", {"chat_id": cid, ("document" if o["proof_type"] == "document" else "photo"): o["proof_file_id"], "caption": f"Proof {parts[2]}", "reply_markup": kb})
        elif act == "approve" and len(parts) == 3:
            with connect_db() as db:
                order = db.execute("SELECT * FROM orders WHERE external_ref=?", (parts[2],)).fetchone()
            if order:
                res = await finalize_paid_order(order, manual_admin=True)
                await send_message(cid, f"✅ Approved <code>{parts[2]}</code> ({res}).", {"inline_keyboard": [[{"text": "🧾 Transactions", "callback_data": "admin:transactions"}]]})
        elif act == "reject" and len(parts) == 3:
            with connect_db() as db:
                order = db.execute("SELECT * FROM orders WHERE external_ref=?", (parts[2],)).fetchone()
                db.execute("UPDATE orders SET status='FAILED' WHERE external_ref=?", (parts[2],))
            if order:
                asyncio.create_task(send_message(int(order["user_id"]), f"❌ Payment <code>{parts[2]}</code> rejected. Contact {BRAND_TAG}."))
            await send_message(cid, f"🚫 Rejected <code>{parts[2]}</code>.")
        elif act == "vip_manager" or act == "vip_list":
            await show_admin_vip_manager(cid, mid)
        elif act == "vip_add":
            set_session(uid, "WAIT_MANUAL_VIP_USER")
            await send_message(cid, "👑 <b>ADD MANUAL VIP MEMBER</b>\n\nSend the member's numeric Telegram user ID. They must have started a private chat with the bot to receive the VIP invite and expiry reminders. Send /cancel to stop.")
        elif act == "vip_grant_duration" and len(parts) == 4 and parts[2].isdigit() and parts[3].isdigit():
            target_id, duration_seconds = int(parts[2]), int(parts[3])
            duration_options = {
                3600: ("1 Hour", "1 hour"),
                21600: ("6 Hours", "6 hours"),
                43200: ("12 Hours", "12 hours"),
                86400: ("24 Hours", "24 hours"),
                172800: ("2 Days", "2 days"),
                604800: ("1 Week", "7 days"),
                1209600: ("2 Weeks", "14 days"),
                2592000: ("1 Month", "30 days"),
                7776000: ("90 Days", "90 days"),
            }
            if duration_seconds not in duration_options:
                await send_message(cid, "❌ Invalid manual VIP duration.")
            else:
                duration_label, duration_text = duration_options[duration_seconds]
                try:
                    await give_vip_access(
                        target_id,
                        f"manual_{duration_seconds}s",
                        duration_seconds_override=duration_seconds,
                        title_override=f"Manual VIP · {duration_label}",
                    )
                    with connect_db() as db:
                        db.execute("UPDATE subscriptions SET manual_grant=1,grace_until=NULL,reminded=0 WHERE user_id=? AND status='ACTIVE'", (target_id,))
                    log_audit(uid, "MANUAL_VIP_GRANTED", f"User {target_id} · {duration_text}")
                    record_unusual_membership_change_alert(uid, target_id, "MANUAL_VIP_GRANTED")
                    await send_message(cid, f"✅ Manual VIP access granted to <code>{target_id}</code> for <b>{duration_label}</b>. A 24-hour renewal grace period will apply after expiry.", {"inline_keyboard": [[{"text": "👑 VIP Manager", "callback_data": "admin:vip_manager"}]]})
                except Exception as exc:
                    log.exception("Manual VIP grant failed")
                    await send_message(cid, f"❌ Could not grant VIP: <code>{html_escape(str(exc)[:350])}</code>")
        elif act == "vip_grant_days" and len(parts) == 4 and parts[2].isdigit() and parts[3] in ("7", "14", "30", "90"):
            target_id, days = int(parts[2]), int(parts[3])
            try:
                await give_vip_access(target_id, f"manual_{days}d", days_override=days, title_override=f"Manual VIP · {days} days")
                with connect_db() as db:
                    db.execute("UPDATE subscriptions SET manual_grant=1,grace_until=NULL,reminded=0 WHERE user_id=? AND status='ACTIVE'", (target_id,))
                log_audit(uid, "MANUAL_VIP_GRANTED", f"User {target_id} · {days} days")
                record_unusual_membership_change_alert(uid, target_id, "MANUAL_VIP_GRANTED")
                await send_message(cid, f"✅ Manual VIP access granted to <code>{target_id}</code> for <b>{days} days</b>. A 24-hour renewal grace period will apply after expiry.", {"inline_keyboard": [[{"text": "👑 VIP Manager", "callback_data": "admin:vip_manager"}]]})
            except Exception as exc:
                log.exception("Manual VIP grant failed")
                await send_message(cid, f"❌ Could not grant VIP: <code>{html_escape(str(exc)[:350])}</code>")
        elif act == "users":
            await show_admin_users(cid, uid)
        elif act == "buttons":
            await show_admin_buttons(cid, message_id=mid)
        elif act == "btn_view" and len(parts) == 3 and parts[2].isdigit():
            await show_admin_button_detail(cid, int(parts[2]), message_id=mid)
        elif act == "btn_media" and len(parts) == 3 and parts[2].isdigit():
            clear_session(uid)
            await show_admin_button_media(cid, int(parts[2]), message_id=mid)
        elif act == "btn_media_add" and len(parts) == 3 and parts[2].isdigit():
            set_session(uid, "WAIT_BTN_MEDIA", parts[2])
            await send_message(cid, "🖼️ Send ticket photo(s) now, then /done:")
        elif act == "btn_media_prev" and len(parts) == 3 and parts[2].isdigit():
            b = get_custom_button(int(parts[2]))
            if b:
                await send_offer_ticket_media(cid, f"btn:{b['id']}", b["label"])
        elif act == "btn_media_clr" and len(parts) == 3 and parts[2].isdigit():
            with connect_db() as db:
                db.execute("DELETE FROM ticket_media WHERE offer_key=?", ("btn:" + parts[2],))
            await show_admin_button_media(cid, int(parts[2]), message_id=mid)
        elif act == "btn_add_ticket":
            set_session(uid, "WAIT_BTN_ADD_TICKET")
            await send_message(cid, "➕ Send: <code>Label | Local_KES | Intl_USD | Days</code>\nExample: <code>💎 Diamond | 1500 | 20 | 0</code>")
        elif act == "btn_add_url":
            set_session(uid, "WAIT_BTN_ADD_URL")
            await send_message(cid, "🔗 Send: <code>Label | https://...</code>")
        elif act == "btn_setprice" and len(parts) == 3:
            set_session(uid, "WAIT_BTN_SETPRICE", parts[2])
            await send_message(cid, "🇰🇪 Enter <b>Local KES price</b>:")
        elif act == "btn_setintlprice" and len(parts) == 3:
            set_session(uid, "WAIT_BTN_SETINTLPRICE", parts[2])
            await send_message(cid, "🌍 Enter <b>International USD price</b> (e.g. <code>15</code> or <code>19.99</code>):")
        elif act == "btn_setdays" and len(parts) == 3:
            set_session(uid, "WAIT_BTN_SETDAYS", parts[2])
            await send_message(cid, "📅 Enter VIP days (0 = ticket image only):")
        elif act == "btn_rename" and len(parts) == 3:
            set_session(uid, "WAIT_BTN_RENAME", parts[2])
            await send_message(cid, "✏️ Send new label:")
        elif act == "btn_setdesc" and len(parts) == 3:
            set_session(uid, "WAIT_BTN_SETDESC", parts[2])
            await send_message(cid, "📝 Send description:")
        elif act == "btn_style" and len(parts) == 3 and parts[2].isdigit():
            b = get_custom_button(int(parts[2]))
            if b:
                cur = b["style"] if b["style"] in BUTTON_STYLES else "primary"
                nxt = BUTTON_STYLES[(BUTTON_STYLES.index(cur) + 1) % len(BUTTON_STYLES)]
                with connect_db() as db:
                    db.execute("UPDATE custom_buttons SET style=? WHERE id=?", (nxt, int(parts[2])))
                await show_admin_button_detail(cid, int(parts[2]), message_id=mid)
        elif act == "btn_del" and len(parts) == 3:
            await edit_or_send(cid, mid, "🗑️ Remove button?", {"inline_keyboard": [[{"text": "✅ Yes", "callback_data": f"admin:btn_del_yes:{parts[2]}", "style": "danger"}, {"text": "❌ Cancel", "callback_data": f"admin:btn_view:{parts[2]}"}]]})
        elif act == "btn_del_yes" and len(parts) == 3:
            with connect_db() as db:
                db.execute("DELETE FROM custom_buttons WHERE id=?", (int(parts[2]),))
            await show_admin_buttons(cid, message_id=mid)
        elif act == "post_channel":
            await show_post_button_picker(cid, uid, {"mode": "custom", "btn_ids": [], "footer": True, "react": True})
        elif act == "post_vip_channel":
            set_session(uid, "WAIT_VIP_CHANNEL_POST", json.dumps({"media": [], "text": ""}))
            await send_message(cid, "💎 Send VIP post text, sticker, video, GIF, or up to 10 photos/videos. Then send /done to publish (or /cancel).")
        elif act == "post":
            await show_post_button_picker(cid, uid, {"mode": "vip_promo", "btn_ids": [], "footer": True, "react": True})
        elif act == "broadcast":
            set_session(uid, "WAIT_BROADCAST")
            await send_message(cid, "📣 Send broadcast text or photo:")
        elif act == "reply" and len(parts) == 3:
            set_session(uid, "WAIT_ADMIN_REPLY", parts[2])
            await send_message(cid, f"💬 Reply to <code>{parts[2]}</code>:")
        elif act == "country_prices":
            await show_country_price_countries(cid, message_id=mid)
        elif act == "cprice_country" and len(parts) == 3:
            await show_country_price_items(cid, parts[2], message_id=mid)
        elif act == "cprice_type" and len(parts) == 4:
            await show_country_price_offer_list(cid, parts[2], parts[3], message_id=mid)
        elif act == "cprice_set" and len(parts) == 5:
            code, typ, key = parts[2], parts[3], parts[4]
            if code in COUNTRIES and typ in ("plan", "intl_plan", "ticket"):
                set_session(uid, "WAIT_COUNTRY_PRICE", json.dumps({"country": code, "type": typ, "key": key}))
                current = get_saved_country_price(code, typ, key)
                current_text = country_price_display(current["amount"], current["currency"]) if current else "Not set (default price is currently used)"
                await send_message(cid, f"💰 <b>Set country price</b>\nCountry: <b>{html_escape(COUNTRIES[code]['name'])}</b>\nCurrency: <b>{COUNTRIES[code]['currency']}</b>\nCurrent saved price: <b>{html_escape(current_text)}</b>\n\nSend the new number (decimals allowed). Send 0 to remove the override:")
        elif act == "packages":
            await show_admin_packages(cid, message_id=mid)
        elif act == "editprice" and len(parts) == 3:
            set_session(uid, "WAIT_PLAN_PRICE", parts[2])
            await send_message(cid, f"🇰🇪 Enter new KES price for <b>{parts[2]}</b>:")
        elif act == "intl_packages":
            await show_admin_intl_packages(cid, message_id=mid)
        elif act == "edit_intl_price" and len(parts) == 3:
            set_session(uid, "WAIT_INTL_PLAN_PRICE", parts[2])
            await send_message(cid, f"💵 Enter new <b>USD price</b> for <b>{html_escape(parts[2])}</b>:")
        elif act == "add_intl_plan":
            set_session(uid, "WAIT_ADD_INTL_PLAN")
            await send_message(cid, "➕ Send: <code>Title | USD Price | Days | Benefits</code>")
        elif act == "del_intl_plan" and len(parts) == 3:
            with connect_db() as db:
                db.execute("DELETE FROM intl_plans WHERE name=?", (parts[2],))
            await show_admin_intl_packages(cid, message_id=mid)
        elif act == "edit_intl_note":
            set_session(uid, "WAIT_INTL_NOTE")
            await send_message(cid, "📝 Send international transfer instructions:")
        elif act == "channels":
            await show_admin_settings(cid, message_id=mid)
        elif act == "payhero_diag":
            await show_admin_payhero_diag(cid, message_id=mid)
        elif act == "ph_use_ch" and len(parts) == 3 and parts[2].isdigit():
            set_setting("payhero_channel_id", parts[2])
            await show_admin_payhero_diag(cid, message_id=mid)
        elif act == "cryptapi":
            await show_admin_cryptapi_panel(cid, message_id=mid)
        elif act == "cry_refresh":
            await fetch_cryptapi_catalog(force=True)
            await show_admin_cryptapi_panel(cid, message_id=mid)
        elif act == "cry_set" and len(parts) == 3:
            set_session(uid, "WAIT_CRY_WALLET", parts[2].lower())
            await send_message(cid, f"🪙 Paste <b>{html_escape(parts[2].upper())}</b> wallet address (or <code>clear</code>):")
        elif act == "cry_set_custom":
            set_session(uid, "WAIT_CRY_CUSTOM_WALLET")
            await send_message(cid, "🎯 Send: <code>ticker | wallet_address</code>")
        elif act == "toggle_autoshot":
            set_setting("auto_confirm_screenshot", "0" if get_setting("auto_confirm_screenshot", "0") == "1" else "1")
            await show_admin_settings(cid, message_id=mid)
        elif act == "export":
            await export_csv_backups(cid)
        elif act == "audit":
            with connect_db() as db:
                logs = db.execute("SELECT * FROM audit_logs ORDER BY id DESC LIMIT 15").fetchall()
            await send_message(cid, "🛡️ <b>AUDIT LOGS</b>\n\n" + ("\n".join(f"• {l['action']}: {html_escape(l['details'])}" for l in logs) or "None."), admin_keyboard(uid))


async def show_admin_flexible_vip(chat_id, message_id=None):
    if not is_admin_private_chat(ADMIN_USER_ID, chat_id):
        return
    config = flexible_vip_config()
    with connect_db() as db:
        payment_counts = db.execute(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN status='PAID' THEN 1 ELSE 0 END) AS paid, "
            "SUM(CASE WHEN status='PENDING' THEN 1 ELSE 0 END) AS pending, "
            "SUM(CASE WHEN status='FAILED' THEN 1 ELSE 0 END) AS failed "
            "FROM vip_flexible_payments"
        ).fetchone()
        pass_counts = db.execute(
            "SELECT SUM(CASE WHEN status IN ('UNUSED','USED') AND expires_at>? THEN 1 ELSE 0 END) AS active, "
            "SUM(CASE WHEN status='EXPIRED' THEN 1 ELSE 0 END) AS expired, "
            "SUM(CASE WHEN status='UNUSED' THEN 1 ELSE 0 END) AS unused "
            "FROM vip_passes",
            (utcnow().isoformat(),),
        ).fetchone()
    body = (
        "💳 <b>FLEXIBLE VIP PAYMENTS & PASSES</b>\n\n"
        f"Option: <b>{'ON' if config['enabled'] else 'OFF'}</b>\n"
        f"Minimum: <b>KSh {config['minimum']:,}</b>\n"
        f"Weekly basis: <b>KSh {config['weekly_price']:,} = 7 days</b>\n\n"
        f"Payments: {int(payment_counts['total'] or 0)} total · "
        f"{int(payment_counts['paid'] or 0)} paid · "
        f"{int(payment_counts['pending'] or 0)} pending · "
        f"{int(payment_counts['failed'] or 0)} failed\n"
        f"Passes: {int(pass_counts['active'] or 0)} active · "
        f"{int(pass_counts['expired'] or 0)} expired · "
        f"{int(pass_counts['unused'] or 0)} unused"
    )
    keyboard = {"inline_keyboard": [
        [{"text": "🧾 All Payments", "callback_data": "admin:flexvip:payments"},
          {"text": "✅ Active Passes", "callback_data": "admin:flexvip:active"}],
        [{"text": "⌛ Expired Passes", "callback_data": "admin:flexvip:expired"},
          {"text": "🎟️ Unused Passes", "callback_data": "admin:flexvip:unused"}],
        [{"text": "⚠️ Failed / Revoked", "callback_data": "admin:flexvip:invalid"},
          {"text": "🔎 Search Telegram ID", "callback_data": "admin:flexvip:search"}],
        [{"text": "➕ Grant / Extend VIP", "callback_data": "admin:flexvip:grant"}],
        [{"text": "👥 All VIP Subscriptions", "callback_data": "admin:vip_manager"}],
        [{"text": f"Flexible Option: {'ON' if config['enabled'] else 'OFF'}", "callback_data": "admin:flexvip:toggle"}],
        [{"text": "Minimum Payment", "callback_data": "admin:flexvip:minimum"},
          {"text": "Weekly Price Basis", "callback_data": "admin:flexvip:weekly"}],
        [{"text": "⬅️ Admin Dashboard", "callback_data": "admin:home"}],
    ]}
    await edit_or_send(chat_id, message_id, body, keyboard)


async def show_admin_flexible_vip_list(chat_id, view, user_id=None, message_id=None):
    if not is_admin_private_chat(ADMIN_USER_ID, chat_id):
        return
    now = utcnow().isoformat()
    lines = []
    with connect_db() as db:
        if view == "payments":
            query = (
                "SELECT p.*,v.pass_id,v.status AS pass_status,v.expires_at "
                "FROM vip_flexible_payments p LEFT JOIN vip_passes v ON v.payment_ref=p.external_ref"
            )
            query_params = ()
            if user_id is not None:
                query += " WHERE p.user_id=?"
                query_params = (int(user_id),)
            rows = db.execute(query + " ORDER BY p.created_at DESC LIMIT 15", query_params).fetchall()
            for row in rows:
                line = (
                    f"• <code>{row['user_id']}</code> · KSh {int(row['amount_kes']):,} · "
                    f"{html_escape(row['status'])} · {html_escape(row['created_at'][:16])}\n"
                    f"  Ref: <code>{html_escape(row['provider_transaction_ref'] or row['payhero_reference'] or row['external_ref'])}</code>"
                )
                if row["pass_id"]:
                    line += (
                        f"\n  Pass <code>{html_escape(row['pass_id'])}</code> · "
                        f"{html_escape(row['pass_status'])} · Expires "
                        f"{html_escape(format_local_time(row['expires_at'], 'Africa/Nairobi'))}"
                    )
                lines.append(line)
            if user_id is not None:
                manual_passes = db.execute(
                    "SELECT * FROM vip_passes WHERE user_id=? AND payment_ref IS NULL "
                    "ORDER BY activated_at DESC LIMIT 10",
                    (int(user_id),),
                ).fetchall()
                lines.extend(
                    f"• Manual pass · <code>{r['user_id']}</code> · {html_escape(r['status'])} · "
                    f"<code>{html_escape(r['pass_id'])}</code> · "
                    f"Expires {html_escape(format_local_time(r['expires_at'], 'Africa/Nairobi'))}"
                    for r in manual_passes
                )
        elif view == "invalid":
            failed = db.execute(
                "SELECT external_ref,user_id,amount_kes,status,created_at,failure_reason "
                "FROM vip_flexible_payments WHERE status='FAILED' "
                + ("AND user_id=? " if user_id is not None else "")
                + "ORDER BY created_at DESC LIMIT 10",
                (int(user_id),) if user_id is not None else (),
            ).fetchall()
            revoked = db.execute(
                "SELECT pass_id,user_id,amount_kes,expires_at,source FROM vip_passes "
                "WHERE status='REVOKED' "
                + ("AND user_id=? " if user_id is not None else "")
                + "ORDER BY activated_at DESC LIMIT 10",
                (int(user_id),) if user_id is not None else (),
            ).fetchall()
            lines.extend(
                f"• Failed payment · <code>{r['user_id']}</code> · KSh {int(r['amount_kes']):,} · "
                f"<code>{html_escape(r['external_ref'])}</code> · {html_escape(r['failure_reason'] or r['status'])}"
                for r in failed
            )
            lines.extend(
                f"• Revoked pass · <code>{r['user_id']}</code> · "
                f"<code>{html_escape(r['pass_id'])}</code> · {html_escape(r['source'])}"
                for r in revoked
            )
        else:
            filters = {
                "active": "status IN ('UNUSED','USED') AND expires_at>?",
                "expired": "status='EXPIRED'",
                "unused": "status='UNUSED'",
            }
            where = filters.get(view)
            if not where:
                return
            pass_params: list[object] = [now] if view == "active" else []
            if user_id is not None:
                where += " AND user_id=?"
                pass_params.append(int(user_id))
            rows = db.execute(
                "SELECT * FROM vip_passes WHERE " + where
                + " ORDER BY activated_at DESC LIMIT 20",
                tuple(pass_params),
            ).fetchall()
            for row in rows:
                payment_ref = row["provider_transaction_ref"] or row["payment_ref"] or row["source"]
                lines.append(
                    f"• <code>{row['user_id']}</code> · {html_escape(row['status'])} · "
                    f"KSh {int(row['amount_kes']):,} · <code>{html_escape(row['pass_id'])}</code>\n"
                    f"  Ref: <code>{html_escape(payment_ref)}</code> · "
                    f"Expires {html_escape(format_local_time(row['expires_at'], 'Africa/Nairobi'))}"
                )
    title = {
        "payments": "FLEXIBLE VIP PAYMENTS",
        "active": "ACTIVE VIP PASSES",
        "expired": "EXPIRED VIP PASSES",
        "unused": "UNUSED VIP PASSES",
        "invalid": "FAILED PAYMENTS / REVOKED PASSES",
    }.get(view, "VIP HISTORY")
    suffix = f" for user <code>{int(user_id)}</code>" if user_id is not None else ""
    rows = list(lines)
    revoke_buttons = []
    seen_users = set()
    if view == "active" or user_id is not None:
        with connect_db() as db:
            active_users = db.execute(
                "SELECT DISTINCT user_id FROM vip_passes WHERE status IN ('UNUSED','USED') "
                "AND expires_at>?" + (" AND user_id=?" if user_id is not None else "")
                + " ORDER BY user_id LIMIT 10",
                (now, int(user_id)) if user_id is not None else (now,),
            ).fetchall()
        for row in active_users:
            target_id = int(row["user_id"])
            if target_id not in seen_users:
                seen_users.add(target_id)
                revoke_buttons.append({
                    "text": f"🚫 Revoke {target_id}",
                    "callback_data": f"admin:flexvip:revoke:{target_id}",
                    "style": "danger",
                })
    keyboard_rows = [
        [{"text": "🔄 Refresh", "callback_data": f"admin:flexvip:{view}"},
         {"text": "⬅️ Flexible VIP", "callback_data": "admin:flexvip"}],
    ]
    keyboard_rows.extend([revoke_buttons[i:i + 2] for i in range(0, len(revoke_buttons), 2)])
    keyboard = {"inline_keyboard": keyboard_rows}
    await edit_or_send(
        chat_id, message_id,
        f"📋 <b>{title}</b>{suffix}\n\n" + ("\n\n".join(rows) if rows else "No matching records."),
        keyboard,
    )


async def grant_manual_flexible_vip(user_id, days):
    duration = timedelta(days=int(days))
    with connect_db() as db:
        vip_pass = _create_flexible_vip_pass(
            db, int(user_id), 0, None, None, duration, source="MANUAL"
        )
    await deliver_flexible_vip_pass(vip_pass["pass_id"])
    return vip_pass


async def show_admin_vip_manager(chat_id, message_id=None):
    if str(chat_id) != str(ADMIN_USER_ID):
        return
    now_iso = utcnow().isoformat()
    with connect_db() as db:
        rows = db.execute(
            "SELECT s.user_id,s.plan,s.expires_at,s.status,s.manual_grant,s.grace_until,u.username,u.first_name "
            "FROM subscriptions s LEFT JOIN users u ON u.user_id=s.user_id "
            "ORDER BY CASE WHEN s.status='ACTIVE' THEN 0 ELSE 1 END, s.expires_at ASC LIMIT 15"
        ).fetchall()
        active = db.execute("SELECT COUNT(*) AS n FROM subscriptions WHERE status='ACTIVE' AND (is_lifetime=1 OR expires_at>?)", (now_iso,)).fetchone()["n"]
        manual = db.execute("SELECT COUNT(*) AS n FROM subscriptions WHERE status='ACTIVE' AND manual_grant=1", ()).fetchone()["n"]
    lines = []
    for r in rows:
        who = ("@" + r["username"]) if r["username"] else (r["first_name"] or "Member")
        expiry = "Lifetime" if str(r["expires_at"]).startswith("2099-") else format_local_time(r["expires_at"], "Africa/Nairobi")
        flag = "MANUAL" if int(r["manual_grant"] or 0) else "PAID"
        grace = f" · grace until {format_local_time(r['grace_until'], 'Africa/Nairobi')}" if r["grace_until"] else ""
        lines.append(f"• <code>{r['user_id']}</code> {html_escape(who)} · {html_escape(flag)} · {html_escape(r['status'])} · {html_escape(expiry)}{html_escape(grace)}")
    body = (f"👑 <b>VIP MEMBERSHIP MANAGER</b>\n\nActive VIP: <b>{int(active)}</b>\nManual grants: <b>{int(manual)}</b>\n\n<b>Recent memberships</b>\n" + ("\n".join(lines) if lines else "No memberships yet."))
    kb = {"inline_keyboard": [
        [{"text": "➕ Add Manual VIP", "callback_data": "admin:vip_add", "style": "success"}],
        [{"text": "🔄 Refresh Members", "callback_data": "admin:vip_list"}],
        [{"text": "⬅️ Admin Dashboard", "callback_data": "admin:home"}],
    ]}
    await edit_or_send(chat_id, message_id, body, kb)


async def show_admin_vip_settings(chat_id, message_id=None):
    if str(chat_id) != str(ADMIN_USER_ID): return
    with connect_db() as db:
        plans=db.execute("SELECT name,title,price,days,is_active FROM plans WHERE name IN ('daily','weekly','monthly','premium') ORDER BY CASE name WHEN 'daily' THEN 1 WHEN 'weekly' THEN 2 WHEN 'monthly' THEN 3 ELSE 4 END").fetchall()
    plines="\n".join(f"• {r['title']} ({r['days']} days): KSh {int(r['price']):,} · {'ON' if r['is_active'] else 'OFF'}" for r in plans)
    body=(f"💎 <b>VIP MEMBERSHIP SETTINGS</b>\n\n<b>VIP PLANS</b>\n{plines}\n\nManage membership prices and availability below.")
    kb=[[{"text":"📅 Daily VIP Price","callback_data":"admin:vip_price:daily"},{"text":"📆 Weekly VIP Price","callback_data":"admin:vip_price:weekly"}],
        [{"text":"🗓 Monthly VIP Price","callback_data":"admin:vip_price:monthly"},{"text":"📊 Quarterly VIP Price","callback_data":"admin:vip_price:premium"}],
        [{"text":"Toggle Daily VIP","callback_data":"admin:vip_toggle:daily"},{"text":"Toggle Weekly VIP","callback_data":"admin:vip_toggle:weekly"}],
        [{"text":"Toggle Monthly VIP","callback_data":"admin:vip_toggle:monthly"},{"text":"Toggle Quarterly VIP","callback_data":"admin:vip_toggle:premium"}],
        [{"text":"📌 Publish & Pin JOIN VIP","callback_data":"admin:pin_access"}],
        [{"text":"⬅️ Admin Dashboard","callback_data":"admin:home"}]]
    await edit_or_send(chat_id,message_id,body,{"inline_keyboard":kb})


async def show_admin_dashboard(chat_id, user_id, message_id=None):
    """Live admin command centre using existing business tables only."""
    if not is_admin(user_id) or str(chat_id) != str(ADMIN_USER_ID):
        return
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    day_ago = (now - timedelta(hours=24)).isoformat()
    week_ago = (now - timedelta(days=7)).isoformat()
    with connect_db() as db:
        users_total = db.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
        users_new_24h = db.execute("SELECT COUNT(*) AS n FROM users WHERE created_at>=?", (day_ago,)).fetchone()["n"]
        vip_active = db.execute("SELECT COUNT(*) AS n FROM subscriptions WHERE status='ACTIVE' AND (is_lifetime=1 OR expires_at>=?)", (now_iso,)).fetchone()["n"]
        vip_expired = db.execute("SELECT COUNT(*) AS n FROM subscriptions WHERE status='ACTIVE' AND is_lifetime=0 AND expires_at<?", (now_iso,)).fetchone()["n"]
        paid_total = db.execute("SELECT COUNT(*) AS n FROM orders WHERE status='PAID'").fetchone()["n"]
        pending = db.execute("SELECT COUNT(*) AS n FROM orders WHERE status IN ('PENDING','PENDING_REVIEW','PENDING_PROOF')").fetchone()["n"]
        paid_24h = db.execute("SELECT COUNT(*) AS n FROM orders WHERE status='PAID' AND created_at>=?", (day_ago,)).fetchone()["n"]
        kes_24h = db.execute("SELECT COALESCE(SUM(amount),0) AS n FROM orders WHERE status='PAID' AND market_scope='LOCAL' AND created_at>=?", (day_ago,)).fetchone()["n"]
        usd_24h = db.execute("SELECT COALESCE(SUM(amount_usd),0) AS n FROM orders WHERE status='PAID' AND market_scope='INTL' AND created_at>=?", (day_ago,)).fetchone()["n"]
        kes_week = db.execute("SELECT COALESCE(SUM(amount),0) AS n FROM orders WHERE status='PAID' AND market_scope='LOCAL' AND created_at>=?", (week_ago,)).fetchone()["n"]
        usd_week = db.execute("SELECT COALESCE(SUM(amount_usd),0) AS n FROM orders WHERE status='PAID' AND market_scope='INTL' AND created_at>=?", (week_ago,)).fetchone()["n"]
        market_pending = db.execute("SELECT COUNT(*) AS n FROM marketplace_orders WHERE status IN ('AWAITING_PAYMENT','PENDING_REVIEW','PENDING_PROOF')").fetchone()["n"]
        support_open = db.execute("SELECT COUNT(*) AS n FROM support_tickets WHERE status='OPEN'").fetchone()["n"]
        fraud_open = db.execute("SELECT COUNT(*) AS n FROM fraud_alerts WHERE status='OPEN'").fetchone()["n"]
        latest_logs = db.execute("SELECT action,details,created_at FROM audit_logs ORDER BY id DESC LIMIT 3").fetchall()
    db_lbl = "Hosted PostgreSQL · pooled"
    log_lines = "\n".join(f"• {html_escape(str(r['action']))}: {html_escape(str(r['details'])[:75])}" for r in latest_logs) or "• No audit events recorded yet"
    body = (
        f"⚡ <b>{PROJECT_NAME} · COMMAND CENTRE</b>\n"
        f"<i>Live business snapshot · UTC</i>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 <b>MEMBERS</b>\n"
        f"Total: <b>{users_total:,}</b>   New (24h): <b>+{users_new_24h:,}</b>\n"
        f"👑 Active VIP: <b>{vip_active:,}</b>   Expired: <b>{vip_expired:,}</b>\n\n"
        f"💰 <b>REVENUE · LAST 24 HOURS</b>\n"
        f"🇰🇪 KES <b>{int(kes_24h):,}</b>   🌍 USD <b>${float(usd_24h):,.2f}</b>\n"
        f"Paid orders: <b>{paid_24h:,}</b>   All-time paid: <b>{paid_total:,}</b>\n"
        f"📈 7-day revenue: <b>KES {int(kes_week):,}</b> · <b>${float(usd_week):,.2f}</b>\n\n"
        f"🧾 <b>OPERATIONS</b>\n"
        f"Pending VIP payments: <b>{pending:,}</b>\n"
        f"Pending marketplace orders: <b>{market_pending:,}</b>\n"
        f"Open support tickets: <b>{support_open:,}</b>\n"
        f"Fraud / safety alerts: <b>{fraud_open:,}</b>\n"
        f"🗄 Database: <b>{html_escape(db_lbl)}</b>\n\n"
        f"🛡️ <b>RECENT ADMIN ACTIVITY</b>\n{log_lines}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<i>Use the controls below to manage each area.</i>"
    )
    await edit_or_send(chat_id, message_id, body, admin_keyboard(user_id))


async def show_admin_system_health(chat_id, message_id=None):
    if not is_admin_private_chat(ADMIN_USER_ID, chat_id):
        return
    try:
        with connect_db() as db:
            db.execute("SELECT 1").fetchone()
        database_status = "Connected"
    except Exception:
        database_status = "Unavailable"
        log.exception("Admin system-health database check failed")

    workers = "\n".join(
        f"• {html_escape(name.replace('_', ' ').title())}: "
        f"<b>{'Running' if task and not task.done() else 'Stopped'}</b>"
        for name, task in _worker_tasks.items()
    ) or "• Workers have not started."
    last_backup = _backup_health["last_success"]
    if last_backup:
        backup_time = format_local_time(last_backup, "Africa/Nairobi")
    else:
        backup_time = "No successful backup recorded in this process."
    backup_state = html_escape(_backup_health["state"].title())
    backup_error = _backup_health["last_error"]
    backup_detail = (
        f"\nLast error: <code>{html_escape(str(backup_error)[:350])}</code>"
        if backup_error else ""
    )
    payhero_status = (
        "Configured" if PAYHERO_AUTH_TOKEN or
        (PAYHERO_API_USERNAME and PAYHERO_API_PASSWORD)
        else "Not configured"
    )
    body = (
        "🩺 <b>SYSTEM HEALTH</b>\n\n"
        f"Database: <b>{database_status}</b>\n"
        f"PayHero credentials: <b>{payhero_status}</b>\n\n"
        f"<b>Background workers</b>\n{workers}\n\n"
        f"Automatic backup: <b>{backup_state}</b>\n"
        f"Last successful backup: <b>{html_escape(backup_time)}</b>"
        f"{backup_detail}\n"
        f"Schedule: every {DB_BACKUP_INTERVAL_HOURS} hours · "
        f"Retention: {DB_BACKUP_RETENTION_DAYS} days"
    )
    keyboard = {"inline_keyboard": [
        [{"text": "📦 Create Backup Now", "callback_data": "admin:system_backup", "style": "success"}],
        [{"text": "🔄 Refresh", "callback_data": "admin:system_health"},
         {"text": "⬅️ Dashboard", "callback_data": "admin:home"}],
    ]}
    await edit_or_send(chat_id, message_id, body, keyboard)


async def show_admin_affiliates(chat_id, message_id=None):
    if not is_admin_private_chat(ADMIN_USER_ID, chat_id):
        return
    with connect_db() as db:
        summary = db.execute(
            "SELECT COUNT(*) AS referrals,COUNT(DISTINCT referred_by) AS affiliates,"
            "SUM(CASE WHEN referral_rewarded=1 THEN 1 ELSE 0 END) AS rewarded "
            "FROM users WHERE referred_by IS NOT NULL"
        ).fetchone()
        top = db.execute(
            "SELECT u.referred_by,COUNT(*) AS referrals,"
            "SUM(CASE WHEN u.referral_rewarded=1 THEN 1 ELSE 0 END) AS rewarded,"
            "a.username,a.first_name FROM users u "
            "LEFT JOIN users a ON a.user_id=u.referred_by "
            "WHERE u.referred_by IS NOT NULL GROUP BY u.referred_by,a.username,a.first_name "
            "ORDER BY referrals DESC LIMIT 10"
        ).fetchall()
    lines = [
        "🤝 <b>AFFILIATES & REFERRALS</b>",
        f"Attributed members: <b>{int(summary['referrals'] or 0)}</b>",
        f"Referrers: <b>{int(summary['affiliates'] or 0)}</b>",
        f"Rewarded claims: <b>{int(summary['rewarded'] or 0)}</b>",
        f"Configured reward: <b>{html_escape(get_setting('referral_reward_days', '2'))} VIP days</b>",
        "",
    ]
    for row in top:
        name = ("@" + row["username"]) if row["username"] else (row["first_name"] or "Member")
        lines.append(
            f"• <code>{row['referred_by']}</code> {html_escape(name)} · "
            f"{int(row['referrals'])} referrals · "
            f"{int(row['rewarded'] or 0)} rewarded"
        )
    if not top:
        lines.append("No referral records yet.")
    await edit_or_send(
        chat_id, message_id, "\n".join(lines),
        {"inline_keyboard": [
            [{"text": "🔄 Refresh", "callback_data": "admin:affiliates"},
             {"text": "⬅️ Dashboard", "callback_data": "admin:home"}],
        ]},
    )


async def show_admin_prediction_archives(chat_id, message_id=None):
    if not is_admin_private_chat(ADMIN_USER_ID, chat_id):
        return
    with connect_db() as db:
        matches = db.execute(
            "SELECT id,tier,match_name,market,tip,odds,match_date,kickoff_time,result "
            "FROM matches WHERE result IN ('WON','LOST','VOID') "
            "ORDER BY match_date DESC,id DESC LIMIT 20"
        ).fetchall()
    lines = ["🗃️ <b>PREDICTION ARCHIVES · SETTLED RESULTS</b>", ""]
    lines.extend(
        f"• #{row['id']} · {html_escape(row['tier'])} · "
        f"{html_escape(row['match_date'])} · <b>{html_escape(row['result'])}</b>\n"
        f"  {html_escape(row['match_name'])} — {html_escape(row['market'])}: "
        f"{html_escape(row['tip'])} ({html_escape(row['odds'])})"
        for row in matches
    )
    if not matches:
        lines.append("No settled prediction records yet.")
    await edit_or_send(
        chat_id, message_id, "\n".join(lines),
        {"inline_keyboard": [
            [{"text": "📊 Update Results", "callback_data": "admin:matches"},
             {"text": "🔄 Refresh", "callback_data": "admin:archives"}],
            [{"text": "⬅️ Dashboard", "callback_data": "admin:home"}],
        ]},
    )


async def show_admin_fraud_alerts(chat_id, message_id=None):
    if not is_admin_private_chat(ADMIN_USER_ID, chat_id):
        return
    with connect_db() as db:
        alerts = db.execute(
            "SELECT id,category,user_id,details,created_at FROM fraud_alerts "
            "WHERE status='OPEN' ORDER BY id DESC LIMIT 15"
        ).fetchall()
        open_count = db.execute(
            "SELECT COUNT(*) AS n FROM fraud_alerts WHERE status='OPEN'"
        ).fetchone()["n"]
        reviewed_count = db.execute(
            "SELECT COUNT(*) AS n FROM fraud_alerts WHERE status='REVIEWED'"
        ).fetchone()["n"]

    lines = [
        "🛡️ <b>FRAUD ALERTS · REVIEW ONLY</b>",
        "Signals are unverified and never automatically restrict members.",
        f"Open: <b>{int(open_count or 0)}</b> · Previously reviewed: "
        f"<b>{int(reviewed_count or 0)}</b>",
        "",
    ]
    buttons = []
    for alert in alerts:
        user_label = str(alert["user_id"]) if alert["user_id"] is not None else "not linked"
        lines.append(
            f"<b>#{alert['id']} · {html_escape(alert['category'])}</b>\n"
            f"Account: <code>{html_escape(user_label)}</code>\n"
            f"{html_escape(alert['details'])}\n"
            f"<i>{html_escape(alert['created_at'])}</i>"
        )
        buttons.append([{
            "text": f"✅ Mark #{alert['id']} Reviewed",
            "callback_data": f"admin:fraud_review:{alert['id']}",
            "style": "success",
        }])
    if not alerts:
        lines.append("No open alerts.")
    buttons.append([
        {"text": "🔄 Refresh", "callback_data": "admin:fraud"},
        {"text": "⬅️ Dashboard", "callback_data": "admin:home"},
    ])
    await edit_or_send(
        chat_id, message_id, "\n\n".join(lines), {"inline_keyboard": buttons}
    )


async def show_admin_support(chat_id, user_id, message_id=None):
    if not is_admin(user_id) or str(chat_id) != str(ADMIN_USER_ID):
        return
    with connect_db() as db:
        tickets = db.execute("SELECT * FROM support_tickets WHERE status='OPEN' ORDER BY created_at DESC LIMIT 12").fetchall()
    lines = ["🎧 <b>SUPPORT INBOX · OPEN TICKETS</b>", ""]
    rows = []
    for t in tickets:
        excerpt = html_escape((t["message"] or "Attachment / message")[:90])
        lines.append(f"<b>#{t['id']}</b> · Member <code>{t['user_id']}</code>\n{excerpt}\n")
        rows.append([{"text": f"💬 Reply #{t['id']}", "callback_data": f"admin:support_reply:{t['id']}", "style": "success"}, {"text": "✅ Close", "callback_data": f"admin:support_close:{t['id']}", "style": "primary"}])
    if not tickets:
        lines.append("No open support tickets.")
    rows.append([{"text": "🔄 Refresh", "callback_data": "admin:support"}, {"text": "⬅️ Dashboard", "callback_data": "admin:home"}])
    await edit_or_send(chat_id, message_id, "\n".join(lines), {"inline_keyboard": rows})


async def export_admin_data_backup(chat_id):
    if str(chat_id) != str(ADMIN_USER_ID):
        return
    tables = ("users", "subscriptions", "orders", "marketplace_orders", "support_tickets", "audit_logs")
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        with connect_db() as db:
            for table in tables:
                rows = db.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
                if rows:
                    headers = list(rows[0].keys())
                else:
                    headers = [r["name"] for r in db.execute(f"SELECT * FROM {table} LIMIT 0").description] if False else []
                    # Keep an empty but valid CSV for tables with no rows.
                    if table == "users": headers = ["user_id", "username", "first_name", "country", "currency", "created_at"]
                    elif table == "subscriptions": headers = ["user_id", "plan", "expires_at", "status", "is_lifetime", "reminded", "manual_grant", "grace_until"]
                    elif table == "orders": headers = ["external_ref", "user_id", "plan", "amount", "status", "created_at"]
                    elif table == "marketplace_orders": headers = ["order_ref", "user_id", "product_name", "status", "created_at"]
                    elif table == "support_tickets": headers = ["id", "user_id", "message", "status", "created_at", "updated_at"]
                    else: headers = ["id", "actor_id", "action", "details", "created_at"]
                out = io.StringIO()
                writer = csv.writer(out)
                writer.writerow(headers)
                for row in rows:
                    writer.writerow([row[h] for h in headers])
                archive.writestr(f"{table}.csv", out.getvalue())
        archive.writestr("README.txt", "Prime Tips Empire data export. Store this archive securely; it contains member and transaction information.")
    payload.seek(0)
    await telegram_send_document(chat_id, f"prime_tips_empire_backup_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.zip", payload.getvalue(), "🗂️ Admin data backup · Keep this file private.")
    log_audit(int(ADMIN_USER_ID), "DATA_BACKUP_EXPORTED", "CSV archive: users, subscriptions, orders, marketplace, support, audit logs")


async def show_admin_settings(chat_id, message_id=None):
    if str(chat_id) != str(ADMIN_USER_ID):
        return
    ashot = get_setting("auto_confirm_screenshot", "0") == "1"
    txt = f"⚙️ <b>CHANNELS & PAYMENT SETTINGS</b>\n📢 Main: <code>{html_escape(get_setting('main_channel_id'))}</code> | 💎 VIP: <code>{html_escape(get_setting('vip_channel_id'))}</code>\n📲 PayHero Ch: <code>{html_escape(str(get_setting('payhero_channel_id', PAYHERO_CHANNEL_ID)))}</code> | 🏪 Till: <code>{html_escape(get_setting('mpesa_till_number'))}</code>\n🔴 Airtel: <code>{html_escape(get_setting('airtel_money_number'))}</code> | 🪙 Crypto Wallets: <b>{len(get_cryptapi_wallets_map())}</b>"
    kb = {"inline_keyboard": [[{"text": "🩺 Test PayHero & Channels", "callback_data": "admin:payhero_diag", "style": "primary"}], [{"text": "🪙 CryptAPI Crypto Wallets", "callback_data": "admin:cryptapi", "style": "success"}], [{"text": "🌍 International Plans & Prices ($)", "callback_data": "admin:intl_packages", "style": "danger"}], [{"text": f"📸 Screenshot Auto-Deliver: {'ON' if ashot else 'OFF'}", "callback_data": "admin:toggle_autoshot", "style": "success" if ashot else "primary"}], [{"text": "⬅️ Admin", "callback_data": "admin:home"}]]}
    await edit_or_send(chat_id, message_id, txt, kb)


async def show_admin_stats(chat_id, user_id):
    if not is_admin(user_id) or str(chat_id) != str(ADMIN_USER_ID):
        return
    with connect_db() as db:
        uc = db.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
        vc = db.execute("SELECT COUNT(*) AS n FROM subscriptions WHERE status='ACTIVE'").fetchone()["n"]
        pc = db.execute("SELECT COUNT(*) AS n FROM orders WHERE status='PAID'").fetchone()["n"]
        rk = db.execute("SELECT COALESCE(SUM(amount),0) AS n FROM orders WHERE status='PAID' AND market_scope='LOCAL'").fetchone()["n"]
        ru = db.execute("SELECT COALESCE(SUM(amount_usd),0) AS n FROM orders WHERE status='PAID' AND market_scope='INTL'").fetchone()["n"]
    db_lbl = "Hosted PostgreSQL ✅ (Pooled)"
    await send_message(chat_id, f"📊 <b>{PROJECT_NAME} OVERVIEW</b>\n🗄 DB: {db_lbl}\n👤 Users: <b>{uc}</b> | 👑 VIPs: <b>{vc}</b> | ✅ Paid: <b>{pc}</b>\n🇰🇪 Local: <b>KES {rk:,}</b> | 🌍 Intl: <b>${float(ru):,.2f} USD</b>", admin_keyboard(user_id))


async def show_admin_matches(chat_id, user_id):
    if not is_admin(user_id) or str(chat_id) != str(ADMIN_USER_ID):
        return
    with connect_db() as db:
        qf = db.execute("SELECT COUNT(*) AS n FROM matches WHERE tier='FREE' AND publish_status='QUEUED'").fetchone()["n"]
        qv = db.execute("SELECT COUNT(*) AS n FROM matches WHERE tier='VIP' AND publish_status='QUEUED'").fetchone()["n"]
        rec = db.execute("SELECT * FROM matches ORDER BY id DESC LIMIT 6").fetchall()
    rows = [[{"text": f"📢 Post FREE ({qf})", "callback_data": "admin:pub_free", "style": "success"}, {"text": f"💎 Post VIP ({qv})", "callback_data": "admin:pub_vip", "style": "danger"}]]
    txt = "⚽ <b>FIXTURES</b>\n\n"
    for m in rec:
        txt += f"• #{m['id']} [{m['tier']}] {html_escape(m['match_name'])} — {m['result']}\n"
        rows.append([{"text": f"#{m['id']} ✅", "callback_data": f"admin:res:{m['id']}:WON", "style": "success"}, {"text": "❌", "callback_data": f"admin:res:{m['id']}:LOST", "style": "danger"}, {"text": "⚪", "callback_data": f"admin:res:{m['id']}:VOID", "style": "primary"}])
    rows.append([{"text": "⬅️ Admin", "callback_data": "admin:home"}])
    await send_message(chat_id, txt, {"inline_keyboard": rows})


async def show_admin_accumulators(chat_id, user_id, message_id=None):
    if not is_admin(user_id) or str(chat_id) != str(ADMIN_USER_ID):
        return
    with connect_db() as db:
        accs = db.execute("SELECT * FROM accumulators ORDER BY id DESC LIMIT 6").fetchall()
    lines, rows = [], []
    for a in accs:
        lines.append(f"• <b>#{a['id']} [{html_escape(a['category'])}] {html_escape(str(a['total_odds']))}x</b> — {html_escape(a['status'])}")
        r = [{"text": f"📢 Main #{a['id']}", "callback_data": f"admin:accum_pub:{a['id']}:MAIN", "style": "success"}, {"text": f"💎 VIP #{a['id']}", "callback_data": f"admin:accum_pub:{a['id']}:VIP", "style": "primary"}]
        if a["status"] == "PENDING_ADMIN":
            r.append({"text": "❌", "callback_data": f"admin:accum_rej:{a['id']}", "style": "danger"})
        rows.append(r)
    rows.append([{"text": "⬅️ Admin", "callback_data": "admin:home"}])
    await edit_or_send(chat_id, message_id, "🎯 <b>ACCUMULATORS</b>\n\n" + ("\n".join(lines) if lines else "None."), {"inline_keyboard": rows})


async def show_admin_transactions(chat_id, user_id, message_id=None):
    if not is_admin(user_id) or str(chat_id) != str(ADMIN_USER_ID):
        return
    with connect_db() as db:
        pend = db.execute("SELECT * FROM orders WHERE status IN ('PENDING_REVIEW','PENDING_PROOF') ORDER BY created_at DESC LIMIT 6").fetchall()
        ords = db.execute("SELECT * FROM orders ORDER BY created_at DESC LIMIT 10").fetchall()
    rows, plines = [], []
    for o in pend:
        plines.append(f"• [{o['market_scope']}] <code>{o['external_ref']}</code> 👤<code>{o['user_id']}</code> | {html_escape(format_order_item_name(o['plan']))}")
        r = [{"text": f"✅ {o['external_ref']}", "callback_data": f"admin:approve:{o['external_ref']}", "style": "success"}, {"text": "❌", "callback_data": f"admin:reject:{o['external_ref']}", "style": "danger"}]
        if o["proof_file_id"]:
            r.append({"text": "👁️", "callback_data": f"admin:viewproof:{o['external_ref']}", "style": "primary"})
        rows.append(r)
    rlines = [f"• [{o['market_scope']}] <code>{o['external_ref']}</code> {html_escape(format_order_item_name(o['plan']))} [{o['status']}]" for o in ords]
    rows.append([{"text": "🔄 Refresh", "callback_data": "admin:transactions"}, {"text": "⬅️ Admin", "callback_data": "admin:home"}])
    pre = ("⏳ <b>PENDING</b>\n" + "\n".join(plines) + "\n\n") if plines else ""
    await edit_or_send(chat_id, message_id, pre + "🧾 <b>RECENT ORDERS</b>\n" + ("\n".join(rlines) if rlines else "None."), {"inline_keyboard": rows})


async def show_admin_users(chat_id, user_id):
    if not is_admin(user_id) or str(chat_id) != str(ADMIN_USER_ID):
        return
    with connect_db() as db:
        us = db.execute("SELECT * FROM users ORDER BY created_at DESC LIMIT 10").fetchall()
    await send_message(chat_id, "👥 <b>USERS</b>\n\n" + "\n".join(f"• <code>{u['user_id']}</code> @{u['username'] or u['first_name']} [{u['country'] or 'Unset'}/{u['currency']}]" for u in us), admin_keyboard(user_id))


async def show_country_price_countries(chat_id, message_id=None):
    if str(chat_id) != str(ADMIN_USER_ID):
        return
    rows = []
    items = list(COUNTRIES.items())
    for i in range(0, len(items), 2):
        rows.append([{"text": f"{items[j][1]['flag']} {items[j][1]['name']} ({items[j][1]['currency']})", "callback_data": f"admin:cprice_country:{items[j][0]}"} for j in range(i, min(i+2, len(items)))])
    rows.append([{"text": "⬅️ Admin", "callback_data": "admin:home"}])
    await edit_or_send(chat_id, message_id, "🌐 <b>COUNTRY-SPECIFIC PRICING</b>\nChoose a country. You can set separate prices for VIP plans and ticket buttons. Existing default prices remain as fallback until you set an override.", {"inline_keyboard": rows})


async def show_country_price_items(chat_id, code, message_id=None):
    if str(chat_id) != str(ADMIN_USER_ID) or code not in COUNTRIES:
        return
    c = COUNTRIES[code]
    rows = [[{"text": "👑 VIP Plans", "callback_data": f"admin:cprice_type:{code}:vip"}, {"text": "🎫 Ticket Buttons", "callback_data": f"admin:cprice_type:{code}:ticket"}], [{"text": "⬅️ Countries", "callback_data": "admin:country_prices"}]]
    await edit_or_send(chat_id, message_id, f"{c['flag']} <b>{html_escape(c['name'])}</b> — currency: <b>{c['currency']}</b>\nChoose what to price:", {"inline_keyboard": rows})


async def show_country_price_offer_list(chat_id, code, kind, message_id=None):
    if str(chat_id) != str(ADMIN_USER_ID) or code not in COUNTRIES:
        return
    rows = []
    if kind == "vip":
        with connect_db() as db:
            local_offers = db.execute("SELECT name,title FROM plans ORDER BY price").fetchall()
        intl_offers = get_all_intl_plans(only_active=False)
        rows.append([{"text": "— Local VIP plans —", "callback_data": "admin:country_prices"}])
        for o in local_offers:
            saved = get_saved_country_price(code, "plan", o["name"])
            price_label = country_price_display(saved["amount"], saved["currency"]) if saved else "Default price"
            rows.append([{"text": f"👑 {o['title']} (Local) — {price_label}", "callback_data": f"admin:cprice_set:{code}:plan:{o['name']}"}])
        rows.append([{"text": "— International VIP plans —", "callback_data": "admin:country_prices"}])
        for o in intl_offers:
            saved = get_saved_country_price(code, "intl_plan", o["name"])
            price_label = country_price_display(saved["amount"], saved["currency"]) if saved else "Default price"
            rows.append([{"text": f"🌍 {o['title']} (Intl) — {price_label}", "callback_data": f"admin:cprice_set:{code}:intl_plan:{o['name']}"}])
    else:
        offers = [b for b in get_all_custom_buttons(only_active=False) if b["button_type"] == "TICKET"]
        for b in offers:
            saved = get_saved_country_price(code, "ticket", str(b["id"]))
            price_label = country_price_display(saved["amount"], saved["currency"]) if saved else "Default price"
            rows.append([{"text": f"🎫 {b['label']} — {price_label}", "callback_data": f"admin:cprice_set:{code}:ticket:{b['id']}"}])
    rows.append([{"text": "⬅️ Back", "callback_data": f"admin:cprice_country:{code}"}])
    await edit_or_send(chat_id, message_id, f"Set {html_escape(COUNTRIES[code]['name'])} prices in {COUNTRIES[code]['currency']}. Choose an item:", {"inline_keyboard": rows})


async def show_admin_packages(chat_id, message_id=None):
    if str(chat_id) != str(ADMIN_USER_ID):
        return
    with connect_db() as db:
        plans = db.execute("SELECT * FROM plans ORDER BY price").fetchall()
    rows = [[{"text": f"🇰🇪 {p['title']} (KES {p['price']:,})", "callback_data": f"admin:editprice:{p['name']}", "style": "success"}] for p in plans]
    rows.append([{"text": "🌍 Edit International Plans ($)", "callback_data": "admin:intl_packages", "style": "danger"}])
    rows.append([{"text": "⬅️ Admin", "callback_data": "admin:home"}])
    await edit_or_send(chat_id, message_id, "🇰🇪 <b>LOCAL VIP PLANS (KES)</b>", {"inline_keyboard": rows})


async def export_csv_backups(chat_id):
    if str(chat_id) != str(ADMIN_USER_ID):
        return
    with connect_db() as db:
        ords = db.execute("SELECT * FROM orders ORDER BY created_at DESC").fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["external_ref", "scope", "user_id", "plan", "amount_kes", "amount_usd", "currency", "local_amount", "provider", "status", "receipt", "created_at"])
    for o in ords:
        w.writerow([o["external_ref"], o["market_scope"], o["user_id"], format_order_item_name(o["plan"]), o["amount"], o["amount_usd"], o["currency"], o["local_amount"], o["provider"], o["status"], o["mpesa_receipt"], o["created_at"]])
    await telegram_send_document(chat_id, "prime_tips_empire_orders.csv", buf.getvalue().encode("utf-8"), "📦 Orders CSV")


async def _send_album_reaction_panel_after_delay(media_group_id, channel_id):
    """Wait for all media_group channel_post updates, then add one panel after the album."""
    group_key = str(media_group_id)
    current_task = asyncio.current_task()
    try:
        # Debounce album items so the panel appears shortly after the final item.
        await asyncio.sleep(ALBUM_REACTION_QUIET_SECONDS)
        with connect_db() as db:
            group = db.execute(
                "SELECT first_message_id, channel_id FROM channel_media_groups WHERE media_group_id=?",
                (group_key,),
            ).fetchone()
        if not group:
            return
        target_channel = str(group["channel_id"] or channel_id)
        first_message_id = int(group["first_message_id"])
        await send_album_reaction_panel(
            target_channel, first_message_id, [], False, True
        )
        log.info("Added reaction panel for Main Channel album %s (first message %s)",
                 group_key, first_message_id)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Failed to add reaction panel for Main Channel album %s", group_key)
    finally:
        if _album_reaction_tasks.get(group_key) is current_task:
            _album_reaction_tasks.pop(group_key, None)


async def handle_channel_post(message):
    """Add reactions to eligible Main Channel posts; stickers are always excluded."""
    chat = message.get("chat") or {}
    channel_id = str(chat.get("id") or "")
    main_channel_id = str(get_setting("main_channel_id", CHANNEL_ID) or "")
    channel_username = str(chat.get("username") or "")
    if not channel_id or (channel_id != main_channel_id and (not channel_username or ("@" + channel_username).lower() != main_channel_id.lower())):
        return
    # Check sticker payload before album bookkeeping or reaction metadata.
    # Telegram video/animated stickers are still represented by the `sticker` key.
    if message.get("sticker"):
        sticker_message_id = message.get("message_id")
        if sticker_message_id:
            exclude_post_from_reactions(int(sticker_message_id), "sticker")
            # Clear any legacy inline keyboard left by an older app version.
            try:
                await telegram("editMessageReplyMarkup", {
                    "chat_id": channel_id,
                    "message_id": int(sticker_message_id),
                    "reply_markup": {"inline_keyboard": []},
                })
            except Exception as exc:
                log.debug("Could not clear legacy sticker keyboard for %s: %s", sticker_message_id, exc)
        return
    # Scope this automatic path to media posts, including MP4 files sent as documents.
    if not any(message.get(k) for k in ("photo", "video", "document", "animation")):
        return
    message_id = message.get("message_id")
    if not message_id:
        return
    media_group_id = message.get("media_group_id")
    if media_group_id:
        with connect_db() as db:
            db.execute(
                "INSERT INTO channel_media_groups(media_group_id,first_message_id,channel_id,created_at) VALUES(?,?,?,?) "
                "ON CONFLICT(media_group_id) DO NOTHING",
                (str(media_group_id), int(message_id), channel_id, utcnow().isoformat()),
            )
            group = db.execute(
                "SELECT first_message_id FROM channel_media_groups WHERE media_group_id=?",
                (str(media_group_id),),
            ).fetchone()
        # Restart the short quiet-period timer as each album item arrives. Do
        # not sleep in this handler: the update worker must keep processing.
        group_key = str(media_group_id)
        if group:
            previous_task = _album_reaction_tasks.get(group_key)
            if previous_task:
                previous_task.cancel()
            _album_reaction_tasks[group_key] = asyncio.create_task(
                _send_album_reaction_panel_after_delay(group_key, channel_id)
            )
        return
    # Single-media posts keep their existing inline reaction keyboard.
    save_channel_post_meta(int(message_id), [], True, False, channel_id=channel_id)
    await attach_reaction_keyboard(channel_id, int(message_id))


async def handle_vip_chat_member(update):
    chat = update.get("chat") or {}
    vip_chat = str(get_setting("vip_channel_id", VIP_CHANNEL_ID) or "")
    if str(chat.get("id") or "") != vip_chat:
        return
    member = update.get("new_chat_member") or {}
    member_user = member.get("user") or {}
    invite = update.get("invite_link") or {}
    invite_url = invite.get("invite_link")
    if not invite_url or not member_user.get("id"):
        return
    if member.get("status") not in ("member", "administrator", "creator"):
        return
    with connect_db() as db:
        db.execute(
            "UPDATE vip_passes SET status='USED',used_at=? WHERE invitation_link=? "
            "AND user_id=? AND status='UNUSED' AND expires_at>?",
            (utcnow().isoformat(), invite_url, int(member_user["id"]), utcnow().isoformat()),
        )


async def _process_update_safe(update):
    try:
        if "message" in update:
            await handle_message(update["message"])
        elif "channel_post" in update:
            await handle_channel_post(update["channel_post"])
        elif "callback_query" in update:
            await handle_callback(update["callback_query"])
        elif "chat_join_request" in update:
            await handle_join_request(update["chat_join_request"])
        elif "chat_member" in update:
            await handle_vip_chat_member(update["chat_member"])
        return True
    except Exception:
        log.exception("Update processing failed; queued update will be retried")
        return False


try:
    TELEGRAM_UPDATE_MAX_ATTEMPTS = max(1, int(env_str("TELEGRAM_UPDATE_MAX_ATTEMPTS", "10") or "10"))
except ValueError:
    TELEGRAM_UPDATE_MAX_ATTEMPTS = 10


async def process_telegram_update_queue(limit=25):
    """Process persisted updates; poison updates are parked as DEAD after bounded retries."""
    with connect_db() as db:
        rows = db.execute(
            "SELECT update_id FROM telegram_update_queue WHERE status='PENDING' "
            "OR (status='PROCESSING' AND claimed_at<?) ORDER BY received_at LIMIT ?",
            ((utcnow() - timedelta(minutes=5)).isoformat(), int(limit)),
        ).fetchall()
    for row in rows:
        update_id = int(row["update_id"])
        now = utcnow().isoformat()
        with connect_db() as db:
            claimed = db.execute(
                "UPDATE telegram_update_queue SET status='PROCESSING', claimed_at=? "
                "WHERE update_id=? AND (status='PENDING' OR (status='PROCESSING' AND claimed_at<?))",
                (now, update_id, (utcnow() - timedelta(minutes=5)).isoformat()),
            ).rowcount
        if not claimed:
            continue
        try:
            with connect_db() as db:
                saved = db.execute("SELECT payload FROM telegram_update_queue WHERE update_id=?", (update_id,)).fetchone()
            if not saved:
                continue
            update = json.loads(saved["payload"])
            if await _process_update_safe(update):
                with connect_db() as db:
                    db.execute("DELETE FROM telegram_update_queue WHERE update_id=? AND status='PROCESSING'", (update_id,))
            else:
                with connect_db() as db:
                    db.execute(
                        "UPDATE telegram_update_queue SET attempts=attempts+1, "
                        "status=CASE WHEN attempts+1>=? THEN 'DEAD' ELSE 'PENDING' END, claimed_at=NULL "
                        "WHERE update_id=? AND status='PROCESSING'",
                        (TELEGRAM_UPDATE_MAX_ATTEMPTS, update_id),
                    )
                    parked = db.execute("SELECT status,attempts FROM telegram_update_queue WHERE update_id=?", (update_id,)).fetchone()
                if parked and parked["status"] == "DEAD":
                    log.error("Telegram update %s parked in DEAD state after %s attempts", update_id, parked["attempts"])
        except Exception:
            log.exception("Could not process queued Telegram update %s", update_id)
            with connect_db() as db:
                db.execute(
                    "UPDATE telegram_update_queue SET attempts=attempts+1, "
                    "status=CASE WHEN attempts+1>=? THEN 'DEAD' ELSE 'PENDING' END, claimed_at=NULL "
                    "WHERE update_id=? AND status='PROCESSING'",
                    (TELEGRAM_UPDATE_MAX_ATTEMPTS, update_id),
                )


def _football_fixture_datetime(fixture):
    ts = (fixture.get("fixture") or {}).get("timestamp")
    if ts:
        return datetime.fromtimestamp(int(ts), timezone.utc).astimezone(ZoneInfo(FOOTBALL_TIMEZONE))
    raw = (fixture.get("fixture") or {}).get("date") or fixture.get("utcDate")
    if raw:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(ZoneInfo(FOOTBALL_TIMEZONE))
    return None


def _football_competition_priority(league):
    league_id = int(league.get("id") or 0)
    if league_id in FOOTBALL_LEAGUE_PRIORITY:
        return FOOTBALL_LEAGUE_PRIORITY[league_id]
    name = str(league.get("name") or "").lower()
    country = str(league.get("country") or "").lower()
    # Name-based fallbacks cover international qualifiers and major African
    # competitions whose numeric IDs can vary between data providers/seasons.
    keyword_priorities = [
        (("africa cup of nations", "afcon", "caf champions league"), 90),
        (("caf confederation cup", "african nations championship", "chan"), 84),
        (("world cup", "world cup qualification", "fifa world cup"), 94),
        (("european championship", "uefa nations league", "copa america"), 88),
        (("uefa europa league", "uefa conference league"), 76),
        (("premier league",), 85),
        (("la liga", "laliga", "primera division"), 82),
        (("serie a",), 80),
        (("bundesliga",), 78),
        (("champions league",), 100),
    ]
    for terms, priority in keyword_priorities:
        if any(term in name for term in terms):
            return priority
    # Include major national-team fixtures when the API identifies them as
    # international competitions, without flooding the header with club leagues.
    if country in {"world", "international"} and any(k in name for k in ("qualif", "nations", "friendly", "cup")):
        return 72
    return 0


def _format_football_events(fixtures, now_local):
    selected = []
    for item in fixtures:
        league = item.get("league") or item.get("competition") or {}
        priority = _football_competition_priority(league)
        # Keep the pinned message focused on the competitions selected in the
        # agreed blueprint; ignore unrelated lower-priority leagues.
        if not priority:
            continue
        teams = item.get("teams") or {}
        home = (teams.get("home") or item.get("homeTeam") or {}).get("name") or "Home"
        away = (teams.get("away") or item.get("awayTeam") or {}).get("name") or "Away"
        score = item.get("score") or {}
        goals = item.get("goals") or score.get("fullTime") or score.get("regularTime") or {}
        status = (item.get("fixture") or {}).get("status") or {}
        short = str(status.get("short") or item.get("status") or "")
        status_map = {"IN_PLAY": "LIVE", "PAUSED": "HT", "FINISHED": "FT", "SCHEDULED": "NS", "TIMED": "NS", "POSTPONED": "PST", "CANCELLED": "CANC", "SUSPENDED": "SUSP", "AWARDED": "AWD"}
        short = status_map.get(short, short)
        elapsed = status.get("elapsed")
        dt = _football_fixture_datetime(item)
        if not dt:
            continue
        is_live = short in FOOTBALL_LIVE_STATUSES
        is_finished = short in {"FT", "AET", "PEN", "CANC", "PST", "ABD", "AWD", "WO"}
        # Only today's fixtures are shown. Completed matches remain visible as
        # results for the day; future fixtures show their Nairobi kickoff time.
        if dt.date() != now_local.date():
            continue
        if is_live:
            state = f"🔴 LIVE {str(elapsed) + chr(39) if elapsed is not None else ''}".strip()
            score = f"{goals.get('home', 0)}–{goals.get('away', 0)}"
            detail = f"{state}  {score}"
        elif is_finished:
            if short in {"CANC", "PST", "ABD"}:
                detail = "POSTPONED" if short == "PST" else "CANCELLED"
            else:
                detail = f"FT  {goals.get('home', 0)}–{goals.get('away', 0)}"
        else:
            detail = dt.strftime("%H:%M EAT")
        # Live matches first, then major competitions and kickoff time.
        selected.append((1 if is_live else 0, priority, -int(dt.timestamp()), home, away,
                         str(league.get("name") or "Football"), detail))

    selected.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    lines = []
    for _, _, _, home, away, competition, detail in selected[:PINNED_HEADER_MAX_EVENTS]:
        comp = html_escape(competition)
        lines.append(f"⚽ <b>{html_escape(home)} vs {html_escape(away)}</b>\n   <i>{comp}</i> · {html_escape(detail)}")
    return lines



async def fetch_major_football_fixtures(force=False):
    """Fetch today's football fixtures from Flashscore's public score feed.

    Flashscore has no official public developer API. This uses the same public
    score-feed endpoint used by its website; the endpoint/headers can change or
    be blocked. No paid search provider or OpenAI web_search tool is used.
    """
    cache = _football_fixture_cache
    now_mono = time.monotonic()
    if not force and cache["fetched_at"] and now_mono - cache["fetched_at"] < FOOTBALL_FEED_REFRESH_SECONDS:
        return cache["fixtures"], cache["error"]

    now_utc = datetime.now(timezone.utc)
    local_today = now_utc.astimezone(ZoneInfo(FOOTBALL_TIMEZONE)).date()
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36",
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.flashscore.com/",
        "Origin": "https://www.flashscore.com",
        "x-fsign": "SW9D1eZo",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }
    client = await get_http()
    raw_text = ""
    last_error = "Flashscore did not return a usable fixture feed."
    # Feed version 8 is current in recent public integrations; version 3 is a fallback.
    for version in ("8", "3"):
        url = f"https://local-global.flashscore.ninja/2/x/feed/f_1_0_{version}_en_1"
        try:
            response = await client.get(url, headers=headers, timeout=httpx.Timeout(35.0, connect=10.0))
            response.raise_for_status()
            candidate = response.text or ""
            if "AA÷" in candidate and "AE÷" in candidate and "AF÷" in candidate:
                raw_text = candidate
                break
            last_error = f"Flashscore feed version {version} returned no recognisable match records (HTTP {response.status_code})."
        except Exception as exc:
            last_error = f"Flashscore feed request failed: {str(exc)[:180]}"
            log.warning("Flashscore feed version %s failed: %s", version, str(exc)[:180])

    if not raw_text:
        cache.update({"fetched_at": now_mono, "fixtures": [], "error": last_error})
        return [], last_error

    fixtures = []
    competition = "Competition not listed"
    country = ""
    seen = set()
    try:
        for record in raw_text.split("~"):
            fields = {}
            for field in record.split("¬"):
                if "÷" in field:
                    key, value = field.split("÷", 1)
                    fields[key] = value
            # Competition/country values are carried on tournament header records.
            if fields.get("ZA"):
                competition = fields.get("ZA") or competition
            if fields.get("ZY"):
                country = fields.get("ZY") or country
            event_id = fields.get("AA")
            home = (fields.get("AE") or "").strip()
            away = (fields.get("AF") or "").strip()
            timestamp = fields.get("AD")
            if not event_id or not home or not away or not timestamp:
                continue
            try:
                kickoff = datetime.fromtimestamp(int(timestamp), timezone.utc)
            except (TypeError, ValueError, OverflowError):
                continue
            if kickoff.astimezone(ZoneInfo(FOOTBALL_TIMEZONE)).date() != local_today:
                continue
            pair = (event_id, home.casefold(), away.casefold())
            if pair in seen:
                continue
            seen.add(pair)
            # The list feed does not consistently expose a reliable stage code.
            # Infer only the broad state from the start time; do not invent scores.
            if kickoff > now_utc:
                status = "SCHEDULED"
            elif (now_utc - kickoff).total_seconds() <= 150 * 60:
                status = "IN_PLAY_OR_RECENT"
            else:
                status = "STARTED_EARLIER"
            try:
                home_score = int(fields["AG"]) if fields.get("AG", "").isdigit() else None
                away_score = int(fields["AH"]) if fields.get("AH", "").isdigit() else None
            except (TypeError, ValueError):
                home_score = away_score = None
            comp_name = competition
            if country and country.casefold() not in competition.casefold():
                comp_name = f"{country}: {competition}"
            fixtures.append({
                "id": f"flashscore:{event_id}",
                "homeTeam": {"name": home},
                "awayTeam": {"name": away},
                "competition": {"name": comp_name},
                "status": status,
                "utcDate": kickoff.isoformat(),
                "score": {"fullTime": {"home": home_score, "away": away_score}},
                "source": "FLASHSCORE_PUBLIC_FEED",
                "sourceUrl": f"https://www.flashscore.com/match/{event_id}/",
            })
        fixtures.sort(key=lambda x: x.get("utcDate") or "")
        # Keep a generous daily fixture list; AI prompt will assess all supplied rows.
        fixtures = fixtures[:500]
        if not fixtures:
            raise RuntimeError("Flashscore returned a feed, but no fixtures matched today's Kenya date.")
        cache.update({"fetched_at": now_mono, "fixtures": fixtures, "error": ""})
        log.info("Fetched %s Flashscore fixtures for %s", len(fixtures), local_today.isoformat())
        return fixtures, ""
    except Exception as exc:
        error = f"Could not parse Flashscore fixtures: {str(exc)[:180]}"
        cache.update({"fetched_at": now_mono, "fixtures": [], "error": error})
        log.exception("Flashscore fixture parsing failed")
        return [], error



async def reaction_activity_worker():
    """Increase the combined six-emoji display total by five every ten minutes when enabled."""
    while True:
        await asyncio.sleep(10 * 60)
        try:
            if get_setting("reaction_activity_enabled", "1") != "1":
                continue
            with connect_db() as db:
                posts = db.execute(
                    "SELECT channel_msg_id, channel_id FROM channel_posts "
                    "WHERE include_reactions=1 AND channel_id<>'' "
                    "AND NOT EXISTS (SELECT 1 FROM reaction_exclusions x "
                    "WHERE x.channel_msg_id=channel_posts.channel_msg_id)"
                ).fetchall()
                for post in posts:
                    db.execute(
                        "INSERT INTO post_reaction_activity(channel_msg_id,activity_count) "
                        "VALUES(?,5) ON CONFLICT(channel_msg_id) DO UPDATE SET "
                        "activity_count=post_reaction_activity.activity_count+5",
                        (int(post["channel_msg_id"]),),
                    )
            for post in posts:
                try:
                    with connect_db() as db:
                        panel = db.execute(
                            "SELECT panel_message_id FROM reaction_panel_messages WHERE channel_msg_id=?",
                            (int(post["channel_msg_id"]),),
                        ).fetchone()
                    target_mid = int(post["channel_msg_id"])
                    refresh_mid = int(panel["panel_message_id"]) if panel else target_mid
                    await telegram("editMessageReplyMarkup", {
                        "chat_id": post["channel_id"],
                        "message_id": refresh_mid,
                        "reply_markup": channel_post_keyboard(
                            channel_msg_id=target_mid,
                            reaction_target_id=target_mid if panel else None,
                        ),
                    })
                except Exception as exc:
                    log.debug("Could not refresh reaction activity display for post %s: %s", post["channel_msg_id"], exc)
                await asyncio.sleep(0.15)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("10-minute reaction activity worker failed")


def _ticket_poster_bytes(rows, result_mode=False):
    """Create a clean ticket image containing only games, picks and (for results) outcomes."""
    width = 1080
    row_h = 142
    height = max(360, 90 + row_h * len(rows) + 45)
    img = Image.new("RGB", (width, height), (8, 16, 35))
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", 35)
        small = ImageFont.truetype("DejaVuSans.ttf", 27)
    except Exception:
        font = ImageFont.load_default(); small = ImageFont.load_default()
    y = 40
    for idx, item in enumerate(rows, 1):
        draw.rounded_rectangle((36, y, width-36, y+row_h-16), radius=18, fill=(18, 35, 66), outline=(45, 88, 145), width=2)
        home = str(item.get("home") or "Home")[:34]
        away = str(item.get("away") or "Away")[:34]
        pick = str(item.get("prediction") or "")[:45]
        draw.text((65, y+22), f"{idx}.  {home}  vs  {away}", font=font, fill=(245, 248, 255))
        outcome = str(item.get("status") or "").upper()
        suffix = f"  ·  {outcome}" if result_mode and outcome else ""
        draw.text((65, y+78), pick + suffix, font=small, fill=(90, 220, 170) if outcome == "WON" else (255, 185, 95) if outcome in {"PENDING", "POSTPONED"} else (245, 248, 255))
        y += row_h
    out = io.BytesIO(); img.save(out, format="PNG", optimize=True); return out.getvalue()


async def background_worker():
    global bot_username
    for _ in range(5):
        try:
            bot_username = (await telegram("getMe", {}))["username"]
            # Register user-facing commands globally, then add the private admin command
            # only in the configured owner's Telegram DM.
            public_commands = [
                {"command": "start", "description": "Open the PRIME TIPS main menu"},
                {"command": "football", "description": "Ask a football question"},
                {"command": "ask", "description": "Ask a football question"},
                {"command": "help", "description": "Show bot commands and help"},
            ]
            try:
                await telegram("setMyCommands", {"commands": public_commands, "scope": {"type": "default"}})
                if ADMIN_USER_ID.isdigit():
                    await telegram("setMyCommands", {
                        "commands": public_commands + [{"command": "adminai", "description": "Private admin assistant (owner only)"}],
                        "scope": {"type": "chat", "chat_id": int(ADMIN_USER_ID)},
                    })
            except Exception:
                log.exception("Could not register Telegram command menu; commands remain usable by typing them")
            await telegram("setWebhook", {"url": PUBLIC_URL.rstrip("/") + "/telegram", "secret_token": WEBHOOK_SECRET, "allowed_updates": ["message", "channel_post", "callback_query", "chat_join_request", "chat_member"]})
            log.info("%s webhook ready as @%s", PROJECT_NAME, bot_username)
            break
        except Exception:
            await asyncio.sleep(5)
    while True:
        try:
            await dispatch_pending_fraud_alerts()
            try:
                await process_telegram_update_queue()
            except Exception:
                log.exception("Telegram update queue worker failed")
            await asyncio.gather(refresh_exchange_rates(force=False), fetch_cryptapi_catalog(force=False), return_exceptions=True)
            c_iso, cry_iso = (utcnow() - timedelta(minutes=30)).isoformat(), (utcnow() - timedelta(hours=3)).isoformat()
            with connect_db() as db:
                pstk = db.execute("SELECT * FROM orders WHERE status='PENDING' AND provider='mpesa' AND payhero_reference IS NOT NULL AND created_at>=?", (c_iso,)).fetchall()
                pcry = db.execute("SELECT * FROM orders WHERE status='PENDING' AND provider='crypto' AND crypto_ticker IS NOT NULL AND created_at>=?", (cry_iso,)).fetchall()
            for o in pstk:
                try:
                    await finalize_paid_order(o, verified=await verify_payhero_transaction(o["payhero_reference"]))
                except Exception:
                    pass
            for co in pcry:
                try:
                    await verify_cryptapi_order_via_logs(co)
                except Exception:
                    pass
            n_iso, r_iso = utcnow().isoformat(), (utcnow() + timedelta(hours=12)).isoformat()
            with connect_db() as db:
                rems = db.execute("SELECT * FROM subscriptions WHERE status='ACTIVE' AND is_lifetime=0 AND reminded=0 AND expires_at>? AND expires_at<=?", (n_iso, r_iso)).fetchall()
                manual_expired = db.execute("SELECT * FROM subscriptions WHERE status='ACTIVE' AND is_lifetime=0 AND manual_grant=1 AND expires_at<=? AND (grace_until IS NULL OR grace_until='')", (n_iso,)).fetchall()
                exps = db.execute("SELECT * FROM subscriptions WHERE status='ACTIVE' AND is_lifetime=0 AND expires_at<=? AND (manual_grant=0 OR grace_until<=?)", (n_iso, n_iso)).fetchall()
            for r in rems:
                try:
                    await send_message(r["user_id"], f"⏳ Your {PROJECT_NAME} VIP expires soon. Use /start to renew.")
                    with connect_db() as db:
                        db.execute("UPDATE subscriptions SET reminded=1 WHERE user_id=? AND status='ACTIVE' AND reminded=0", (r["user_id"],))
                except Exception:
                    log.exception("VIP expiry reminder failed for user %s; it will retry", r["user_id"])
            for r in manual_expired:
                grace_until = (utcnow() + timedelta(hours=24)).isoformat()
                try:
                    await send_message(r["user_id"], f"⏰ <b>Your manual VIP membership has expired.</b>\n\nYou have 24 hours to renew your subscription. If you do not renew before the grace period ends, VIP channel access will be removed. Use /start to subscribe.")
                except Exception:
                    log.exception("Manual VIP expiry DM failed for user %s", r["user_id"])
                with connect_db() as db:
                    db.execute("UPDATE subscriptions SET grace_until=?,reminded=1 WHERE user_id=? AND status='ACTIVE' AND manual_grant=1 AND (grace_until IS NULL OR grace_until='')", (grace_until, r["user_id"]))
            vc = get_setting("vip_channel_id", VIP_CHANNEL_ID)
            for e in exps:
                try:
                    await telegram("banChatMember", {"chat_id": vc, "user_id": e["user_id"]})
                    await telegram("unbanChatMember", {"chat_id": vc, "user_id": e["user_id"], "only_if_banned": True})
                except Exception:
                    log.exception("Could not remove expired VIP user %s; expiry will retry", e["user_id"])
                    continue
                with connect_db() as db:
                    db.execute("UPDATE subscriptions SET status='EXPIRED' WHERE user_id=? AND status='ACTIVE' AND expires_at<=?", (e["user_id"], utcnow().isoformat()))
        except Exception:
            log.exception("Worker error")
        try:
            await asyncio.wait_for(telegram_queue_wakeup.wait(), timeout=120)
        except asyncio.TimeoutError:
            pass
        finally:
            telegram_queue_wakeup.clear()


async def dispatch_pending_fraud_alerts(limit=10):
    stale_claim = (utcnow() - timedelta(minutes=5)).isoformat()
    with connect_db() as db:
        rows = db.execute(
            "SELECT id,category,user_id,details,created_at FROM fraud_alerts "
            "WHERE status='OPEN' AND notified_at IS NULL "
            "AND (notification_claimed_at IS NULL OR notification_claimed_at<?) "
            "ORDER BY id LIMIT ?",
            (stale_claim, int(limit)),
        ).fetchall()
    for row in rows:
        claimed_at = utcnow().isoformat()
        with connect_db() as db:
            claimed = db.execute(
                "UPDATE fraud_alerts SET notification_claimed_at=? "
                "WHERE id=? AND status='OPEN' AND notified_at IS NULL "
                "AND (notification_claimed_at IS NULL OR notification_claimed_at<?)",
                (claimed_at, int(row["id"]), stale_claim),
            ).rowcount
        if not claimed:
            continue
        message = (
            "🛡️ <b>FRAUD / SAFETY REVIEW ALERT</b>\n"
            f"Category: <b>{html_escape(row['category'])}</b>\n"
            f"Account: <code>{html_escape(str(row['user_id'] or 'not linked'))}</code>\n"
            f"Details: {html_escape(row['details'])}\n"
            f"Recorded: <code>{html_escape(row['created_at'])}</code>\n\n"
            "This is an unverified signal for administrator review. "
            "No automatic accusation or restriction was applied."
        )
        try:
            await send_message(ADMIN_USER_ID, message, {
                "inline_keyboard": [[{
                    "text": "🔎 Review in Admin Panel",
                    "callback_data": "admin:fraud",
                    "style": "primary",
                }]],
            })
        except Exception:
            with connect_db() as db:
                db.execute(
                    "UPDATE fraud_alerts SET notification_claimed_at=NULL "
                    "WHERE id=? AND notified_at IS NULL",
                    (int(row["id"]),),
                )
            log.exception("Could not notify admin about fraud alert %s", row["id"])
            break
        with connect_db() as db:
            db.execute(
                "UPDATE fraud_alerts SET notified_at=?,notification_claimed_at=NULL "
                "WHERE id=? AND notified_at IS NULL",
                (utcnow().isoformat(), int(row["id"])),
            )


async def notify_admin_system_failure(component, details):
    last_sent = _worker_failure_notified_at.get(component, 0)
    if time.monotonic() - last_sent < 1800:
        return
    _worker_failure_notified_at[component] = time.monotonic()
    try:
        await send_message(
            ADMIN_USER_ID,
            "🚨 <b>CRITICAL SYSTEM ALERT</b>\n"
            f"Component: <b>{html_escape(component)}</b>\n"
            f"Details: <code>{html_escape(str(details)[:700])}</code>\n"
            "No member has been restricted automatically.",
        )
    except Exception:
        log.exception("Could not send critical system alert for %s", component)


async def database_backup_worker():
    interval = timedelta(hours=DB_BACKUP_INTERVAL_HOURS)
    retry_delay = 15 * 60
    while True:
        try:
            latest = await asyncio.to_thread(latest_database_backup, DB_BACKUP_DIR)
            if latest:
                latest_at = datetime.fromtimestamp(latest.stat().st_mtime, timezone.utc)
                if utcnow() - latest_at < interval:
                    _backup_health.update({
                        "state": "healthy",
                        "last_success": latest_at.isoformat(),
                        "last_error": None,
                    })
                    await asyncio.sleep(max(60, (interval - (utcnow() - latest_at)).total_seconds()))
                    continue

            _backup_health.update({"state": "running", "last_error": None})
            backup_path = await asyncio.to_thread(
                create_database_backup,
                connect_db,
                DB_BACKUP_DIR,
                USE_POSTGRES,
                DB_BACKUP_RETENTION_DAYS,
            )
            _backup_health.update({
                "state": "healthy",
                "last_success": utcnow().isoformat(),
                "last_error": None,
            })
            log.info("Database backup completed: %s", backup_path.name)
            await asyncio.sleep(interval.total_seconds())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _backup_health.update({"state": "failed", "last_error": str(exc)[:500]})
            log.exception("Automatic database backup failed")
            await notify_admin_system_failure("database backup", str(exc))
            await asyncio.sleep(retry_delay)


async def monitor_background_workers():
    while True:
        await asyncio.sleep(30)
        for name, factory in tuple(_worker_factories.items()):
            task = _worker_tasks.get(name)
            if task is None or not task.done():
                continue
            try:
                error = task.exception()
            except asyncio.CancelledError:
                error = "worker exited unexpectedly"
            detail = str(error) if error else "worker exited unexpectedly"
            log.error("Background worker %s stopped; restarting it: %s", name, detail)
            await notify_admin_system_failure(name, detail)
            _worker_tasks[name] = asyncio.create_task(factory(), name=name)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global http_client, _worker_tasks, _worker_factories
    check_settings()
    await asyncio.to_thread(init_db)
    await asyncio.to_thread(_load_fx_into_mem)
    http_client = httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=8.0), limits=httpx.Limits(max_connections=60, max_keepalive_connections=20))
    _worker_factories = {
        "telegram": background_worker,
        "reaction_activity": reaction_activity_worker,
        "reaction_keyboard_retry": reaction_keyboard_retry_worker,
        "vip_pass": flexible_vip_pass_worker,
        "vip_kickoff_reminders": vip_kickoff_reminder_worker,
        "database_backup": database_backup_worker,
    }
    _worker_tasks = {
        name: asyncio.create_task(factory(), name=name)
        for name, factory in _worker_factories.items()
    }
    monitor = asyncio.create_task(monitor_background_workers(), name="worker_monitor")
    try:
        yield
    finally:
        monitor.cancel()
        for task in _worker_tasks.values():
            task.cancel()
        for task in [monitor, *_worker_tasks.values()]:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("Background task failed during shutdown")
        _worker_tasks = {}
        _worker_factories = {}
        if http_client and not http_client.is_closed:
            await http_client.aclose()
        if _pg_pool:
            _pg_pool.closeall()


app = FastAPI(lifespan=lifespan)
cors = [o.strip() for o in CORS_ORIGINS_RAW.split(",") if o.strip()]
if PUBLIC_URL and PUBLIC_URL.rstrip("/") not in cors:
    cors.append(PUBLIC_URL.rstrip("/"))
app.add_middleware(CORSMiddleware, allow_origins=cors, allow_credentials=True, allow_methods=["*"], allow_headers=["*"])


@app.api_route("/", methods=["GET", "HEAD"])
async def home():
    return HTMLResponse(_pte_home_html())


@app.api_route("/health", methods=["GET", "HEAD"])
async def health():
    try:
        with connect_db() as db:
            db.execute("SELECT 1").fetchone()
        workers = {
            name: "running" if task and not task.done() else "stopped"
            for name, task in _worker_tasks.items()
        }
        backup = {
            "state": _backup_health["state"],
            "last_success": _backup_health["last_success"],
        }
        core_workers_healthy = bool(workers) and all(
            state == "running" for name, state in workers.items()
            if name != "database_backup"
        )
        healthy = core_workers_healthy and (
            workers.get("database_backup") == "running"
            and backup["state"] not in ("failed", "starting")
        )
        status = "healthy" if healthy else "degraded"
        result = {
            "status": status,
            "storage": "hosted-postgresql",
            "database": "connected",
            "workers": workers,
            "database_backup": backup,
            "payment_service": "configured" if (
                PAYHERO_AUTH_TOKEN or (PAYHERO_API_USERNAME and PAYHERO_API_PASSWORD)
            ) else "not_configured",
        }
        if not core_workers_healthy:
            raise HTTPException(status_code=503, detail=result)
        return result
    except HTTPException:
        raise
    except Exception:
        log.exception("Health check could not reach hosted PostgreSQL")
        asyncio.create_task(
            notify_admin_system_failure(
                "database", "The /health check could not connect to PostgreSQL."
            )
        )
        raise HTTPException(status_code=503, detail="Persistent database unavailable")


@app.get("/api/packages")
async def api_packages(scope: str = Query(default="LOCAL"), currency: str = Query(default="KES")):
    curr = currency.upper() if currency.upper() in CURRENCIES else "KES"
    if scope.upper() == "INTL":
        plans = get_all_intl_plans(only_active=True)
        dc = curr if curr != "KES" else "USD"
        return {"scope": "INTL", "currency": dc, "packages": [{**dict(p), "display_price": format_usd_price(p["price_usd"], dc)[0]} for p in plans]}
    with connect_db() as db:
        plans = db.execute("SELECT name,title,price,days,benefits,is_lifetime FROM plans ORDER BY price").fetchall()
    return {"scope": "LOCAL", "currency": curr, "packages": [{**dict(p), "display_price": format_converted_price(p["price"], curr)[0]} for p in plans]}


@app.get("/api/predictions")
async def api_predictions():
    with connect_db() as db:
        free = db.execute("SELECT id,tier,match_name,market,tip,odds,match_date,kickoff_time,result,competition,confidence,probability,analysis,reasoning,predicted_score FROM matches WHERE tier='FREE' AND publish_status='PUBLISHED' ORDER BY id DESC LIMIT 15").fetchall()
        won = db.execute("SELECT COUNT(*) AS n FROM matches WHERE result='WON'").fetchone()["n"]
        lost = db.execute("SELECT COUNT(*) AS n FROM matches WHERE result='LOST'").fetchone()["n"]
        void = db.execute("SELECT COUNT(*) AS n FROM matches WHERE result='VOID'").fetchone()["n"]
    dec = won + lost
    return {"win_rate": round(won / dec * 100, 1) if dec else None, "won": int(won or 0), "lost": int(lost or 0), "void": int(void or 0), "settled": int(dec or 0), "free_predictions": [dict(r) for r in free]}


@app.get("/api/fixtures")
async def api_fixtures():
    fixtures, error = await fetch_major_football_fixtures()
    return {"fixtures": fixtures, "source": "Flashscore public fixture feed", "error": error or None}


@app.get("/api/results")
async def api_results(limit: int = Query(default=30, ge=1, le=100)):
    with connect_db() as db:
        rows = db.execute("SELECT id,tier,match_name,market,tip,odds,match_date,kickoff_time,result FROM matches WHERE publish_status='PUBLISHED' AND result IN ('WON','LOST','VOID') ORDER BY match_date DESC,id DESC LIMIT ?", (limit,)).fetchall()
        stats = db.execute("SELECT SUM(CASE WHEN result='WON' THEN 1 ELSE 0 END) won,SUM(CASE WHEN result='LOST' THEN 1 ELSE 0 END) lost,SUM(CASE WHEN result='VOID' THEN 1 ELSE 0 END) void FROM matches WHERE publish_status='PUBLISHED' AND result IN ('WON','LOST','VOID')").fetchone()
    won, lost, void = int(stats['won'] or 0), int(stats['lost'] or 0), int(stats['void'] or 0)
    settled = won + lost + void
    decided = won + lost
    return {"results": [dict(x) for x in rows], "won": won, "lost": lost, "void": void, "settled": settled, "win_rate": round(won / decided * 100, 1) if decided else None}


_PUBLIC_PAGES = {
    "about": ("About PRIME TIPS EMPIRE", "PRIME TIPS EMPIRE provides football analysis and prediction content. Our goal is to present selections clearly, maintain transparent settled results and help members make informed decisions. Predictions are opinions based on available information, not guarantees."),
    "faq": ("Frequently asked questions", "How do I access VIP? Create an account, choose an available package and complete the M-Pesa payment flow. VIP access is activated only after the payment provider confirms the transaction. Can predictions guarantee a win? No. Football is uncertain and all predictions carry risk. How do I link Telegram? Sign in to your website account and use the Telegram linking option in your account dashboard."),
    "contact": ("Contact PRIME TIPS EMPIRE", "For account, payment or membership support, use the support options available through our Telegram community or contact the administrator. Include your payment reference when asking about a transaction. Never share your M-Pesa PIN or password."),
    "privacy": ("Privacy policy", "We process account details, email addresses, Telegram identifiers when linked, and payment references to operate membership services. Payment credentials and M-Pesa PINs are not requested by this website. Access to account and payment records is restricted to authorized operations. Contact the administrator for privacy requests."),
    "terms": ("Terms and conditions", "PRIME TIPS EMPIRE provides informational football analysis and predictions. We do not guarantee outcomes or profits. Membership grants access to the content described by the selected package for its valid duration. Payments are subject to provider confirmation. Users are responsible for complying with local laws and making their own decisions."),
    "responsible-gambling": ("Responsible gambling", "Betting involves financial risk and can become harmful. Never stake money you cannot afford to lose, do not chase losses, and take breaks. Predictions are not financial advice and are never guaranteed. If betting is causing harm, stop and seek support from a trusted person or an appropriate local service."),
}


@app.get("/fixtures", response_class=HTMLResponse)
async def fixtures_page():
    return HTMLResponse(_pte_simple_page("Football Fixtures", "See today's fixtures and match status from the connected public feed.", "fixtures"))


@app.get("/predictions", response_class=HTMLResponse)
async def predictions_page():
    return HTMLResponse(_pte_simple_page("Football Predictions", "Browse published free predictions. VIP selections remain protected behind account authentication.", "predictions"))


@app.get("/results", response_class=HTMLResponse)
async def results_page():
    return HTMLResponse(_pte_simple_page("Prediction Results", "Review settled predictions and transparent performance statistics.", "results"))


async def _pte_information_page_for(page_name: str):
    title, body = _PUBLIC_PAGES[page_name]
    return HTMLResponse(_pte_simple_page(title, body, "info"))


def _make_pte_information_endpoint(page_name: str):
    async def endpoint():
        return await _pte_information_page_for(page_name)
    return endpoint


for _page_name in _PUBLIC_PAGES:
    app.add_api_route("/" + _page_name, _make_pte_information_endpoint(_page_name), methods=["GET"], response_class=HTMLResponse)


def _pte_simple_page(title: str, description: str, page_type: str):
    content = """<div class='shell'><header class='nav'><a class='brand' href='/'>♛ PRIME TIPS EMPIRE</a><nav><a href='/fixtures'>Fixtures</a>　<a href='/predictions'>Predictions</a>　<a href='/results'>Results</a>　<a href='/account'>My Account</a></nav></header><section class='hero'><h1>""" + html_escape(title) + """</h1><p class='muted'>""" + html_escape(description) + """</p></section><div id='content' class='grid'>Loading…</div></div>"""
    css = """<style>*{box-sizing:border-box}body{margin:0;background:#070b16;color:#f4f7ff;font:15px system-ui}.shell{max-width:1100px;margin:auto;padding:22px}.nav{display:flex;justify-content:space-between;gap:15px;flex-wrap:wrap;padding:14px 0;border-bottom:1px solid #243653}.brand{color:#f4c451;font-weight:900;text-decoration:none}.nav a{color:#c6d3e6;text-decoration:none}.hero{padding:35px 0}.hero h1{font-size:clamp(32px,5vw,52px);margin:0 0 10px}.muted{color:#9aabc5;line-height:1.7}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px}.match,.card{padding:17px;border:1px solid #263956;border-radius:14px;background:#101a2d}.match b{font-size:17px}.tag{color:#f4c451}.stat{color:#8ff0b2}@media(max-width:600px){.shell{padding:16px}.nav{display:block}.nav nav{margin-top:12px}} </style>"""
    save_button = "<button onclick='savePick(" + "${Number(x.id)}" + ")'>☆ Save pick</button>" if page_type == "predictions" else ""
    script = """<script>const esc=s=>String(s??'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));const box=document.getElementById('content');const card=x=>`<article class='match'><div class='tag'>${esc(x.match_date||x.competition?.name||'')}</div><p><b>${esc(x.match_name||((x.homeTeam?.name||'')+' vs '+(x.awayTeam?.name||'')))}</b></p><p>${esc(x.market||x.status||'')} ${esc(x.tip||'')}　 Odds: ${esc(x.odds||'—')}</p><p class='muted'>${esc(x.kickoff_time||x.utcDate||'')}　<span class='stat'>${esc(x.result||'')}</span></p>""" + save_button + """</article>`;async function savePick(id){try{let r=await fetch('/api/web/favorites/'+id,{method:'POST'});let d=await r.json();if(!r.ok)throw Error(d.detail||'Sign in to save picks');alert(d.saved?'Pick saved to your account.':'Pick removed from your saved list.')}catch(e){alert(e.message)}}async function load(){try{let url='""" + ("/api/fixtures" if page_type == "fixtures" else "/api/results" if page_type == "results" else "/api/predictions") + """';let d=await fetch(url).then(r=>r.json());let rows=""" + ("d.fixtures||[]" if page_type == "fixtures" else "d.results||[]" if page_type == "results" else "d.free_predictions||[]") + """;box.innerHTML=rows.length?rows.map(card).join(''):'<div class="card">No verified records are available yet.</div>'}catch(e){box.textContent='Data is temporarily unavailable.'}}load();</script>"""
    return "<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>" + html_escape(title) + " | PRIME TIPS EMPIRE</title><meta name='description' content='" + html_escape(description) + "'>" + css + "</head><body>" + content + script + "</body></html>"


@app.get("/sitemap.xml")
async def pte_sitemap():
    urls = ["/", "/fixtures", "/predictions", "/results", "/account"] + ["/" + x for x in _PUBLIC_PAGES]
    base = (PUBLIC_URL or WEBSITE_URL_ENV).rstrip("/")
    xml = "<?xml version='1.0' encoding='UTF-8'?>" + "<urlset xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'>" + "".join("<url><loc>" + html_escape(base + u) + "</loc></url>" for u in urls) + "</urlset>"
    return PlainTextResponse(xml, media_type="application/xml")


@app.get("/robots.txt")
async def pte_robots():
    base = (PUBLIC_URL or WEBSITE_URL_ENV).rstrip("/")
    return PlainTextResponse("User-agent: *\nAllow: /\nDisallow: /admin\nSitemap: " + base + "/sitemap.xml\n")


@app.get("/app", response_class=HTMLResponse)
async def empire_portal():
    blink = "/account"
    opts = "".join(f'<option value="{c}">{c}</option>' for c in CURRENCIES)
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{PROJECT_NAME}</title><style>body{{margin:0;font-family:system-ui,sans-serif;background:#06070d;color:#f8fafc;padding:16px}}.hero{{background:#1e1b4b;border:1px solid #f59e0b;border-radius:16px;padding:18px}}.card{{background:#0d142b;border:1px solid #1e293b;border-radius:12px;padding:12px;margin-top:10px}}select{{width:100%;margin-top:8px;padding:9px;border-radius:8px;background:#0f172a;color:#fff;border:1px solid #334155}}.btn{{display:block;text-align:center;margin-top:14px;padding:12px;border-radius:10px;background:#7c3aed;color:#fff;font-weight:700;text-decoration:none}}</style></head><body><div class="hero"><h2>👑 {PROJECT_NAME}</h2><select id="sc" onchange="ld()"><option value="LOCAL">🇰🇪 East Africa Local (KES)</option><option value="INTL">🌍 International ($ USD / Crypto)</option></select><select id="cu" onchange="ld()">{opts}</select></div><div id="bd" class="card">Loading...</div><a class="btn" href="{blink}">⚡ Get VIP Access on Website</a><script>const esc=s=>String(s??'').replace(/[&<>"']/g,m=>({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[m]));function ld(){{const s=document.getElementById('sc').value,c=document.getElementById('cu').value;Promise.all([fetch('/api/predictions').then(r=>r.json()),fetch('/api/packages?scope='+s+'&currency='+c).then(r=>r.json())]).then(([p,k])=>{{let wr=p.win_rate==null?'Tracking':`${{esc(p.win_rate)}}%`;let h=`<b>Win Rate:</b> ${{wr}}<h3>⚽ Free Picks</h3>`;p.free_predictions.forEach(m=>{{h+=`<div class="card"><b>${{esc(m.match_name)}}</b><br>${{esc(m.tip)}} (${{esc(m.odds)}}) • ${{esc(m.result)}}</div>`;}});h+=`<h3>👑 VIP (${{esc(k.scope)}})</h3>`;k.packages.forEach(x=>{{h+=`<div class="card"><b>${{esc(x.title)}}</b> — ${{esc(x.display_price)}}<br><small>${{esc(x.benefits)}}</small></div>`;}});document.getElementById('bd').innerHTML=h;}}).catch(e=>{{document.getElementById('bd').textContent='Unable to load data right now. Please refresh in a moment.';console.error('Portal loading failed',e);}});}}ld();</script></body></html>"""




# ---------------------------------------------------------------------------
# Independent website accounts and VIP checkout (no Telegram requirement).
# Passwords use PBKDF2-HMAC-SHA256; sessions are signed, HttpOnly cookies.
# ---------------------------------------------------------------------------
WEB_SESSION_COOKIE = "pte_web_session"
WEB_SESSION_TTL = 30 * 24 * 60 * 60


def _web_key():
    secret = env_str("WEB_SESSION_SECRET") or WEBHOOK_SECRET
    return hashlib.sha256((secret + "|PRIME_TIPS_EMPIRE_WEB").encode()).digest() if secret else None


def _web_hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 310000)
    return "pbkdf2_sha256$310000$" + base64.urlsafe_b64encode(salt).decode() + "$" + base64.urlsafe_b64encode(digest).decode()


def _web_check_password(password, stored):
    try:
        algo, rounds, salt, expected = stored.split("$", 3)
        if algo != "pbkdf2_sha256": return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.urlsafe_b64decode(salt), int(rounds))
        return secrets.compare_digest(base64.urlsafe_b64encode(actual).decode(), expected)
    except Exception:
        return False


def _web_make_session(user_id):
    key = _web_key()
    if not key: return None
    issued = str(int(time.time()))
    body = f"{int(user_id)}.{issued}"
    sig = hmac.new(key, body.encode(), hashlib.sha256).hexdigest()
    return body + "." + sig


def _firebase_bearer_user(request):
    """Verify a Firebase ID token using Google's public signing certificates.

    This deliberately avoids Firebase Admin service-account credentials. Google
    validates the signature, issuer, audience and expiry; token revocation is not
    checked because that requires the Firebase Admin service.
    """
    header = request.headers.get("Authorization", "")
    if not header.lower().startswith("bearer "):
        return None
    token = header.split(" ", 1)[1].strip()
    if not token:
        return None
    try:
        try:
            from google.auth.transport.requests import Request as GoogleAuthRequest
            from google.oauth2 import id_token as google_id_token
        except ImportError as exc:
            log.exception("Firebase verification dependency is missing. Install google-auth[requests] in the Render service environment.")
            raise HTTPException(503, "Firebase sign-in verification is not installed on the payment server. Please contact the administrator.") from exc
        claims = google_id_token.verify_firebase_token(
            token,
            GoogleAuthRequest(),
            audience=FIREBASE_PROJECT_ID,
        )
        firebase_uid = str(claims.get("sub") or claims.get("user_id") or claims.get("uid") or "").strip()
        email = str(claims.get("email") or "").strip().lower()
        if not firebase_uid or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
            raise HTTPException(401, "Your Firebase account must have a valid email address.")
        with connect_db() as db:
            user = db.execute("SELECT id,email,firebase_uid FROM web_users WHERE firebase_uid=?", (firebase_uid,)).fetchone()
            if user:
                if user["email"].lower() != email:
                    raise HTTPException(409, "Your Firebase email changed. Contact support to safely update your account.")
                return user
            existing = db.execute("SELECT id,email,firebase_uid FROM web_users WHERE email=?", (email,)).fetchone()
            if existing:
                # A verified Firebase identity with the same unique email may be a
                # replacement UID (for example, the Firebase user was recreated).
                # Keep the existing web_users row so VIP entitlements, orders,
                # Telegram linkage and history remain attached to the same account.
                verified_identity = bool(claims.get("email_verified"))
                if not verified_identity:
                    custom_verified = db.execute(
                        "SELECT email FROM web_email_verified_users WHERE firebase_uid=?",
                        (firebase_uid,),
                    ).fetchone()
                    verified_identity = bool(
                        custom_verified and str(custom_verified["email"]).strip().lower() == email
                    )
                if not verified_identity:
                    raise HTTPException(403, "Verify your email before linking this account.")
                if existing["firebase_uid"] != firebase_uid:
                    db.execute(
                        "UPDATE web_users SET firebase_uid=? WHERE id=? AND email=?",
                        (firebase_uid, existing["id"], email),
                    )
                    log.info("Re-linked verified Firebase identity to existing website account %s", existing["id"])
                return db.execute("SELECT id,email,firebase_uid FROM web_users WHERE id=?", (existing["id"],)).fetchone()
            random_password = secrets.token_urlsafe(48)
            password_hash = _web_hash_password(random_password)
            uid = insert_returning_id(
                db,
                "INSERT INTO web_users(email,password_hash,created_at,firebase_uid) VALUES(?,?,?,?)",
                (email, password_hash, utcnow().isoformat(), firebase_uid),
            )
            return db.execute("SELECT id,email,firebase_uid FROM web_users WHERE id=?", (uid,)).fetchone()
    except HTTPException:
        raise
    except Exception as exc:
        log.exception("Firebase ID token verification failed (%s): %s", type(exc).__name__, exc)
        raise HTTPException(401, "Your Firebase sign-in token could not be verified. Please sign out, sign in again, and retry.")


def _pte_email_code_hash(uid, email, code):
    pepper = env_str("WEB_SESSION_SECRET") or WEBHOOK_SECRET
    if not pepper:
        raise HTTPException(503, "Email verification security is not configured. Please contact the administrator.")
    return hmac.new(pepper.encode(), f"{uid}:{email}:{code}".encode(), hashlib.sha256).hexdigest()


def _pte_email_verification_claims(request):
    header = request.headers.get("Authorization", "")
    if not header.lower().startswith("bearer "):
        raise HTTPException(401, "Please sign in to verify your email.")
    token = header.split(" ", 1)[1].strip()
    try:
        from google.auth.transport.requests import Request as GoogleAuthRequest
        from google.oauth2 import id_token as google_id_token
        claims = google_id_token.verify_firebase_token(token, GoogleAuthRequest(), audience=FIREBASE_PROJECT_ID)
        uid = str(claims.get("sub") or claims.get("user_id") or claims.get("uid") or "").strip()
        email = str(claims.get("email") or "").strip().lower()
        if not uid or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
            raise HTTPException(401, "Your signed-in account does not have a valid email address.")
        return uid, email, claims
    except HTTPException:
        raise
    except ImportError as exc:
        raise HTTPException(503, "Firebase verification dependency is missing on the payment server.") from exc
    except Exception as exc:
        log.exception("Email verification token check failed: %s", exc)
        raise HTTPException(401, "Your sign-in session expired. Please sign in again.")


@app.get("/api/auth/email/status")
async def pte_email_verification_status(request: Request):
    uid, email, claims = _pte_email_verification_claims(request)
    if claims.get("email_verified"):
        return {"ok": True, "verified": True}
    with connect_db() as db:
        row = db.execute("SELECT email FROM web_email_verified_users WHERE firebase_uid=?", (uid,)).fetchone()
    verified = bool(row and row["email"].lower() == email)
    return {"ok": True, "verified": verified}


@app.post("/api/auth/email/send-code")
async def pte_send_email_verification_code(request: Request):
    uid, email, claims = _pte_email_verification_claims(request)
    if claims.get("email_verified"):
        return {"ok": True, "already_verified": True}
    if not RESEND_API_KEY or not RESEND_FROM_EMAIL:
        raise HTTPException(503, "Email verification is not configured yet. Please contact the administrator.")
    now = utcnow()
    with connect_db() as db:
        previous = db.execute("SELECT created_at FROM web_email_verification_codes WHERE firebase_uid=?", (uid,)).fetchone()
        if previous:
            try:
                if (now - datetime.fromisoformat(previous["created_at"])).total_seconds() < 60:
                    raise HTTPException(429, "Please wait one minute before requesting another code.")
            except ValueError:
                pass
    code = f"{secrets.randbelow(1000000):06d}"
    digest = _pte_email_code_hash(uid, email, code)
    expires = (now + timedelta(minutes=10)).isoformat()
    with connect_db() as db:
        db.execute("INSERT INTO web_email_verification_codes(firebase_uid,email,code_hash,expires_at,created_at,attempts) VALUES(?,?,?,?,?,0) ON CONFLICT(firebase_uid) DO UPDATE SET email=excluded.email,code_hash=excluded.code_hash,expires_at=excluded.expires_at,created_at=excluded.created_at,attempts=0", (uid, email, digest, expires, now.isoformat()))
    payload = {
        "from": RESEND_FROM_EMAIL,
        "to": [email],
        "subject": "Your PRIME TIPS EMPIRE verification code",
        "html": f"<div style='font-family:Arial,sans-serif;max-width:520px;margin:auto;padding:24px;color:#172033'><h2>PRIME TIPS EMPIRE</h2><p>Use this code to verify your email address:</p><div style='font-size:32px;font-weight:700;letter-spacing:8px;padding:18px;background:#f2f5fa;border-radius:10px;text-align:center'>{code}</div><p>This code expires in 10 minutes. Do not share it with anyone.</p><p>If you did not create this account, you can ignore this email.</p></div>"
    }
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post("https://api.resend.com/emails", headers={"Authorization": f"Bearer {RESEND_API_KEY}", "Content-Type": "application/json"}, json=payload)
        if response.status_code >= 300:
            log.error("Resend email send failed (%s): %s", response.status_code, response.text[:500])
            raise HTTPException(502, "We could not send your verification code. Please try again shortly.")
    except HTTPException:
        raise
    except Exception:
        log.exception("Resend email delivery failed")
        raise HTTPException(502, "Email delivery is temporarily unavailable. Please try again.")
    return {"ok": True, "message": "A six-digit verification code has been sent to your email.", "expires_in": 600}


@app.post("/api/auth/email/verify-code")
async def pte_verify_email_code(request: Request):
    uid, email, claims = _pte_email_verification_claims(request)
    if claims.get("email_verified"):
        return {"ok": True, "verified": True}
    body = await request.json()
    code = str(body.get("code") or "").strip()
    if not re.fullmatch(r"\d{6}", code):
        raise HTTPException(400, "Enter the six-digit code sent to your email.")
    with connect_db() as db:
        row = db.execute("SELECT email,code_hash,expires_at,attempts FROM web_email_verification_codes WHERE firebase_uid=?", (uid,)).fetchone()
        if not row or row["email"].lower() != email:
            raise HTTPException(400, "No active verification code was found. Request a new code.")
        if int(row["attempts"] or 0) >= 5:
            db.execute("DELETE FROM web_email_verification_codes WHERE firebase_uid=?", (uid,))
            raise HTTPException(429, "Too many incorrect attempts. Request a new code.")
        try:
            expired = datetime.fromisoformat(row["expires_at"]) <= utcnow()
        except Exception:
            expired = True
        if expired:
            db.execute("DELETE FROM web_email_verification_codes WHERE firebase_uid=?", (uid,))
            raise HTTPException(400, "Your code has expired. Request a new one.")
        expected = _pte_email_code_hash(uid, email, code)
        if not secrets.compare_digest(expected, row["code_hash"]):
            db.execute("UPDATE web_email_verification_codes SET attempts=attempts+1 WHERE firebase_uid=?", (uid,))
            raise HTTPException(400, "That code is incorrect. Please try again.")
    with connect_db() as db:
        db.execute("INSERT INTO web_email_verified_users(firebase_uid,email,verified_at) VALUES(?,?,?) ON CONFLICT(firebase_uid) DO UPDATE SET email=excluded.email,verified_at=excluded.verified_at", (uid, email, utcnow().isoformat()))
        db.execute("DELETE FROM web_email_verification_codes WHERE firebase_uid=?", (uid,))
    return {"ok": True, "verified": True, "message": "Email verified successfully. You can now access your account."}


def _web_user(request):
    # Firebase bearer authentication is preferred for the main single-page website.
    if request.headers.get("Authorization", "").lower().startswith("bearer "):
        return _firebase_bearer_user(request)
    token = request.cookies.get(WEB_SESSION_COOKIE, "")
    key = _web_key()
    try:
        uid, issued, sig = token.split(".", 2)
        body = f"{uid}.{issued}"
        expected = hmac.new(key, body.encode(), hashlib.sha256).hexdigest()
        if not key or not uid.isdigit() or not issued.isdigit() or int(time.time())-int(issued) > WEB_SESSION_TTL or int(time.time()) < int(issued) or not secrets.compare_digest(sig, expected):
            return None
        with connect_db() as db:
            return db.execute("SELECT id,email,firebase_uid FROM web_users WHERE id=?", (int(uid),)).fetchone()
    except Exception:
        return None


def _pte_home_html():
    return r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#070b16"><meta name="description" content="PRIME TIPS EMPIRE — football predictions, match analysis, fixtures, results and VIP membership."><meta property="og:title" content="PRIME TIPS EMPIRE | Football Intelligence"><meta property="og:description" content="Football predictions, match insights and transparent results."><title>PRIME TIPS EMPIRE | Football Intelligence</title><style>
:root{--bg:#070b16;--panel:#101a2d;--panel2:#0b1426;--line:#243653;--muted:#91a2bd;--white:#f4f7ff;--gold:#f4c451;--blue:#3b82f6;--green:#22c55e}*{box-sizing:border-box}html{scroll-behavior:smooth}body{margin:0;background:radial-gradient(ellipse at 70% -10%,#172b50 0,transparent 38%),var(--bg);color:var(--white);font:15px Inter,ui-sans-serif,system-ui,Arial}.shell{max-width:1200px;margin:auto;padding:0 22px}.top{position:sticky;top:0;z-index:10;background:#070b16eF;backdrop-filter:blur(16px);border-bottom:1px solid #23324a}.nav{min-height:76px;display:flex;align-items:center;justify-content:space-between;gap:20px}.brand{display:flex;align-items:center;gap:10px;font-weight:950;letter-spacing:.4px}.crest{display:grid;place-items:center;width:39px;height:39px;border-radius:12px;background:linear-gradient(145deg,#f6d36e,#b9821d);color:#111827;font-size:21px}.brand small{display:block;color:#91a2bd;font-size:10px;letter-spacing:2px;margin-top:2px}.links{display:flex;align-items:center;gap:20px}.links a,.foot a{color:#b9c5d9;text-decoration:none;font-weight:650}.links a:hover,.foot a:hover{color:var(--gold)}.actions{display:flex;gap:9px}.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;padding:11px 16px;border-radius:10px;background:linear-gradient(135deg,#f4d16d,#c68b25);color:#101827;text-decoration:none;font-weight:850;border:1px solid #f4d16d;cursor:pointer}.btn.ghost{background:#111d31;color:#e7edf8;border-color:#344765}.hero{padding:66px 0 48px;display:grid;grid-template-columns:1.15fr .85fr;gap:30px;align-items:center}.eyebrow{display:inline-flex;align-items:center;gap:8px;border:1px solid #38506f;border-radius:99px;padding:7px 11px;color:#cbd8eb;background:#0c172a;font-size:12px;font-weight:800;letter-spacing:1px}.dot{width:7px;height:7px;background:#36d17a;border-radius:50%;box-shadow:0 0 12px #36d17a}.hero h1{font-size:clamp(39px,6vw,70px);line-height:1.02;letter-spacing:-2.6px;margin:20px 0}.gold{color:var(--gold)}.lead{max-width:650px;color:#a9b8ce;font-size:17px;line-height:1.75}.heroBtns{display:flex;gap:12px;flex-wrap:wrap;margin-top:26px}.heroPanel{border:1px solid #344968;border-radius:22px;padding:22px;background:linear-gradient(145deg,#15233a,#0b1425);box-shadow:0 25px 70px #0007}.panelHead{display:flex;justify-content:space-between;align-items:center;color:#aebdd2;font-size:12px;font-weight:800;letter-spacing:1px}.live{color:#6ee7a0}.featured{margin-top:18px;padding:18px;border-radius:15px;background:linear-gradient(130deg,#1d3150,#101b30);border:1px solid #3b5273}.teams{display:flex;justify-content:space-between;align-items:center;text-align:center;gap:12px;font-size:14px;font-weight:850}.team{flex:1}.vs{color:#8fa2be;font-size:11px}.pick{display:flex;justify-content:space-between;gap:12px;margin-top:17px;padding-top:14px;border-top:1px solid #ffffff1c}.pick b{color:var(--gold)}.statbar{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin:8px 0 48px}.stat{padding:17px;border:1px solid var(--line);background:#0c1628;border-radius:14px}.stat strong{display:block;font-size:25px}.stat span{color:var(--muted);font-size:12px}.section{padding:28px 0 38px}.sectionHead{display:flex;justify-content:space-between;align-items:end;gap:15px;margin-bottom:18px}.sectionHead h2{font-size:27px;margin:0 0 6px}.sectionHead p{margin:0;color:var(--muted)}.more{color:var(--gold);text-decoration:none;font-weight:800}.grid{display:grid;grid-template-columns:repeat(3,1fr);gap:14px}.card{background:linear-gradient(150deg,#111e33,#0c1526);border:1px solid var(--line);border-radius:16px;padding:18px}.card h3{margin:0 0 8px}.muted{color:var(--muted);line-height:1.6}.match{background:#0b1527;border:1px solid #243653;border-radius:13px;padding:15px;margin:10px 0}.matchTop{display:flex;justify-content:space-between;gap:10px;color:#91a2bd;font-size:11px;text-transform:uppercase;letter-spacing:.7px}.matchName{font-size:16px;font-weight:850;margin:10px 0}.matchMeta{display:flex;gap:14px;flex-wrap:wrap;color:#aebdd2;font-size:13px}.tag{display:inline-block;padding:5px 8px;border-radius:7px;background:#1c304c;color:#bcd4f6;font-size:11px;font-weight:800}.tag.green{background:#103522;color:#8af0b3}.tag.goldTag{background:#3a2c12;color:#f6d477}.empty{border:1px dashed #344765;padding:24px;text-align:center;border-radius:14px;color:var(--muted)}.split{display:grid;grid-template-columns:1fr 1fr;gap:16px}.vip{background:linear-gradient(130deg,#152b48,#121b31 60%,#302411);border:1px solid #8d6b2c}.plan{display:flex;justify-content:space-between;gap:12px;align-items:center;padding:13px 0;border-bottom:1px solid #ffffff18}.plan:last-child{border:0}.plan strong{font-size:18px}.leagueList{display:flex;flex-wrap:wrap;gap:9px}.league{border:1px solid #2b3d5b;background:#0e192c;color:#c5d1e3;border-radius:9px;padding:10px 13px;font-weight:700}.cta{padding:30px;border-radius:20px;border:1px solid #536d8e;background:linear-gradient(120deg,#122746,#142039 60%,#322613);display:flex;align-items:center;justify-content:space-between;gap:20px}.cta h2{margin:0 0 8px}.foot{margin-top:42px;border-top:1px solid #23324a;padding:30px 0 40px;color:var(--muted)}.footgrid{display:grid;grid-template-columns:2fr 1fr 1fr;gap:20px}.footlinks{display:grid;gap:10px}.tiny{font-size:12px;color:#8293ad;line-height:1.7}.mobileMenu{display:none}@media(max-width:850px){.hero{grid-template-columns:1fr;padding-top:42px}.heroPanel{max-width:600px}.links{display:none}.grid{grid-template-columns:repeat(2,1fr)}.statbar{grid-template-columns:repeat(2,1fr)}}@media(max-width:560px){.shell{padding:0 15px}.nav{min-height:66px}.brand{font-size:13px}.actions .ghost{display:none}.hero h1{letter-spacing:-1.5px}.lead{font-size:15px}.grid,.split,.footgrid{grid-template-columns:1fr}.stat strong{font-size:22px}.sectionHead{align-items:start;flex-direction:column}.cta{align-items:start;flex-direction:column}.heroPanel{padding:16px}}
</style></head><body><header class="top"><div class="shell nav"><a href="/" class="brand" style="color:inherit;text-decoration:none"><span class="crest">♛</span><span>PRIME TIPS EMPIRE<small>FOOTBALL INTELLIGENCE</small></span></a><nav class="links"><a href="/fixtures">Fixtures</a><a href="/predictions">Predictions</a><a href="/results">Results</a><a href="/account">VIP Membership</a></nav><div class="actions"><a class="btn ghost" href="/account">Sign in</a><a class="btn" href="/account#register">Join VIP <span>↗</span></a></div></div></header>
<main class="shell"><section class="hero"><div><div class="eyebrow"><i class="dot"></i> ANALYSIS. DISCIPLINE. TRANSPARENCY.</div><h1>Read the game.<br><span class="gold">Back your insight.</span></h1><p class="lead">Football predictions, match insights and results in one place. Explore our free selections, follow upcoming fixtures and unlock premium analysis with PRIME TIPS EMPIRE.</p><div class="heroBtns"><a class="btn" href="/predictions">Explore Predictions →</a><a class="btn ghost" href="/account#register">Create Account</a></div><p class="tiny">No guaranteed outcomes. Every prediction carries risk.</p></div><aside class="heroPanel"><div class="panelHead"><span>FEATURED MATCH CENTRE</span><span class="live">● TODAY</span></div><div class="featured"><div class="matchTop"><span>FOOTBALL • MATCHDAY</span><span class="tag">MATCH CENTRE</span></div><div class="teams" style="margin:25px 0"><div class="team"><div style="font-size:27px">⚽</div><div id="featureHome">Home Team</div></div><div class="vs">VS</div><div class="team"><div style="font-size:27px">⚽</div><div id="featureAway">Away Team</div></div></div><div class="pick"><span>Upcoming fixtures</span><b id="featureKickoff">Live data loading…</b></div></div><div class="plan"><span>Free football insights</span><span class="tag green">OPEN</span></div><div class="plan"><span>Premium member analysis</span><span class="tag goldTag">VIP</span></div><p class="tiny">Fixture availability depends on the live data feed.</p></aside></section>
<section class="statbar"><div class="stat"><strong id="statRate">—</strong><span>Settled prediction win rate</span></div><div class="stat"><strong id="statWon">—</strong><span>Winning predictions</span></div><div class="stat"><strong id="statSettled">—</strong><span>Settled predictions</span></div><div class="stat"><strong>24/7</strong><span>Account access</span></div></section>
<section class="section"><div class="sectionHead"><div><h2>Today’s free predictions</h2><p>Published selections from the PRIME TIPS EMPIRE team.</p></div><a class="more" href="/predictions">All predictions →</a></div><div id="freePicks"><div class="empty">Loading published predictions…</div></div></section>
<section class="section"><div class="sectionHead"><div><h2>Football match centre</h2><p>Fixtures and match status from the available live feed.</p></div><a class="more" href="/fixtures">View fixtures →</a></div><div id="fixtureList"><div class="empty">Loading today’s fixtures…</div></div></section>
<section class="section"><div class="sectionHead"><div><h2>Explore prediction markets</h2><p>Different ways to assess a football match.</p></div></div><div class="grid"><article class="card"><h3>⚖️ 1X2 & Double Chance</h3><p class="muted">Home win, draw, away win and double-chance selections.</p></article><article class="card"><h3>🥅 Goals Markets</h3><p class="muted">Over/Under goals and Both Teams to Score selections.</p></article><article class="card"><h3>🎯 Correct Score</h3><p class="muted">Scoreline analysis with a clear risk warning.</p></article></div></section>
<section class="section split"><article class="card vip"><span class="tag goldTag">PREMIUM ACCESS</span><h2 style="margin-top:14px">Step into the VIP room.</h2><p class="muted">Get access to premium predictions through your account. Link your Telegram account to share eligible membership access between both platforms.</p><a class="btn" href="/account#register">Join VIP Membership →</a></article><article class="card"><h2 style="margin-top:0">Recent results</h2><p class="muted">Track settled predictions transparently. Only settled wins and losses are used in win-rate calculations.</p><div id="recentResults"><div class="empty">Loading results…</div></div><a class="more" href="/results">Full results archive →</a></article></section>
<section class="section"><div class="sectionHead"><div><h2>Featured competitions</h2><p>Coverage focus across major global and African football.</p></div></div><div class="leagueList"><span class="league">Premier League</span><span class="league">Championship</span><span class="league">La Liga</span><span class="league">Serie A</span><span class="league">Bundesliga</span><span class="league">Ligue 1</span><span class="league">UEFA Champions League</span><span class="league">Europa League</span><span class="league">African competitions</span><span class="league">International football</span></div></section>
<section class="section"><div class="cta"><div><h2>Make your next move count.</h2><p class="muted" style="margin:0">Create your account, explore the predictions and manage your membership in one place.</p></div><a class="btn" href="/account#register">Create Free Account →</a></div></section></main>
<footer class="foot"><div class="shell footgrid"><div><div class="brand"><span class="crest">♛</span><span>PRIME TIPS EMPIRE<small>FOOTBALL INTELLIGENCE</small></span></div><p class="tiny">Independent football analysis and prediction content. We do not guarantee betting outcomes. Please make informed decisions and gamble responsibly.</p></div><div class="footlinks"><b>Explore</b><a href="/fixtures">Fixtures</a><a href="/predictions">Predictions</a><a href="/results">Results</a><a href="/account">VIP Membership</a></div><div class="footlinks"><b>Information</b><a href="/about">About us</a><a href="/faq">FAQ</a><a href="/contact">Contact</a><a href="/responsible-gambling">Responsible gambling</a><a href="/privacy">Privacy policy</a><a href="/terms">Terms</a></div></div><div class="shell tiny" style="margin-top:22px">© <span id="year"></span> PRIME TIPS EMPIRE. All rights reserved.</div></footer>
<script>
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));const api=async u=>{const r=await fetch(u);if(!r.ok)throw Error('Request failed');return r.json()};function matchCard(x){return `<article class="match"><div class="matchTop"><span>${esc(x.match_date||'')}</span><span class="tag ${String(x.result).toUpperCase()==='WON'?'green':''}">${esc(x.result||'PENDING')}</span></div><div class="matchName">${esc(x.match_name)}</div><div class="matchMeta"><span>${esc(x.market||'1X2')}: <b>${esc(x.tip||'')}</b></span><span>Odds <b>${esc(x.odds||'—')}</b></span><span>${esc(x.kickoff_time||'')}</span></div></article>`}async function loadHome(){document.getElementById('year').textContent=new Date().getFullYear();try{const p=await api('/api/predictions');const total=(p.won||0)+(p.lost||0);document.getElementById('statRate').textContent=p.win_rate==null?'—':p.win_rate+'%';document.getElementById('statWon').textContent=p.won??'—';document.getElementById('statSettled').textContent=total;document.getElementById('freePicks').innerHTML=p.free_predictions.length?p.free_predictions.slice(0,6).map(matchCard).join(''):'<div class="empty">No free predictions have been published yet. Please check again later.</div>';}catch(e){document.getElementById('freePicks').innerHTML='<div class="empty">Predictions are temporarily unavailable.</div>'}try{const f=await api('/api/fixtures');const rows=f.fixtures||[];document.getElementById('fixtureList').innerHTML=rows.length?rows.slice(0,4).map(x=>`<article class="match"><div class="matchTop"><span>${esc(x.competition?.name||'Football')}</span><span class="tag">${esc(x.status||'SCHEDULED')}</span></div><div class="matchName">${esc(x.homeTeam?.name)} <span style="color:#8ea2bf">vs</span> ${esc(x.awayTeam?.name)}</div><div class="matchMeta"><span>${new Date(x.utcDate).toLocaleString()}</span><span>${x.score?.fullTime?.home??'—'} : ${x.score?.fullTime?.away??'—'}</span></div></article>`).join(''):'<div class="empty">No verified fixtures are available from the current feed.</div>';if(rows[0]){document.getElementById('featureHome').textContent=rows[0].homeTeam?.name||'Home';document.getElementById('featureAway').textContent=rows[0].awayTeam?.name||'Away';document.getElementById('featureKickoff').textContent=new Date(rows[0].utcDate).toLocaleString()}}catch(e){document.getElementById('fixtureList').innerHTML='<div class="empty">The live fixture feed is unavailable. We will not display invented fixtures.</div>'}try{const r=await api('/api/results');document.getElementById('recentResults').innerHTML=r.results.length?r.results.slice(0,3).map(matchCard).join(''):'<div class="empty">No settled results yet.</div>'}catch(e){document.getElementById('recentResults').innerHTML='<div class="empty">Results temporarily unavailable.</div>'}}loadHome();
</script></body></html>''' 


@app.get("/account", response_class=HTMLResponse)
async def web_account_page():
    return HTMLResponse(r'''<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Account · PRIME TIPS EMPIRE</title><style>*{box-sizing:border-box}body{margin:0;background:#070b16;color:#eef2ff;font:15px system-ui;padding:18px}.wrap{max-width:760px;margin:24px auto}.panel{background:#101a2d;border:1px solid #2a3b59;border-radius:16px;padding:20px;margin:14px 0}h1,.gold{color:#fbbf24}input,select{width:100%;padding:13px;margin:7px 0 13px;border:1px solid #34445f;border-radius:9px;background:#080f20;color:white}button,a.btn{padding:12px 16px;border:0;border-radius:9px;background:#eab308;color:#111827;font-weight:800;cursor:pointer;text-decoration:none}.muted{color:#9aabc5}.tabs{display:flex;gap:10px;flex-wrap:wrap}.hidden{display:none}.plan{padding:13px;border:1px solid #354563;border-radius:10px;margin:9px 0}.status{padding:12px;border-radius:9px;background:#0b2630;color:#a7f3d0;white-space:pre-wrap}</style></head><body><main class="wrap"><a class="btn" href="/">← Home</a><h1>👑 PRIME TIPS EMPIRE</h1><p class="muted">Create an account or sign in using email and password. No Telegram account or SMS verification is required.</p><section id="auth" class="panel"><div class="tabs"><button onclick="tab('register')">Create account</button><button onclick="tab('login')">Sign in</button></div><form id="register" onsubmit="registerUser(event)"><h2>Create your account</h2><label>Email</label><input id="re" type="email" autocomplete="email" required><label>Password (at least 10 characters)</label><input id="rp" type="password" minlength="10" autocomplete="new-password" required><button>Create account</button></form><form id="login" class="hidden" onsubmit="loginUser(event)"><h2>Welcome back</h2><label>Email</label><input id="le" type="email" autocomplete="email" required><label>Password</label><input id="lp" type="password" autocomplete="current-password" required><button>Sign in</button></form><p id="msg" class="muted"></p></section><section id="dash" class="panel hidden"><h2>Your account</h2><div id="profile"></div><section class="plan"><h3>Saved free predictions</h3><div id="savedPicks" class="muted">Loading saved picks…</div></section><section class="plan"><h3>Payment history</h3><div id="paymentHistory" class="muted">Loading transactions…</div></section><section class="plan"><h3>Change password</h3><form id="passwordForm" onsubmit="changePassword(event)"><label>Current password</label><input id="currentPassword" type="password" autocomplete="current-password" required><label>New password (at least 10 characters)</label><input id="newPassword" type="password" minlength="10" autocomplete="new-password" required><button type="submit">Update password</button><p id="passwordMessage" class="muted"></p></form></section><section class="plan"><h3>Connect your Telegram account</h3><p class="muted">Link once to share VIP membership and account access between this website and the Telegram bot.</p><button type="button" onclick="makeTelegramLink()">Generate Telegram link code</button><p id="linkmsg" class="muted"></p></section><button onclick="logoutUser()">Sign out</button><h2>Choose VIP package</h2><div id="plans">Loading packages…</div><form id="checkout" onsubmit="checkoutUser(event)"><label>Selected package</label><select id="plan" required></select><label>M-Pesa phone number</label><input id="phone" placeholder="07XXXXXXXX or 2547XXXXXXXX" required><button>Pay with M-Pesa</button></form><p class="muted">An M-Pesa STK prompt will be sent to your phone. Approve it using your M-Pesa PIN. Your website VIP access activates after PayHero confirms payment.</p><div id="paymsg" class="status hidden"></div></section></main><script>const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));function tab(t){document.getElementById('register').classList.toggle('hidden',t!=='register');document.getElementById('login').classList.toggle('hidden',t!=='login');document.getElementById('msg').textContent=''}async function api(url,body){let r=await fetch(url,{method:body?'POST':'GET',headers:body?{'Content-Type':'application/json'}:{},body:body?JSON.stringify(body):undefined});let d=await r.json();if(!r.ok)throw Error(d.detail||'Request failed');return d}async function registerUser(e){e.preventDefault();try{await api('/api/web/register',{email:re.value,password:rp.value});await refresh()}catch(x){msg.textContent=x.message}}async function loginUser(e){e.preventDefault();try{await api('/api/web/login',{email:le.value,password:lp.value});await refresh()}catch(x){msg.textContent=x.message}}async function logoutUser(){await api('/api/web/logout',{});location.reload()}async function makeTelegramLink(){try{let d=await api('/api/web/telegram-link',{});linkmsg.textContent='Open your PRIME TIPS EMPIRE Telegram bot and send: '+d.bot_command+' (valid for 10 minutes).'}catch(e){linkmsg.textContent=e.message}}async function refresh(){try{let d=await api('/api/web/me');auth.classList.add('hidden');dash.classList.remove('hidden');profile.innerHTML='<b>'+esc(d.email)+'</b><p>'+esc(d.vip_status)+'</p><p>Telegram: '+(d.telegram_linked?'Linked':'Not linked')+'</p>'+(d.expires_at?'<p>VIP until: '+(d.expires_at==='Lifetime'?'Lifetime':new Date(d.expires_at).toLocaleString())+'</p>':'');if(d.vip_status==='ACTIVE VIP'){try{let v=await api('/api/web/vip-predictions');profile.innerHTML+=`<h3>👑 Your VIP Predictions</h3>`+(v.vip_predictions.length?v.vip_predictions.map(x=>`<div class=\"plan\"><b>${esc(x.match_name)}</b><br>${esc(x.market)}: ${esc(x.tip)} · Odds ${esc(x.odds)} · ${esc(x.result)}</div>`).join(''):'<p>No VIP picks published yet.</p>')}catch(e){}}let k=await api('/api/web/packages');plan.innerHTML=k.packages.map(x=>`<option value="${esc(x.name)}">${esc(x.title)} · KSh ${Number(x.price).toLocaleString()} · ${x.days>=36500?'Lifetime':x.days+' days'}</option>`).join('');plans.innerHTML=k.packages.map(x=>`<div class="plan"><b>${esc(x.title)}</b> — KSh ${Number(x.price).toLocaleString()}<br><span class="muted">${x.days>=36500?'Lifetime access':x.days+' days'} · ${esc(x.benefits||'')}</span></div>`).join('');let h=await api('/api/web/history');savedPicks.innerHTML=h.favorites.length?h.favorites.map(x=>`<div class="plan"><b>${esc(x.match_name)}</b><br>${esc(x.market)}: ${esc(x.tip)} · ${esc(x.odds)} · ${esc(x.result)} <button type="button" onclick="removeSavedPick(${Number(x.id)})">Remove</button></div>`).join(''):'No saved picks yet. Open Predictions and choose “Save pick”.';paymentHistory.innerHTML=h.orders.length?h.orders.map(x=>`<div class="plan"><b>${esc(x.plan)}</b> · KSh ${Number(x.amount||0).toLocaleString()}<br><span class="muted">${esc(x.status)} · ${esc(x.created_at)} · Ref: ${esc(x.external_ref)}</span></div>`).join(''):'No website payments recorded yet.'}catch(e){auth.classList.remove('hidden');dash.classList.add('hidden')}}async function removeSavedPick(id){try{await api('/api/web/favorites/'+id,{});await refresh()}catch(e){alert(e.message)}}async function changePassword(e){e.preventDefault();passwordMessage.textContent='Updating…';try{let d=await api('/api/web/change-password',{current_password:currentPassword.value,new_password:newPassword.value});passwordMessage.textContent=d.message;passwordForm.reset()}catch(x){passwordMessage.textContent=x.message}}async function checkoutUser(e){e.preventDefault();paymsg.classList.remove('hidden');paymsg.textContent='Starting M-Pesa request…';try{let d=await api('/api/web/checkout',{plan:plan.value,phone:phone.value});paymsg.textContent='STK request sent. Check your phone and enter your M-Pesa PIN. Reference: '+d.reference+'\nThis page will check payment status automatically.';poll(d.reference)}catch(x){paymsg.textContent=x.message}}async function poll(ref){for(let i=0;i<40;i++){await new Promise(r=>setTimeout(r,5000));try{let d=await api('/api/web/order-status',{reference:ref});if(d.status==='PAID'){paymsg.textContent='Payment confirmed. Your website VIP access is active!';await refresh();return}if(d.status==='FAILED'){paymsg.textContent='Payment failed or cancelled. Please try again.';return}}catch(e){}}paymsg.textContent+='\nStill awaiting confirmation. Refresh this page later to check your VIP status.'}refresh();</script></body></html>''')


@app.post("/api/web/register")
async def web_register(request: Request):
    data = await request.json(); email = str(data.get("email", "")).strip().lower(); password = str(data.get("password", ""))
    if len(email) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email): raise HTTPException(400, "Enter a valid email address.")
    if len(password) < 10 or len(password) > 256: raise HTTPException(400, "Password must be at least 10 characters.")
    with connect_db() as db:
        try: uid = insert_returning_id(db, "INSERT INTO web_users(email,password_hash,created_at) VALUES(?,?,?)", (email, _web_hash_password(password), utcnow().isoformat()))
        except Exception:
            raise HTTPException(409, "An account with this email already exists.")
    token = _web_make_session(uid)
    if not token: raise HTTPException(503, "Website login is not configured. Set WEB_SESSION_SECRET in deployment settings.")
    out = JSONResponse({"ok": True}); out.set_cookie(WEB_SESSION_COOKIE, token, httponly=True, secure=True, samesite="lax", max_age=WEB_SESSION_TTL, path="/"); return out


@app.post("/api/web/login")
async def web_login(request: Request):
    data = await request.json(); email = str(data.get("email", "")).strip().lower(); password = str(data.get("password", ""))
    with connect_db() as db: user = db.execute("SELECT id,password_hash FROM web_users WHERE email=?", (email,)).fetchone()
    if not user or not _web_check_password(password, user["password_hash"]): raise HTTPException(401, "Email or password is incorrect.")
    token = _web_make_session(user["id"])
    if not token: raise HTTPException(503, "Website login is not configured. Set WEB_SESSION_SECRET.")
    out = JSONResponse({"ok": True}); out.set_cookie(WEB_SESSION_COOKIE, token, httponly=True, secure=True, samesite="lax", max_age=WEB_SESSION_TTL, path="/"); return out


@app.post("/api/web/logout")
async def web_logout():
    out = JSONResponse({"ok": True}); out.delete_cookie(WEB_SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="lax"); return out


@app.get("/api/web/me")
async def web_me(request: Request):
    user = _web_user(request)
    if not user: raise HTTPException(401, "Please sign in.")
    with connect_db() as db:
        ent = db.execute("SELECT * FROM web_entitlements WHERE web_user_id=?", (user["id"],)).fetchone()
        linked = db.execute("SELECT telegram_user_id FROM web_users WHERE id=?", (user["id"],)).fetchone()
        sub = db.execute("SELECT plan,expires_at,is_lifetime,status FROM subscriptions WHERE user_id=?", (linked["telegram_user_id"],)).fetchone() if linked and linked["telegram_user_id"] else None
    now = utcnow()
    candidates = []
    if ent and (ent["is_lifetime"] or parse_utc(ent["expires_at"]) > now): candidates.append((ent["plan"], ent["expires_at"], bool(ent["is_lifetime"])))
    if sub and sub["status"] == "ACTIVE" and (sub["is_lifetime"] or parse_utc(sub["expires_at"]) > now): candidates.append((sub["plan"], sub["expires_at"], bool(sub["is_lifetime"])))
    active = bool(candidates)
    chosen = max(candidates, key=lambda x: (x[2], parse_utc(x[1]))) if candidates else None
    return {"email": user["email"], "telegram_linked": bool(linked and linked["telegram_user_id"]), "vip_status": "ACTIVE VIP" if active else "No active VIP subscription", "expires_at": ("Lifetime" if chosen[2] else chosen[1]) if chosen else None}


@app.post("/api/web/change-password")
async def web_change_password(request: Request):
    user = _web_user(request)
    if not user:
        raise HTTPException(401, "Please sign in.")
    try:
        data = await request.json()
        current_password = str(data.get("current_password", ""))
        new_password = str(data.get("new_password", ""))
    except Exception:
        raise HTTPException(400, "Invalid password update.")
    if len(new_password) < 10 or len(new_password) > 256:
        raise HTTPException(400, "New password must be at least 10 characters.")
    with connect_db() as db:
        row = db.execute("SELECT password_hash FROM web_users WHERE id=?", (user["id"],)).fetchone()
        if not row or not _web_check_password(current_password, row["password_hash"]):
            raise HTTPException(403, "Current password is incorrect.")
        db.execute("UPDATE web_users SET password_hash=? WHERE id=?", (_web_hash_password(new_password), user["id"]))
    return {"ok": True, "message": "Password updated. Sign in again on other devices if needed."}


@app.get("/api/web/history")
async def web_account_history(request: Request):
    user = _web_user(request)
    if not user:
        raise HTTPException(401, "Please sign in.")
    with connect_db() as db:
        orders = db.execute(
            "SELECT external_ref,plan,amount,days,phone,status,mpesa_receipt,created_at,paid_at FROM web_orders WHERE web_user_id=? ORDER BY created_at DESC LIMIT 50",
            (user["id"],),
        ).fetchall()
        favorites = db.execute(
            "SELECT m.id,m.match_name,m.market,m.tip,m.odds,m.match_date,m.kickoff_time,m.result,m.competition,m.confidence "
            "FROM web_favorites f JOIN matches m ON m.id=f.match_id "
            "WHERE f.web_user_id=? AND m.tier='FREE' AND m.publish_status='PUBLISHED' ORDER BY f.created_at DESC LIMIT 100",
            (user["id"],),
        ).fetchall()
    return {"orders": [dict(x) for x in orders], "favorites": [dict(x) for x in favorites]}


@app.post("/api/web/favorites/{match_id}")
async def web_toggle_favorite(match_id: int, request: Request):
    user = _web_user(request)
    if not user:
        raise HTTPException(401, "Please sign in.")
    with connect_db() as db:
        match = db.execute(
            "SELECT id FROM matches WHERE id=? AND tier='FREE' AND publish_status='PUBLISHED'",
            (match_id,),
        ).fetchone()
        if not match:
            raise HTTPException(404, "Free prediction not found.")
        existing = db.execute(
            "SELECT 1 FROM web_favorites WHERE web_user_id=? AND match_id=?",
            (user["id"], match_id),
        ).fetchone()
        if existing:
            db.execute("DELETE FROM web_favorites WHERE web_user_id=? AND match_id=?", (user["id"], match_id))
            saved = False
        else:
            db.execute("INSERT INTO web_favorites(web_user_id,match_id,created_at) VALUES(?,?,?)", (user["id"], match_id, utcnow().isoformat()))
            saved = True
    return {"ok": True, "saved": saved}


@app.post("/api/web/telegram-link")
async def web_telegram_link(request: Request):
    user = _web_user(request)
    if not user:
        raise HTTPException(401, "Please sign in.")
    code = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(8))
    code_hash = hashlib.sha256(code.encode()).hexdigest()
    now = utcnow()
    with connect_db() as db:
        linked = db.execute("SELECT telegram_user_id FROM web_users WHERE id=?", (user["id"],)).fetchone()
        if linked and linked["telegram_user_id"]:
            raise HTTPException(409, "This website account is already linked to Telegram.")
        db.execute("DELETE FROM web_link_codes WHERE web_user_id=? OR expires_at<=?", (user["id"], now.isoformat()))
        db.execute("INSERT INTO web_link_codes(code_hash,web_user_id,expires_at,created_at) VALUES(?,?,?,?)", (code_hash, user["id"], (now + timedelta(minutes=10)).isoformat(), now.isoformat()))
    return {"ok": True, "code": code, "expires_in_seconds": 600, "bot_command": "/link " + code}


@app.get("/api/web/vip-predictions")
async def web_vip_predictions(request: Request):
    user = _web_user(request)
    if not user:
        raise HTTPException(401, "Sign in to view VIP predictions.")
    with connect_db() as db:
        ent = db.execute("SELECT expires_at,is_lifetime FROM web_entitlements WHERE web_user_id=?", (user["id"],)).fetchone()
        linked = db.execute("SELECT telegram_user_id FROM web_users WHERE id=?", (user["id"],)).fetchone()
        sub = db.execute("SELECT expires_at,is_lifetime,status FROM subscriptions WHERE user_id=?", (linked["telegram_user_id"],)).fetchone() if linked and linked["telegram_user_id"] else None
        now = utcnow()
        ent_active = bool(ent and (ent["is_lifetime"] or parse_utc(ent["expires_at"]) > now))
        sub_active = bool(sub and sub["status"] == "ACTIVE" and (sub["is_lifetime"] or parse_utc(sub["expires_at"]) > now))
        if not (ent_active or sub_active):
            raise HTTPException(403, "An active VIP subscription is required.")
        picks = db.execute("SELECT id,match_name,market,tip,odds,match_date,kickoff_time,result FROM matches WHERE tier='VIP' AND publish_status='PUBLISHED' ORDER BY id DESC LIMIT 30").fetchall()
    return {"vip_predictions": [dict(x) for x in picks]}


@app.get("/api/products/catalog")
async def web_product_catalog(request: Request):
    user = _web_user(request)
    if not user:
        raise HTTPException(401, "Please sign in.")
    products = []
    with connect_db() as db:
        for key in ("prime_fx_pro", "prime_deriv"):
            config = _pte_product_config(key)
            access = _pte_product_access_row(db, user["id"], key)
            price = _pte_product_price(key)
            products.append({
                "product": key,
                "title": config["title"],
                "demo": {"available": True, "type": "limited_demo"},
                "live": {
                    "available": bool(price > 0 and access["active"]),
                    "subscription_configured": price > 0,
                    "price_kes": price if price > 0 else None,
                    "duration_days": _pte_product_days(key),
                    **access,
                },
            })
    return {"products": products}


@app.get("/api/products/access")
async def web_product_access(request: Request):
    user = _web_user(request)
    if not user:
        raise HTTPException(401, "Please sign in.")
    with connect_db() as db:
        fx = _pte_product_access_row(db, user["id"], "prime_fx_pro")
        deriv = _pte_product_access_row(db, user["id"], "prime_deriv")
    return {
        "prime_fx_pro": {"demo": True, "live": fx},
        "prime_deriv": {"demo": True, "live": deriv},
        "football_vip_is_separate": True,
    }


@app.get("/api/pfx/chat")
async def pfx_chat_read(request: Request, after_id: int = Query(0, ge=0)):
    user = _web_user(request)
    if not user:
        raise HTTPException(401, "Sign in to join the PRIME FX PRO trading chat.")
    with connect_db() as db:
        if after_id > 0:
            rows = db.execute(
                "SELECT id,author_name,message,created_at FROM pfx_chat_messages "
                "WHERE is_hidden=0 AND id>? ORDER BY id ASC LIMIT 60", (after_id,)
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT id,author_name,message,created_at FROM pfx_chat_messages "
                "WHERE is_hidden=0 ORDER BY id DESC LIMIT 60"
            ).fetchall()
            rows = list(reversed(rows))
    return {"messages": [dict(row) for row in rows], "server_time": utcnow().isoformat()}


@app.post("/api/pfx/chat")
async def pfx_chat_send(request: Request):
    user = _web_user(request)
    if not user:
        raise HTTPException(401, "Sign in to send messages in PRIME FX PRO chat.")
    try:
        data = await request.json()
        message = str(data.get("message", "")).strip()
    except Exception:
        raise HTTPException(400, "Invalid chat message.")
    if not message or len(message) > 500:
        raise HTTPException(400, "Messages must contain 1–500 characters.")
    # Basic per-account cooldown to reduce spam.
    with connect_db() as db:
        last = db.execute(
            "SELECT created_at FROM pfx_chat_messages WHERE web_user_id=? ORDER BY id DESC LIMIT 1",
            (int(user["id"]),)
        ).fetchone()
        if last:
            last_at = parse_utc(last["created_at"])
            if last_at and (utcnow() - last_at).total_seconds() < 2:
                raise HTTPException(429, "Please wait a moment before sending another message.")
        email = str(user["email"] or "trader").strip().lower()
        local = email.split("@", 1)[0][:2] if "@" in email else "tr"
        author_name = f"Trader {local.upper()}***"
        created_at = utcnow().isoformat()
        mid = insert_returning_id(
            db,
            "INSERT INTO pfx_chat_messages(web_user_id,author_name,message,created_at) VALUES(?,?,?,?)",
            (int(user["id"]), author_name, message, created_at)
        )
    return {"ok": True, "message": {"id": mid, "author_name": author_name, "message": message, "created_at": created_at}}


@app.post("/api/products/checkout")
async def web_product_checkout(request: Request):
    user = _web_user(request)
    if not user:
        raise HTTPException(401, "Sign in before subscribing.")
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid checkout request.")
    product_key = str(data.get("product", "")).strip().lower()
    config = _pte_product_config(product_key)
    if not config:
        raise HTTPException(400, "Choose PRIME FX PRO or PRIME DERIV.")
    price = _pte_product_price(product_key)
    days = _pte_product_days(product_key)
    if price <= 0:
        raise HTTPException(
            503,
            "This product's live subscription price has not been configured by the administrator yet."
        )
    phone = re.sub(r"[\s+()-]", "", str(data.get("phone", "")))
    if phone.startswith("0") and len(phone) == 10:
        phone = "254" + phone[1:]
    if not re.fullmatch(r"254[17]\d{8}", phone):
        raise HTTPException(400, "Enter a valid Kenyan M-Pesa number, e.g. 07XXXXXXXX.")
    channel = get_setting("payhero_channel_id", PAYHERO_CHANNEL_ID)
    if not str(channel or "").isdigit() or not (
        PAYHERO_AUTH_TOKEN or (PAYHERO_API_USERNAME and PAYHERO_API_PASSWORD)
    ):
        raise HTTPException(503, "M-Pesa checkout is not configured yet. Contact the administrator.")

    ref = ("PTEFX" if product_key == "prime_fx_pro" else "PTEDV") + secrets.token_hex(7).upper()
    plan = product_key + "_live_" + str(days) + "d"
    with connect_db() as db:
        db.execute(
            "INSERT INTO product_orders(external_ref,web_user_id,email,product_key,plan,amount,days,phone,status,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,'PENDING',?)",
            (ref, user["id"], user["email"], product_key, plan, price, days, phone, utcnow().isoformat()),
        )
    payload = {
        "amount": price,
        "phone_number": phone,
        "channel_id": int(channel),
        "provider": "m-pesa",
        "external_reference": ref,
        "customer_name": user["email"][:40],
        "callback_url": PAYHERO_CALLBACK_URL or (PUBLIC_URL.rstrip("/") + "/payhero/callback"),
    }
    if PAYHERO_CREDENTIAL_ID:
        payload["credential_id"] = PAYHERO_CREDENTIAL_ID
    try:
        response = await (await get_http()).post(
            PAYHERO_URL + "/payments", headers=payhero_headers(), json=payload
        )
        result = response.json() if "application/json" in response.headers.get("content-type", "") else {}
        if response.status_code >= 400 or not result.get("reference"):
            raise RuntimeError("PayHero did not return a payment reference")
        with connect_db() as db:
            db.execute(
                "UPDATE product_orders SET payhero_reference=?,checkout_id=? WHERE external_ref=?",
                (result.get("reference"), result.get("CheckoutRequestID") or result.get("checkout_request_id"), ref),
            )
        return {"ok": True, "reference": ref, "product": product_key, "amount_kes": price}
    except Exception:
        log.exception("Product PayHero checkout failed (%s)", ref)
        with connect_db() as db:
            db.execute(
                "UPDATE product_orders SET status='FAILED' WHERE external_ref=? AND status='PENDING'",
                (ref,),
            )
        raise HTTPException(502, "Could not start M-Pesa checkout. Please try again.")


@app.post("/api/products/order-status")
async def web_product_order_status(request: Request):
    user = _web_user(request)
    if not user:
        raise HTTPException(401, "Please sign in.")
    data = await request.json()
    ref = str(data.get("reference", "")).strip()
    with connect_db() as db:
        order = db.execute(
            "SELECT status,product_key,amount FROM product_orders "
            "WHERE external_ref=? AND web_user_id=?",
            (ref, user["id"]),
        ).fetchone()
    if not order:
        raise HTTPException(404, "Product order not found.")
    return {
        "status": order["status"],
        "product": order["product_key"],
        "amount_kes": order["amount"],
        "reference": ref,
    }


@app.get("/api/web/packages")
async def web_packages():
    with connect_db() as db: plans = db.execute("SELECT name,title,price,days,benefits,is_lifetime FROM plans ORDER BY price").fetchall()
    return {"packages": [dict(x) for x in plans]}


@app.post("/api/web/checkout")
async def web_checkout(request: Request):
    user = _web_user(request)
    if not user: raise HTTPException(401, "Sign in before subscribing.")
    data = await request.json(); plan_name = str(data.get("plan", "")); phone = re.sub(r"[\s+()-]", "", str(data.get("phone", "")))
    if phone.startswith("0") and len(phone)==10: phone="254"+phone[1:]
    if not re.fullmatch(r"254[17]\d{8}", phone): raise HTTPException(400, "Enter a valid Kenyan M-Pesa number, e.g. 07XXXXXXXX.")
    with connect_db() as db: plan = db.execute("SELECT name,title,price,days,is_lifetime FROM plans WHERE name=?", (plan_name,)).fetchone()
    if not plan or int(plan["price"]) < 1: raise HTTPException(400, "That VIP package is unavailable.")
    channel = get_setting("payhero_channel_id", PAYHERO_CHANNEL_ID)
    if not str(channel or "").isdigit() or not (PAYHERO_AUTH_TOKEN or (PAYHERO_API_USERNAME and PAYHERO_API_PASSWORD)): raise HTTPException(503, "M-Pesa checkout is not configured yet. Contact the administrator.")
    ref="PTEWEB"+secrets.token_hex(7).upper(); days=36500 if plan["is_lifetime"] else int(plan["days"])
    with connect_db() as db: db.execute("INSERT INTO web_orders(external_ref,web_user_id,email,plan,amount,days,phone,status,created_at) VALUES(?,?,?,?,?,?,?,'PENDING',?)", (ref,user["id"],user["email"],plan_name,int(plan["price"]),days,phone,utcnow().isoformat()))
    payload={"amount":int(plan["price"]),"phone_number":phone,"channel_id":int(channel),"provider":"m-pesa","external_reference":ref,"customer_name":user["email"][:40],"callback_url":PAYHERO_CALLBACK_URL or (PUBLIC_URL.rstrip("/")+"/payhero/callback")}
    if PAYHERO_CREDENTIAL_ID: payload["credential_id"]=PAYHERO_CREDENTIAL_ID
    try:
        resp=await (await get_http()).post(PAYHERO_URL+"/payments",headers=payhero_headers(),json=payload); result=resp.json() if "application/json" in resp.headers.get("content-type","") else {}
        if resp.status_code>=400 or not result.get("reference"): raise RuntimeError("PayHero did not return a payment reference")
        with connect_db() as db: db.execute("UPDATE web_orders SET payhero_reference=?,checkout_id=? WHERE external_ref=?",(result.get("reference"),result.get("CheckoutRequestID") or result.get("checkout_request_id"),ref))
        return {"ok":True,"reference":ref}
    except Exception:
        log.exception("Website PayHero checkout failed (%s)",ref)
        with connect_db() as db: db.execute("UPDATE web_orders SET status='FAILED' WHERE external_ref=? AND status='PENDING'",(ref,))
        raise HTTPException(502,"Could not start M-Pesa checkout. Please try again.")


@app.post("/api/web/order-status")
async def web_order_status(request: Request):
    user=_web_user(request)
    if not user: raise HTTPException(401,"Please sign in.")
    data=await request.json(); ref=str(data.get("reference",""))
    with connect_db() as db: order=db.execute("SELECT status FROM web_orders WHERE external_ref=? AND web_user_id=?",(ref,user["id"])).fetchone()
    if not order: raise HTTPException(404,"Order not found.")
    return {"status":order["status"]}


# Firebase website compatibility routes. These expose the existing web_orders
# and web_entitlements tables; they do not create a second payment database.
@app.post("/api/checkout")
async def firebase_website_checkout(request: Request):
    return await web_checkout(request)


@app.get("/api/order-status/{reference}")
async def firebase_website_order_status(reference: str, request: Request):
    user = _web_user(request)
    if not user:
        raise HTTPException(401, "Please sign in before checking payment status.")
    with connect_db() as db:
        order = db.execute(
            "SELECT status FROM web_orders WHERE external_ref=? AND web_user_id=?",
            (reference, user["id"]),
        ).fetchone()
    if not order:
        raise HTTPException(404, "Payment reference not found.")
    return {"status": order["status"], "reference": reference}


@app.get("/api/me/vip")
async def firebase_website_vip_summary(request: Request):
    user = _web_user(request)
    if not user:
        raise HTTPException(401, "Please sign in.")
    with connect_db() as db:
        entitlement = db.execute(
            "SELECT plan,expires_at,is_lifetime,updated_at FROM web_entitlements WHERE web_user_id=?",
            (user["id"],),
        ).fetchone()
        orders = db.execute(
            "SELECT external_ref,plan,amount,status,mpesa_receipt,created_at,paid_at,phone "
            "FROM web_orders WHERE web_user_id=? ORDER BY created_at DESC LIMIT 100",
            (user["id"],),
        ).fetchall()
        crypto_orders = db.execute(
            "SELECT external_ref,plan,amount_kes,ticker,coin_name,amount_coin,transaction_hash,status,created_at,submitted_at FROM web_crypto_orders WHERE web_user_id=? ORDER BY created_at DESC LIMIT 100",
            (user["id"],),
        ).fetchall()
    now = utcnow()
    active = bool(entitlement and (entitlement["is_lifetime"] or parse_utc(entitlement["expires_at"]) > now))
    payments = []
    for order in orders:
        payments.append({
            "reference": order["external_ref"],
            "transactionReference": order["mpesa_receipt"] or order["external_ref"],
            "transactionHash": "",
            "plan": order["plan"],
            "amountKsh": order["amount"],
            "amountCrypto": "",
            "currency": "KES",
            "paymentMethod": "PAYHERO",
            "status": "PAID" if order["status"] == "PAID" else order["status"],
            "createdAt": order["created_at"],
        })
    for order in crypto_orders:
        payments.append({
            "reference": order["external_ref"],
            "transactionReference": order["transaction_hash"] or order["external_ref"],
            "transactionHash": order["transaction_hash"] or "",
            "plan": order["plan"],
            "amountKsh": order["amount_kes"],
            "amountCrypto": order["amount_coin"],
            "currency": order["coin_name"],
            "paymentMethod": "CRYPTO",
            "status": order["status"],
            "createdAt": order["submitted_at"] or order["created_at"],
        })
    payments.sort(key=lambda item: item.get("createdAt") or "", reverse=True)
    return {
        "active": active,
        "status": "ACTIVE VIP" if active else "FREE",
        "package": entitlement["plan"] if entitlement else None,
        "expiryDate": entitlement["expires_at"] if entitlement else None,
        "startDate": entitlement["updated_at"] if entitlement else None,
        "remainingSeconds": max(0, int((parse_utc(entitlement["expires_at"]) - now).total_seconds())) if entitlement and not entitlement["is_lifetime"] else None,
        "payments": payments,
    }


# ---------------------------------------------------------------------------
# PRIME TIPS EMPIRE 2.0 — secure browser admin, CRM, analytics and operations.
# This block intentionally does not read or modify reaction tables, settings,
# workers, keyboards, callbacks, or publishing behaviour.
# ---------------------------------------------------------------------------

ADMIN_SESSION_COOKIE = "pte_admin_session"
ADMIN_SESSION_TTL_SECONDS = 8 * 60 * 60


def _admin_session_key():
    # A dedicated dashboard password is required. WEBHOOK_SECRET adds entropy
    # and makes session signatures invalid if the webhook secret is rotated.
    if not ADMIN_DASHBOARD_PASSWORD or not WEBHOOK_SECRET:
        return None
    return hashlib.sha256(
        (ADMIN_DASHBOARD_PASSWORD + "|" + WEBHOOK_SECRET).encode("utf-8")
    ).digest()


def _make_admin_session():
    key = _admin_session_key()
    if not key:
        return None
    issued = str(int(time.time()))
    signature = hmac.new(key, issued.encode("ascii"), hashlib.sha256).hexdigest()
    return issued + "." + signature


def _valid_admin_session(request: Request):
    key = _admin_session_key()
    token = request.cookies.get(ADMIN_SESSION_COOKIE, "")
    if not key or "." not in token:
        return False
    issued, signature = token.split(".", 1)
    if not issued.isdigit() or len(signature) != 64:
        return False
    age = int(time.time()) - int(issued)
    if age < 0 or age > ADMIN_SESSION_TTL_SECONDS:
        return False
    expected = hmac.new(key, issued.encode("ascii"), hashlib.sha256).hexdigest()
    return secrets.compare_digest(signature, expected)


def _require_admin_dashboard(request: Request):
    if not _valid_admin_session(request):
        raise HTTPException(status_code=401, detail="Admin login required")


def _admin_login_html(error=""):
    msg = f'<p class="error">{html_escape(error)}</p>' if error else ""
    return """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>PRIME TIPS EMPIRE · Admin Login</title>
<style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;
background:#070b16;color:#eef2ff;font-family:Inter,system-ui,Arial;padding:20px}
.panel{width:min(420px,100%);background:#111a2d;border:1px solid #263650;border-radius:20px;
padding:28px;box-shadow:0 20px 70px #0008}h1{font-size:23px;margin:0 0 8px}
p{color:#9fb0cc;line-height:1.5}input,button{width:100%;padding:14px;border-radius:11px;
font-size:15px}input{background:#080f20;color:#fff;border:1px solid #34445f;margin:12px 0}
button{background:#7655ed;color:white;border:0;font-weight:800;cursor:pointer}
.error{color:#fda4af}.muted{font-size:12px;color:#8293af}
</style></head><body><main class="panel"><h1>👑 PRIME TIPS EMPIRE</h1>
<p>Secure administrator access</p>""" + msg + """
<form id="login"><input id="password" type="password" autocomplete="current-password"
placeholder="Dashboard password" required><button type="submit">Sign in</button></form>
<p class="muted">Your admin session expires after 8 hours.</p></main>
<script>
document.getElementById('login').addEventListener('submit',async e=>{
 e.preventDefault();const b=e.target.querySelector('button');b.disabled=true;b.textContent='Signing in…';
 try{const r=await fetch('/admin/login',{method:'POST',headers:{'Content-Type':'application/json'},
 body:JSON.stringify({password:document.getElementById('password').value})});
 if(!r.ok)throw new Error((await r.json()).detail||'Login failed');
 location.href='/admin';
 }catch(err){let p=document.querySelector('.error');if(!p){p=document.createElement('p');p.className='error';e.target.before(p)}p.textContent=err.message}
 finally{b.disabled=false;b.textContent='Sign in'}
});
</script></body></html>"""


def _admin_dashboard_html():
    return r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>PRIME TIPS EMPIRE 2.0 · Admin</title>
<style>
:root{color-scheme:dark}*{box-sizing:border-box}body{margin:0;background:#070b16;color:#e8eefb;
font-family:Inter,system-ui,Arial}.shell{max-width:1400px;margin:auto;padding:22px}
header{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
h1{font-size:24px;margin:0}.sub{color:#91a2bf;font-size:13px;margin-top:5px}
button,.tab{border:1px solid #34445f;background:#142039;color:#eaf0ff;padding:10px 13px;
border-radius:10px;cursor:pointer;font-weight:650}.primary{background:#704ee8;border-color:#704ee8}
.tabs{display:flex;gap:8px;overflow:auto;margin:22px 0}.tab.active{background:#704ee8;border-color:#704ee8}
.grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px}
.card{background:#101a2d;border:1px solid #263650;border-radius:14px;padding:16px;min-width:0}
.metric{font-size:25px;font-weight:800;margin-top:8px}.label{color:#92a4c1;font-size:12px}
h2{font-size:18px;margin:0 0 14px}.section{display:none}.section.active{display:block}
.tablewrap{overflow:auto}table{width:100%;border-collapse:collapse;min-width:680px;font-size:13px}
th,td{text-align:left;padding:11px 9px;border-bottom:1px solid #263650;vertical-align:top}
th{color:#91a2bf;font-weight:650}input,select{background:#080f20;color:#fff;border:1px solid #34445f;
padding:10px;border-radius:9px;min-width:0;width:100%}
.formgrid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}
.formgrid label{font-size:12px;color:#9fb0cc;display:grid;gap:6px}
.actions{display:flex;gap:8px;flex-wrap:wrap}.muted{color:#91a2bf}.pill{display:inline-block;
border-radius:99px;padding:4px 8px;background:#1b2c49;font-size:11px}
.good{color:#86efac}.bad{color:#fda4af}.loading{color:#9fb0cc;padding:18px}
.notice{margin:12px 0;color:#fbbf24;font-size:13px}
@media(max-width:900px){.grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:560px){.shell{padding:14px}.grid{grid-template-columns:repeat(2,minmax(0,1fr))}
.metric{font-size:20px}.formgrid{grid-template-columns:1fr}}
</style></head><body><div class="shell">
<header><div><h1>👑 PRIME TIPS EMPIRE 2.0</h1><div class="sub">Operations · Customers · Sales · Marketplace</div></div>
<div class="actions"><button onclick="refreshAll()">↻ Refresh</button><button onclick="logout()">Sign out</button></div></header>
<div class="tabs">
<button class="tab active" data-tab="overview">Overview</button>
<button class="tab" data-tab="customers">Customers</button>
<button class="tab" data-tab="orders">Orders</button>
<button class="tab" data-tab="matches">Predictions</button>
<button class="tab" data-tab="products">Marketplace</button>
</div>
<section id="overview" class="section active"><div id="metrics" class="grid"><div class="loading">Loading dashboard…</div></div>
<div class="grid" style="margin-top:14px">
<div class="card"><h2>Revenue snapshot</h2><div id="revenue" class="muted">Loading…</div></div>
<div class="card"><h2>Operations</h2><div id="operations" class="muted">Loading…</div></div>
</div></section>
<section id="customers" class="section"><div class="card"><h2>Customer CRM</h2><p class="muted">Search members, inspect VIP status and lifetime spend.</p>
<input id="customerSearch" placeholder="Search by name, username or Telegram ID" oninput="filterCustomers()">
<div class="tablewrap"><table><thead><tr><th>Customer</th><th>Telegram ID</th><th>Country</th><th>VIP status</th><th>Lifetime spend</th><th>Last purchase</th><th>Action</th></tr></thead>
<tbody id="customersRows"><tr><td colspan="7">Loading…</td></tr></tbody></table></div></div></section>
<section id="orders" class="section"><div class="card"><h2>VIP orders</h2><div class="tablewrap"><table><thead><tr><th>Reference</th><th>Customer</th><th>Plan</th><th>Amount</th><th>Status</th><th>Date</th></tr></thead><tbody id="vipOrders"></tbody></table></div></div>
<div class="card" style="margin-top:14px"><h2>Marketplace orders</h2><div class="tablewrap"><table><thead><tr><th>Reference</th><th>Customer</th><th>Product</th><th>Amount</th><th>Status</th><th>Date</th></tr></thead><tbody id="marketOrders"></tbody></table></div></div></section>
<section id="matches" class="section"><div class="card"><h2>Add prediction</h2><form id="matchForm" class="formgrid">
<label>Tier<select name="tier"><option>FREE</option><option>VIP</option></select></label>
<label>Match<input name="match_name" required maxlength="180" placeholder="Home – Away"></label>
<label>Market<input name="market" maxlength="80" value="1X2"></label>
<label>Tip<input name="tip" required maxlength="80"></label><label>Odds<input name="odds" required maxlength="20"></label>
<label>Competition<input name="competition" maxlength="120" placeholder="Premier League"></label>
<label>Match date<input name="match_date" type="date" required></label>
<label>Kickoff time<input name="kickoff_time" type="time" required></label>
<label>Confidence<select name="confidence"><option value="">Not set</option><option>Low</option><option>Medium</option><option>High</option></select></label>
<label>Probability %<input name="probability" type="number" min="0" max="100" step="0.1" placeholder="e.g. 64.5"></label>
<label>Predicted score<input name="predicted_score" maxlength="20" placeholder="2-1"></label>
<label>Home team<input name="home_team" maxlength="100"></label><label>Away team<input name="away_team" maxlength="100"></label>
<label style="grid-column:1/-1">Short analysis<textarea name="analysis" maxlength="1200" rows="2" placeholder="Explain the selection briefly"></textarea></label>
<label style="grid-column:1/-1">Prediction reasoning<textarea name="reasoning" maxlength="2000" rows="3" placeholder="Form, home/away performance, relevant statistics..."></textarea></label>
<div style="align-self:end;display:flex;gap:8px;flex-wrap:wrap"><button class="primary" type="submit" id="saveMatchButton">Save as queued</button><button type="button" id="cancelMatchEdit" onclick="cancelMatchEdit()" style="display:none">Cancel edit</button></div></form>
<p class="muted">New predictions are saved as QUEUED. Publish them using your existing Telegram admin controls.</p></div>
<div class="card" style="margin-top:14px"><h2>Recent predictions</h2><div class="tablewrap"><table><thead><tr><th>Match</th><th>Tier</th><th>Tip</th><th>Odds</th><th>Date</th><th>Publish</th><th>Result</th></tr></thead><tbody id="matchesRows"></tbody></table></div></div></section>
<section id="products" class="section"><div class="card"><h2>Marketplace products</h2><div class="tablewrap"><table><thead><tr><th>Product</th><th>Category</th><th>KES</th><th>USD</th><th>Delivery</th><th>Status</th><th>Action</th></tr></thead><tbody id="productsRows"></tbody></table></div></div></section>
<div id="notice" class="notice"></div></div>
<script>
const $=id=>document.getElementById(id);let customerData=[],matchData=[],editingMatchId=null;
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const money=(v,c)=>c==='USD'?'$'+Number(v||0).toFixed(2):'KES '+Number(v||0).toLocaleString();
async function api(url,opts={}){const r=await fetch(url,{...opts,headers:{'Content-Type':'application/json',...(opts.headers||{})}});
if(r.status===401){location.href='/admin';throw new Error('Please sign in again')}const j=await r.json().catch(()=>({}));
if(!r.ok)throw new Error(j.detail||'Request failed');return j}
function say(t){$('notice').textContent=t;setTimeout(()=>{$('notice').textContent=''},5000)}
document.querySelectorAll('.tab').forEach(b=>b.onclick=()=>{document.querySelectorAll('.tab').forEach(x=>x.classList.toggle('active',x===b));
document.querySelectorAll('.section').forEach(x=>x.classList.toggle('active',x.id===b.dataset.tab));});
async function loadOverview(){const d=await api('/admin/api/overview');$('metrics').innerHTML=[
['Customers',d.customers],['Active VIP',d.active_vip],['Paid VIP orders',d.paid_vip_orders],['Marketplace orders',d.marketplace_orders]
].map(([k,v])=>`<div class="card"><div class="label">${k}</div><div class="metric">${Number(v||0).toLocaleString()}</div></div>`).join('');
$('revenue').innerHTML=`<p><b>${money(d.revenue_kes,'KES')}</b> VIP revenue</p><p><b>${money(d.market_revenue_kes,'KES')}</b> Marketplace revenue</p><p><b>${money(d.revenue_usd,'USD')}</b> VIP revenue</p><p><b>${money(d.market_revenue_usd,'USD')}</b> Marketplace revenue</p><p class="muted">Lifetime paid revenue, split by currency.</p>`;
$('operations').innerHTML=`<p>Pending VIP payments: <b>${d.pending_vip}</b></p><p>Pending marketplace orders: <b>${d.pending_market}</b></p><p>Open support tickets: <b>${d.open_support}</b></p><p>Queued predictions: <b>${d.queued_matches}</b></p>`;}
async function loadCustomers(){const d=await api('/admin/api/customers');customerData=d.customers;filterCustomers()}
function filterCustomers(){const q=($('customerSearch')?.value||'').toLowerCase();const rows=customerData.filter(x=>(`${x.first_name||''} ${x.username||''} ${x.user_id}`).toLowerCase().includes(q));
$('customersRows').innerHTML=rows.map(x=>`<tr><td>${esc(x.first_name||'Member')}<br><span class="muted">@${esc(x.username||'—')}</span></td><td>${esc(x.user_id)}</td><td>${esc(x.country||'—')}</td><td><span class="pill">${esc(x.vip_status||'NO VIP')}</span></td><td>${money(x.spend_kes,'KES')}<br>${money(x.spend_usd,'USD')}</td><td>${esc(x.last_purchase||'—')}</td><td><button onclick="toggleBlock('${esc(x.user_id)}',${x.is_blocked?0:1})">${x.is_blocked?'Unblock':'Block'}</button></td></tr>`).join('')||'<tr><td colspan="7">No customers found.</td></tr>'}
async function toggleBlock(id,v){if(!confirm((v?'Block':'Unblock')+' this customer?'))return;await api('/admin/api/customers/'+id+'/block',{method:'POST',body:JSON.stringify({blocked:!!v})});say('Customer status updated');loadCustomers()}
async function loadOrders(){const d=await api('/admin/api/orders');$('vipOrders').innerHTML=d.vip.map(x=>`<tr><td>${esc(x.external_ref)}</td><td>${esc(x.user_id)}</td><td>${esc(x.plan)}</td><td>${money(x.amount,x.currency)}</td><td>${esc(x.status)}</td><td>${esc(x.created_at)}</td></tr>`).join('')||'<tr><td colspan="6">No orders</td></tr>';
$('marketOrders').innerHTML=d.marketplace.map(x=>`<tr><td>${esc(x.order_ref)}</td><td>${esc(x.user_id)}</td><td>${esc(x.product_name)}</td><td>${money(x.currency==='USD'?x.amount_usd:x.amount_kes,x.currency)}</td><td>${esc(x.status)}</td><td>${esc(x.created_at)}</td></tr>`).join('')||'<tr><td colspan="6">No marketplace orders</td></tr>'}
async function setMatchResult(id,result){try{await api('/admin/api/matches/'+id+'/result',{method:'POST',body:JSON.stringify({result})});say('Prediction result updated');loadMatches()}catch(e){say(e.message)}}
async function loadMatches(){const d=await api('/admin/api/matches');matchData=d.matches;$('matchesRows').innerHTML=d.matches.map(x=>`<tr><td>${esc(x.match_name)}<br><span class="muted">${esc(x.competition||'')}</span></td><td>${esc(x.tier)}</td><td>${esc(x.tip)}<br><span class="muted">${esc(x.confidence||'')} ${x.probability==null?'':'· '+esc(x.probability)+'%'}</span></td><td>${esc(x.odds)}</td><td>${esc(x.match_date)} ${esc(x.kickoff_time)}</td><td>${esc(x.publish_status)}</td><td>${esc(x.result)}<br><select aria-label="Set result" onchange="setMatchResult(${Number(x.id)},this.value)"><option value="">Update result…</option><option>WON</option><option>LOST</option><option>VOID</option><option>PENDING</option></select><br><button type="button" onclick="editMatch(${Number(x.id)})">Edit</button></td></tr>`).join('')||'<tr><td colspan="7">No predictions</td></tr>'}
function editMatch(id){const x=matchData.find(v=>Number(v.id)===Number(id));if(!x)return;editingMatchId=id;const f=$('matchForm');for(const k of ['tier','match_name','market','tip','odds','competition','match_date','kickoff_time','confidence','probability','predicted_score','home_team','away_team','analysis','reasoning']){if(f.elements[k])f.elements[k].value=x[k]??''}$('saveMatchButton').textContent='Update prediction';$('cancelMatchEdit').style.display='inline-block';f.scrollIntoView({behavior:'smooth',block:'start'})}
function cancelMatchEdit(){editingMatchId=null;$('matchForm').reset();$('saveMatchButton').textContent='Save as queued';$('cancelMatchEdit').style.display='none'}
async function loadProducts(){const d=await api('/admin/api/products');$('productsRows').innerHTML=d.products.map(x=>`<tr><td>${esc(x.name)}</td><td>${esc(x.category)}</td><td>${money(x.price_kes,'KES')}</td><td>${money(x.price_usd,'USD')}</td><td>${esc(x.delivery_mode)}</td><td>${x.is_active?'Active':'Inactive'}</td><td><button onclick="toggleProduct(${x.id},${x.is_active?0:1})">${x.is_active?'Deactivate':'Activate'}</button></td></tr>`).join('')||'<tr><td colspan="7">No products</td></tr>'}
async function toggleProduct(id,v){await api('/admin/api/products/'+id+'/active',{method:'POST',body:JSON.stringify({active:!!v})});say('Product updated');loadProducts()}
$('matchForm').onsubmit=async e=>{e.preventDefault();const d=Object.fromEntries(new FormData(e.target).entries());const id=editingMatchId;try{await api(id?('/admin/api/matches/'+id):'/admin/api/matches',{method:id?'PUT':'POST',body:JSON.stringify(d)});cancelMatchEdit();say(id?'Prediction updated. Publication status and result were preserved.':'Prediction saved as QUEUED');loadMatches()}catch(err){say(err.message)}};
async function refreshAll(){try{await Promise.all([loadOverview(),loadCustomers(),loadOrders(),loadMatches(),loadProducts()]);say('Dashboard refreshed')}catch(e){say(e.message)}}
async function logout(){await fetch('/admin/logout',{method:'POST'});location.href='/admin'}
refreshAll();
</script></body></html>"""


@app.post("/admin/login")
async def admin_dashboard_login(request: Request):
    if not _admin_session_key():
        raise HTTPException(status_code=503, detail="Set ADMIN_DASHBOARD_PASSWORD and WEBHOOK_SECRET to enable browser admin")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid login request")
    supplied = str((body or {}).get("password", ""))
    if not secrets.compare_digest(supplied, ADMIN_DASHBOARD_PASSWORD):
        raise HTTPException(status_code=401, detail="Incorrect dashboard password")
    token = _make_admin_session()
    response = JSONResponse({"ok": True})
    response.set_cookie(
        ADMIN_SESSION_COOKIE, token, max_age=ADMIN_SESSION_TTL_SECONDS,
        httponly=True, secure=True, samesite="strict", path="/admin",
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@app.post("/admin/logout")
async def admin_dashboard_logout():
    response = JSONResponse({"ok": True})
    response.delete_cookie(ADMIN_SESSION_COOKIE, path="/admin")
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/admin", response_class=HTMLResponse)
async def admin_dashboard(request: Request):
    if not _admin_session_key():
        return HTMLResponse(_admin_login_html("Browser admin is disabled. Configure ADMIN_DASHBOARD_PASSWORD."), status_code=503)
    page = _admin_dashboard_html() if _valid_admin_session(request) else _admin_login_html()
    response = HTMLResponse(page)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    return response


@app.get("/admin/api/overview")
async def admin_api_overview(request: Request):
    _require_admin_dashboard(request)
    with connect_db() as db:
        customers = db.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
        active_vip = db.execute("SELECT COUNT(*) AS n FROM subscriptions WHERE status='ACTIVE' AND (is_lifetime=1 OR expires_at>?)", (utcnow().isoformat(),)).fetchone()["n"]
        paid_vip_orders = db.execute("SELECT COUNT(*) AS n FROM orders WHERE status='PAID'").fetchone()["n"]
        marketplace_orders = db.execute("SELECT COUNT(*) AS n FROM marketplace_orders").fetchone()["n"]
        vip_rev = db.execute("SELECT COALESCE(SUM(CASE WHEN currency='KES' THEN amount ELSE 0 END),0) AS kes, COALESCE(SUM(CASE WHEN currency<>'KES' THEN amount_usd ELSE 0 END),0) AS usd FROM orders WHERE status='PAID'").fetchone()
        market_rev = db.execute("SELECT COALESCE(SUM(CASE WHEN currency='KES' THEN amount_kes ELSE 0 END),0) AS kes, COALESCE(SUM(CASE WHEN currency<>'KES' THEN amount_usd ELSE 0 END),0) AS usd FROM marketplace_orders WHERE status IN ('PAID','DELIVERED')").fetchone()
        pending_vip = db.execute("SELECT COUNT(*) AS n FROM orders WHERE status='PENDING'").fetchone()["n"]
        pending_market = db.execute("SELECT COUNT(*) AS n FROM marketplace_orders WHERE status IN ('AWAITING_PAYMENT','AWAITING_REVIEW','PAID')").fetchone()["n"]
        open_support = db.execute("SELECT COUNT(*) AS n FROM support_tickets WHERE status='OPEN'").fetchone()["n"]
        queued_matches = db.execute("SELECT COUNT(*) AS n FROM matches WHERE publish_status='QUEUED'").fetchone()["n"]
    return {
        "customers": int(customers or 0), "active_vip": int(active_vip or 0),
        "paid_vip_orders": int(paid_vip_orders or 0), "marketplace_orders": int(marketplace_orders or 0),
        "revenue_kes": float(vip_rev["kes"] or 0), "revenue_usd": float(vip_rev["usd"] or 0),
        "market_revenue_kes": float(market_rev["kes"] or 0), "market_revenue_usd": float(market_rev["usd"] or 0),
        "pending_vip": int(pending_vip or 0), "pending_market": int(pending_market or 0),
        "open_support": int(open_support or 0), "queued_matches": int(queued_matches or 0),
    }


@app.get("/admin/api/customers")
async def admin_api_customers(request: Request):
    _require_admin_dashboard(request)
    with connect_db() as db:
        rows = db.execute(
            """SELECT u.user_id,u.username,u.first_name,u.country,u.is_blocked,
            s.status AS vip_status,s.expires_at AS vip_expires,
            COALESCE((SELECT SUM(o.amount) FROM orders o WHERE o.user_id=u.user_id AND o.status='PAID' AND o.currency='KES'),0)
              + COALESCE((SELECT SUM(m.amount_kes) FROM marketplace_orders m WHERE m.user_id=u.user_id AND m.status IN ('PAID','DELIVERED') AND m.currency='KES'),0) AS spend_kes,
            COALESCE((SELECT SUM(o.amount_usd) FROM orders o WHERE o.user_id=u.user_id AND o.status='PAID' AND o.currency<>'KES'),0)
              + COALESCE((SELECT SUM(m.amount_usd) FROM marketplace_orders m WHERE m.user_id=u.user_id AND m.status IN ('PAID','DELIVERED') AND m.currency<>'KES'),0) AS spend_usd,
            (SELECT MAX(o.created_at) FROM orders o WHERE o.user_id=u.user_id AND o.status='PAID') AS vip_last,
            (SELECT MAX(m.created_at) FROM marketplace_orders m WHERE m.user_id=u.user_id AND m.status IN ('PAID','DELIVERED')) AS market_last
            FROM users u LEFT JOIN subscriptions s ON s.user_id=u.user_id
            ORDER BY u.created_at DESC LIMIT 300"""
        ).fetchall()
    customers = []
    for row in rows:
        d = dict(row)
        d["last_purchase"] = max([x for x in (d.pop("vip_last", None), d.pop("market_last", None)) if x], default=None)
        d["spend_kes"] = float(d["spend_kes"] or 0)
        d["spend_usd"] = float(d["spend_usd"] or 0)
        d["is_blocked"] = bool(d["is_blocked"])
        customers.append(d)
    return {"customers": customers}


@app.post("/admin/api/customers/{user_id}/block")
async def admin_api_customer_block(user_id: int, request: Request):
    _require_admin_dashboard(request)
    try:
        body = await request.json()
        blocked = bool(body.get("blocked"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid customer update")
    with connect_db() as db:
        cur = db.execute("UPDATE users SET is_blocked=? WHERE user_id=?", (1 if blocked else 0, user_id))
        if getattr(cur, "rowcount", 0) == 0:
            raise HTTPException(status_code=404, detail="Customer not found")
    log_audit(int(ADMIN_USER_ID), "DASHBOARD_CUSTOMER_BLOCK" if blocked else "DASHBOARD_CUSTOMER_UNBLOCK", str(user_id))
    return {"ok": True, "blocked": blocked}


@app.get("/admin/api/orders")
async def admin_api_orders(request: Request):
    _require_admin_dashboard(request)
    with connect_db() as db:
        vip = db.execute("SELECT external_ref,user_id,plan,amount,amount_usd,currency,status,created_at,provider FROM orders ORDER BY created_at DESC LIMIT 100").fetchall()
        market = db.execute("SELECT order_ref,user_id,product_name,amount_kes,amount_usd,currency,status,created_at,provider FROM marketplace_orders ORDER BY created_at DESC LIMIT 100").fetchall()
    return {"vip": [dict(x) for x in vip], "marketplace": [dict(x) for x in market]}


@app.get("/admin/api/matches")
async def admin_api_matches(request: Request):
    _require_admin_dashboard(request)
    with connect_db() as db:
        rows = db.execute("SELECT id,tier,match_name,market,tip,odds,match_date,kickoff_time,publish_status,result,competition,confidence,probability,analysis,reasoning,predicted_score FROM matches ORDER BY id DESC LIMIT 100").fetchall()
    return {"matches": [dict(x) for x in rows]}


@app.post("/admin/api/matches")
async def admin_api_add_match(request: Request):
    _require_admin_dashboard(request)
    try:
        body = await request.json()
        tier = str(body.get("tier", "FREE")).upper()
        match_name = str(body.get("match_name", "")).strip()
        market = str(body.get("market", "1X2")).strip() or "1X2"
        tip = str(body.get("tip", "")).strip()
        odds = str(body.get("odds", "")).strip()
        match_date = str(body.get("match_date", "")).strip()
        kickoff_time = str(body.get("kickoff_time", "")).strip()
        competition = str(body.get("competition", "")).strip()[:120]
        confidence = str(body.get("confidence", "")).strip().title()
        analysis = str(body.get("analysis", "")).strip()[:1200]
        reasoning = str(body.get("reasoning", "")).strip()[:2000]
        predicted_score = str(body.get("predicted_score", "")).strip()[:20]
        home_team = str(body.get("home_team", "")).strip()[:100]
        away_team = str(body.get("away_team", "")).strip()[:100]
        probability_raw = str(body.get("probability", "")).strip()
        probability = float(probability_raw) if probability_raw else None
        if confidence not in {"", "Low", "Medium", "High"}:
            raise ValueError("Confidence must be Low, Medium or High")
        if probability is not None and (not 0 <= probability <= 100):
            raise ValueError("Probability must be between 0 and 100")
        # Strictly validate calendar/time values and odds before writing.
        datetime.strptime(match_date, "%Y-%m-%d")
        datetime.strptime(kickoff_time, "%H:%M")
        odd_value = Decimal(odds)
        if not odd_value.is_finite() or odd_value <= 1 or odd_value > 10000:
            raise ValueError("Odds must be greater than 1 and no more than 10000")
        if tier not in {"FREE", "VIP"} or not match_name or not tip:
            raise ValueError("Tier, match and tip are required")
        if len(match_name) > 180 or len(market) > 80 or len(tip) > 80 or len(odds) > 20:
            raise ValueError("One or more fields are too long")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc) or "Invalid prediction details")
    with connect_db() as db:
        match_id = insert_returning_id(
            db,
            "INSERT INTO matches(tier,match_name,market,tip,odds,match_date,kickoff_time,publish_status,result,created_at,competition,confidence,probability,analysis,reasoning,predicted_score,home_team,away_team) VALUES(?,?,?,?,?,?,?,'QUEUED','PENDING',?,?,?,?,?,?,?,?,?)",
            (tier, match_name, market, tip, odds, match_date, kickoff_time, utcnow().isoformat(), competition, confidence, probability, analysis, reasoning, predicted_score, home_team, away_team),
        )
    log_audit(int(ADMIN_USER_ID), "DASHBOARD_MATCH_CREATED", f"#{match_id} {match_name}")
    return {"ok": True, "id": match_id, "publish_status": "QUEUED"}


@app.put("/admin/api/matches/{match_id}")
async def admin_api_update_match(match_id: int, request: Request):
    _require_admin_dashboard(request)
    try:
        body = await request.json()
        fields = {
            "tier": str(body.get("tier", "")).upper(),
            "match_name": str(body.get("match_name", "")).strip(),
            "market": str(body.get("market", "1X2")).strip() or "1X2",
            "tip": str(body.get("tip", "")).strip(),
            "odds": str(body.get("odds", "")).strip(),
            "match_date": str(body.get("match_date", "")).strip(),
            "kickoff_time": str(body.get("kickoff_time", "")).strip(),
            "competition": str(body.get("competition", "")).strip()[:120],
            "confidence": str(body.get("confidence", "")).strip().title(),
            "analysis": str(body.get("analysis", "")).strip()[:1200],
            "reasoning": str(body.get("reasoning", "")).strip()[:2000],
            "predicted_score": str(body.get("predicted_score", "")).strip()[:20],
            "home_team": str(body.get("home_team", "")).strip()[:100],
            "away_team": str(body.get("away_team", "")).strip()[:100],
        }
        raw_probability = str(body.get("probability", "")).strip()
        probability = float(raw_probability) if raw_probability else None
        if fields["tier"] not in {"FREE", "VIP"} or not fields["match_name"] or not fields["tip"]:
            raise ValueError("Tier, match and tip are required")
        if len(fields["match_name"]) > 180 or len(fields["market"]) > 80 or len(fields["tip"]) > 80 or len(fields["odds"]) > 20:
            raise ValueError("One or more fields are too long")
        if fields["confidence"] not in {"", "Low", "Medium", "High"}:
            raise ValueError("Confidence must be Low, Medium or High")
        if probability is not None and (not 0 <= probability <= 100):
            raise ValueError("Probability must be between 0 and 100")
        datetime.strptime(fields["match_date"], "%Y-%m-%d")
        datetime.strptime(fields["kickoff_time"], "%H:%M")
        odd_value = Decimal(fields["odds"])
        if not odd_value.is_finite() or odd_value <= 1 or odd_value > 10000:
            raise ValueError("Odds must be greater than 1 and no more than 10000")
    except Exception as exc:
        raise HTTPException(400, str(exc) or "Invalid prediction details")
    with connect_db() as db:
        cur = db.execute(
            "UPDATE matches SET tier=?,match_name=?,market=?,tip=?,odds=?,match_date=?,kickoff_time=?,competition=?,confidence=?,probability=?,analysis=?,reasoning=?,predicted_score=?,home_team=?,away_team=? WHERE id=?",
            (fields["tier"], fields["match_name"], fields["market"], fields["tip"], fields["odds"], fields["match_date"], fields["kickoff_time"], fields["competition"], fields["confidence"], probability, fields["analysis"], fields["reasoning"], fields["predicted_score"], fields["home_team"], fields["away_team"], match_id),
        )
        if getattr(cur, "rowcount", 0) == 0:
            raise HTTPException(404, "Prediction not found")
    log_audit(int(ADMIN_USER_ID or 0), "DASHBOARD_MATCH_UPDATED", f"#{match_id} {fields['match_name']}")
    return {"ok": True, "id": match_id, "message": "Prediction details updated. Existing publication state and result were preserved."}


@app.post("/admin/api/matches/{match_id}/result")
async def admin_api_match_result(match_id: int, request: Request):
    _require_admin_dashboard(request)
    try:
        body = await request.json()
        result = str(body.get("result", "")).upper()
        if result not in {"PENDING", "WON", "LOST", "VOID"}:
            raise ValueError("Result must be PENDING, WON, LOST or VOID")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc) or "Invalid result")
    with connect_db() as db:
        cur = db.execute("UPDATE matches SET result=? WHERE id=?", (result, match_id))
        if getattr(cur, "rowcount", 0) == 0:
            raise HTTPException(status_code=404, detail="Prediction not found")
    log_audit(int(ADMIN_USER_ID), "DASHBOARD_MATCH_RESULT", f"#{match_id} => {result}")
    return {"ok": True, "id": match_id, "result": result}


@app.get("/admin/api/products")
async def admin_api_products(request: Request):
    _require_admin_dashboard(request)
    with connect_db() as db:
        rows = db.execute("SELECT id,name,category,price_kes,price_usd,delivery_mode,is_active FROM marketplace_products ORDER BY id DESC LIMIT 200").fetchall()
    return {"products": [dict(x) for x in rows]}


@app.post("/admin/api/products/{product_id}/active")
async def admin_api_product_active(product_id: int, request: Request):
    _require_admin_dashboard(request)
    try:
        body = await request.json()
        active = bool(body.get("active"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid product update")
    with connect_db() as db:
        cur = db.execute("UPDATE marketplace_products SET is_active=? WHERE id=?", (1 if active else 0, product_id))
        if getattr(cur, "rowcount", 0) == 0:
            raise HTTPException(status_code=404, detail="Product not found")
    log_audit(int(ADMIN_USER_ID), "DASHBOARD_PRODUCT_ACTIVATED" if active else "DASHBOARD_PRODUCT_DEACTIVATED", str(product_id))
    return {"ok": True, "active": active}


@app.get("/admin/export/customers")
async def admin_export_customers(request: Request):
    _require_admin_dashboard(request)
    with connect_db() as db:
        rows = db.execute("SELECT user_id,username,first_name,country,currency,is_blocked,created_at FROM users ORDER BY created_at DESC").fetchall()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["user_id","username","first_name","country","currency","is_blocked","created_at"])
    for row in rows:
        writer.writerow([row[k] for k in ("user_id","username","first_name","country","currency","is_blocked","created_at")])
    response = PlainTextResponse(output.getvalue(), media_type="text/csv")
    response.headers["Content-Disposition"] = 'attachment; filename="prime_tips_customers.csv"'
    response.headers["Cache-Control"] = "no-store"
    return response


@app.post("/telegram")
async def telegram_webhook(request: Request):
    secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not secrets.compare_digest(secret, WEBHOOK_SECRET):
        raise HTTPException(status_code=403, detail="Unauthorized")
    update = await request.json()
    update_id = update.get("update_id") if isinstance(update, dict) else None
    if not isinstance(update_id, int):
        raise HTTPException(status_code=400, detail="Missing Telegram update_id")
    try:
        with connect_db() as db:
            db.execute(
                "INSERT INTO telegram_update_queue(update_id,payload,status,attempts,received_at) "
                "VALUES(?,?,'PENDING',0,?) ON CONFLICT(update_id) DO NOTHING",
                (update_id, json.dumps(update, separators=(",", ":")), utcnow().isoformat()),
            )
    except Exception:
        log.exception("Could not persist Telegram update %s", update_id)
        raise HTTPException(status_code=503, detail="Update could not be safely queued")
    telegram_queue_wakeup.set()
    return {"ok": True}


@app.post("/payhero/callback")
async def payhero_callback(request: Request):
    try:
        await process_payhero_callback(await request.json())
    except Exception:
        log.exception("PayHero callback failed")
        raise HTTPException(status_code=503, detail="Verification failed")
    return {"ok": True}


@app.api_route("/cryptapi/callback", methods=["GET", "POST"])
async def cryptapi_callback(request: Request):
    qp = dict(request.query_params)
    er, nonce = qp.get("order_ref", ""), qp.get("nonce", "")
    if not er or not nonce:
        return PlainTextResponse("missing params", status_code=400)
    with connect_db() as db:
        order = db.execute("SELECT * FROM orders WHERE external_ref=?", (er,)).fetchone()
    if not order or not order["callback_nonce"] or not secrets.compare_digest(nonce, order["callback_nonce"]):
        return PlainTextResponse("unauthorized", status_code=403)
    if order["status"] == "PAID":
        return PlainTextResponse("*ok*")
    bd = dict(qp)
    if request.method == "POST":
        try:
            if "application/json" in request.headers.get("content-type", ""):
                j = await request.json()
                if isinstance(j, dict):
                    bd.update(j)
            else:
                bd.update(dict(await request.form()))
        except Exception:
            pass
    try:
        res = await verify_cryptapi_order_via_logs(order)
        if res == "PENDING_CONFIRMATION" and str(bd.get("pending", "1")) in ("0", "false", "False"):
            await asyncio.sleep(1.5)
            res = await verify_cryptapi_order_via_logs(order)
        if res == "NO_TX" and bd.get("txid_in"):
            # The callback nonce authenticates the order reference, not the payment.
            # Wait for the matching provider log record before granting access.
            return PlainTextResponse("verification pending", status_code=503)
    except Exception:
        return PlainTextResponse("retry", status_code=503)
    return PlainTextResponse("*ok*")


@app.api_route("/.well-known/cryptapi-verification.txt", methods=["GET", "HEAD"])
async def cryptapi_wellknown_verify():
    if not CRYPTAPI_VERIFY_FILE_CONTENT:
        # Never publish a baked-in verification token. Configure the provider-issued
        # value through CRYPTAPI_VERIFY_FILE_CONTENT before enabling domain checks.
        raise HTTPException(status_code=404, detail="CryptAPI domain verification is not configured")
    return PlainTextResponse(CRYPTAPI_VERIFY_FILE_CONTENT, status_code=200)


if CRYPTAPI_VERIFY_FILE_NAME and CRYPTAPI_VERIFY_FILE_CONTENT:
    ep = "/" + CRYPTAPI_VERIFY_FILE_NAME.lstrip("/")
    if ep != "/.well-known/cryptapi-verification.txt":
        @app.api_route(ep, methods=["GET", "HEAD"])
        async def cryptapi_domain_verify_file():
            return PlainTextResponse(CRYPTAPI_VERIFY_FILE_CONTENT, status_code=200)


# ---------------------------------------------------------------------------
# PRIME TIPS EMPIRE WEBSITE PAYMENTS — additive Firebase-authenticated API.
# This block is isolated from Telegram reactions and existing bot handlers.
# ---------------------------------------------------------------------------

PTE_ADMIN_EMAILS = {x.strip().lower() for x in env_str("ADMIN_FIREBASE_EMAILS", "samtazan@gmail.com").split(",") if x.strip()}
PTE_WA_GRAPH_VERSION = env_str("WHATSAPP_GRAPH_VERSION", "v22.0")


def _pte_verified_firebase_claims(request: Request):
    header = request.headers.get("Authorization", "")
    if not header.lower().startswith("bearer "):
        raise HTTPException(401, "Please sign in.")
    token = header.split(" ", 1)[1].strip()
    try:
        try:
            from google.auth.transport.requests import Request as GoogleAuthRequest
            from google.oauth2 import id_token as google_id_token
        except ImportError as exc:
            log.exception("Firebase verification dependency is missing. Install google-auth[requests] in the Render service environment.")
            raise HTTPException(503, "Firebase sign-in verification is not installed on the payment server. Please contact the administrator.") from exc
        claims = google_id_token.verify_firebase_token(token, GoogleAuthRequest(), audience=FIREBASE_PROJECT_ID)
        if not claims.get("email_verified"):
            uid = str(claims.get("sub") or claims.get("user_id") or claims.get("uid") or "").strip()
            email = str(claims.get("email") or "").strip().lower()
            with connect_db() as db:
                verified = db.execute("SELECT email FROM web_email_verified_users WHERE firebase_uid=?", (uid,)).fetchone() if uid else None
            if not verified or verified["email"].lower() != email:
                raise HTTPException(403, "Enter the email verification code before using this feature.")
        return claims
    except HTTPException:
        raise
    except Exception as exc:
        log.exception("Firebase token validation failed (%s): %s", type(exc).__name__, exc)
        raise HTTPException(401, "Your sign-in could not be verified. Please sign out, sign in again, and retry.")


def _pte_require_admin(request: Request):
    claims = _pte_verified_firebase_claims(request)
    email = str(claims.get("email") or "").strip().lower()
    if not email or email not in PTE_ADMIN_EMAILS:
        raise HTTPException(403, "Administrator access is restricted.")
    user = _firebase_bearer_user(request)
    if not user:
        raise HTTPException(401, "Please sign in again.")
    return user, email


def _pte_admin_setting(key, default=""):
    return get_setting("pte_" + key, default)


def _pte_set_admin_setting(key, value):
    set_setting("pte_" + key, value if isinstance(value, str) else json.dumps(value, separators=(",", ":")))


def _pte_crypto_name(ticker):
    coins, _ = _cryptapi_catalog_cache.get("coins", {}), _cryptapi_catalog_cache.get("networks", {})
    return (coins.get(ticker) or {}).get("name") or ticker.upper()


async def _pte_blessed_sms_send(message):
    """Send a private owner alert after a purchase is confirmed."""
    api_key = env_str("BLESSED_SMS_API_KEY")
    sender_id = env_str("BLESSED_SMS_SENDER_ID")
    recipient = env_str("BLESSED_SMS_ADMIN_PHONE", "+254793859001")
    endpoint = env_str(
        "BLESSED_SMS_API_URL",
        "https://sms.blessedtexts.com/api/sms/v1/sendsms",
    )
    if not api_key or not sender_id or not recipient:
        log.info("Blessed SMS alert skipped: credentials or recipient not configured")
        return {"status": "not_configured"}
    recipient = re.sub(r"\D", "", recipient)
    if recipient.startswith("0"):
        recipient = "254" + recipient[1:]
    elif recipient.startswith("+"):
        recipient = recipient[1:]
    payload = {
        "api_key": api_key,
        "message": str(message)[:900],
        "phone": recipient,
        "sender_id": sender_id,
    }
    try:
        response = await (await get_http()).post(endpoint, json=payload, timeout=20)
        body = response.text[:500]
        if response.status_code >= 300:
            log.warning("Blessed SMS provider rejected owner alert (HTTP %s): %s", response.status_code, body)
            return {"status": "failed", "http_status": response.status_code}
        try:
            data = response.json()
        except Exception:
            data = {"response": body}
        log.info("Blessed SMS owner alert submitted (HTTP %s)", response.status_code)
        return {"status": "sent", "provider_response": data}
    except Exception:
        log.exception("Blessed SMS owner alert failed")
        return {"status": "failed"}


async def _pte_whatsapp_send(text_message):
    token = env_str("WHATSAPP_ACCESS_TOKEN")
    phone_id = env_str("WHATSAPP_PHONE_NUMBER_ID")
    recipient = _pte_admin_setting("whatsapp_recipient", env_str("WHATSAPP_ADMIN_NUMBER"))
    enabled = _pte_admin_setting("whatsapp_enabled", "0") == "1"
    if not enabled:
        return {"status": "disabled"}
    if not token or not phone_id or not recipient:
        return {"status": "not_configured"}
    recipient = re.sub(r"\D", "", recipient)
    if recipient.startswith("0"):
        recipient = "254" + recipient[1:]
    if recipient.startswith("+"):
        recipient = recipient[1:]
    template_name = env_str("WHATSAPP_TEMPLATE_NAME")
    if template_name:
        payload = {"messaging_product": "whatsapp", "to": recipient, "type": "template", "template": {"name": template_name, "language": {"code": env_str("WHATSAPP_TEMPLATE_LANGUAGE", "en_US")}, "components": [{"type": "body", "parameters": [{"type": "text", "text": str(text_message)[:900]}]}]}}
    else:
        payload = {"messaging_product": "whatsapp", "to": recipient, "type": "text", "text": {"preview_url": False, "body": str(text_message)[:3500]}}
    try:
        response = await (await get_http()).post(
            f"https://graph.facebook.com/{PTE_WA_GRAPH_VERSION}/{phone_id}/messages",
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
            json=payload, timeout=18,
        )
        data = response.json() if "json" in response.headers.get("content-type", "") else {}
        if response.status_code >= 300:
            log.warning("WhatsApp Cloud API rejected notification: %s", str(data)[:500])
            return {"status": "failed", "detail": str(data)[:300]}
        return {"status": "sent", "message_id": ((data.get("messages") or [{}])[0]).get("id")}
    except Exception as exc:
        log.exception("WhatsApp notification failed")
        return {"status": "failed", "detail": str(exc)[:300]}


def _pte_activate_web_vip(db, order, note=""):
    now = utcnow()
    current = db.execute("SELECT * FROM web_entitlements WHERE web_user_id=?", (order["web_user_id"],)).fetchone()
    already_lifetime = bool(current and current["is_lifetime"])
    base = parse_utc(current["expires_at"]) if current and parse_utc(current["expires_at"]) > now else now
    lifetime = 1 if int(order["days"]) >= 36500 or already_lifetime else 0
    expiry = "9999-12-31T23:59:59+00:00" if lifetime else (base + timedelta(days=int(order["days"]))).isoformat()
    db.execute("INSERT INTO web_entitlements(web_user_id,plan,expires_at,is_lifetime,updated_at) VALUES(?,?,?,?,?) ON CONFLICT(web_user_id) DO UPDATE SET plan=excluded.plan,expires_at=excluded.expires_at,is_lifetime=excluded.is_lifetime,updated_at=excluded.updated_at", (order["web_user_id"], order["plan"], expiry, lifetime, now.isoformat()))
    linked = db.execute("SELECT telegram_user_id FROM web_users WHERE id=?", (order["web_user_id"],)).fetchone()
    if linked and linked["telegram_user_id"]:
        db.execute("INSERT INTO subscriptions(user_id,plan,expires_at,status,is_lifetime,reminded,manual_grant,grace_until) VALUES(?,?,?,'ACTIVE',?,0,1,NULL) ON CONFLICT(user_id) DO UPDATE SET plan=excluded.plan,expires_at=excluded.expires_at,status='ACTIVE',is_lifetime=excluded.is_lifetime,reminded=0,manual_grant=1,grace_until=NULL", (linked["telegram_user_id"], order["plan"], expiry, lifetime))
    return expiry


@app.post("/api/crypto/intent")
async def pte_crypto_intent(request: Request):
    user = _web_user(request)
    if not user:
        raise HTTPException(401, "Sign in before starting a payment.")
    body = await request.json()
    plan_name = str(body.get("plan") or "").strip()
    ticker = str(body.get("currency_id") or "").strip().lower()
    with connect_db() as db:
        plan = db.execute("SELECT name,title,price,days,is_lifetime FROM plans WHERE name=?", (plan_name,)).fetchone()
    if not plan or int(plan["price"]) < 1:
        raise HTTPException(400, "That VIP package is unavailable.")
    wallet = get_wallet_for_ticker(ticker)
    if not wallet:
        raise HTTPException(400, "This cryptocurrency network is not enabled by the administrator.")
    amount_usd = country_amount_to_usd(float(plan["price"]), "KES")
    if not amount_usd or amount_usd <= 0:
        await refresh_exchange_rates(force=True)
        amount_usd = country_amount_to_usd(float(plan["price"]), "KES")
    if not amount_usd or amount_usd <= 0:
        raise HTTPException(503, "Currency conversion is temporarily unavailable. Please try again later.")
    client = await get_http()
    try:
        convert = (await client.get(f"{CRYPTAPI_URL}/{ticker}/convert/", params={"value": f"{amount_usd:.2f}", "from": "USD"}, timeout=15)).json()
        if convert.get("status") == "error" or not convert.get("value_coin"):
            raise RuntimeError(convert.get("error") or "Conversion failed")
        coin_amount = float(convert["value_coin"])
        nonce = secrets.token_hex(12)
        ref = "PTEWEBCR" + secrets.token_hex(6).upper()
        callback = f"{get_cryptapi_callback_base()}/cryptapi/web-callback?{urlencode({'order_ref': ref, 'nonce': nonce})}"
        confirmations = int(get_setting("cryptapi_confirmations", "1") or "1")
        created = (await client.get(f"{CRYPTAPI_URL}/{ticker}/create/", params={"callback": callback, "address": wallet, "pending": "1", "confirmations": str(confirmations), "post": "1"}, timeout=18)).json()
        if created.get("status") == "error" or not created.get("address_in"):
            raise RuntimeError(created.get("error") or "Could not create a deposit address")
    except Exception as exc:
        log.exception("Website crypto intent creation failed")
        raise HTTPException(502, "Could not create a cryptocurrency payment. Please try again.")
    coin_name = _pte_crypto_name(ticker)
    days = 36500 if plan["is_lifetime"] else int(plan["days"])
    with connect_db() as db:
        db.execute("INSERT INTO web_crypto_orders(external_ref,web_user_id,email,plan,amount_kes,days,ticker,coin_name,wallet_address,amount_coin,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,'PENDING',?)", (ref, user["id"], user["email"], plan_name, int(plan["price"]), days, ticker, coin_name, created["address_in"], f"{coin_amount:.12f}".rstrip("0").rstrip("."), utcnow().isoformat()))
        db.execute("INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", ("pte_crypto_nonce_" + ref, nonce))
    qr_data = ""
    try:
        qr_response = (await client.get(f"{CRYPTAPI_URL}/{ticker}/qrcode/", params={"address": created["address_in"], "value": f"{coin_amount:.12f}", "size": "512"}, timeout=15)).json()
        if qr_response.get("qr_code"):
            qr_data = "data:image/png;base64," + str(qr_response["qr_code"])
    except Exception:
        pass
    return {"reference": ref, "address": created["address_in"], "walletAddress": created["address_in"], "amount": f"{coin_amount:.12f}".rstrip("0").rstrip("."), "amountCrypto": f"{coin_amount:.12f}".rstrip("0").rstrip("."), "currency": coin_name, "network": ticker.upper(), "amountKsh": int(plan["price"]), "plan": plan["title"] or plan_name, "qrSvg": qr_data, "proofPath": f"crypto-proofs/{user['firebase_uid']}/{ref}.jpg", "minConfirmations": int(get_setting("cryptapi_confirmations", "1") or "1"), "instructions": "Send the exact amount to this address, then submit your transaction hash and screenshot for administrator review."}


@app.get("/api/crypto/intent/{reference}")
async def pte_crypto_intent_status(reference: str, request: Request):
    user = _web_user(request)
    if not user: raise HTTPException(401, "Please sign in.")
    with connect_db() as db:
        row = db.execute("SELECT * FROM web_crypto_orders WHERE external_ref=? AND web_user_id=?", (reference, user["id"])).fetchone()
    if not row: raise HTTPException(404, "Crypto payment not found.")
    return {"reference": row["external_ref"], "address": row["wallet_address"], "walletAddress": row["wallet_address"], "amount": row["amount_coin"], "amountCrypto": row["amount_coin"], "currency": row["coin_name"], "network": row["ticker"].upper(), "amountKsh": row["amount_kes"], "plan": row["plan"], "status": row["status"], "proofPath": f"crypto-proofs/{user['firebase_uid']}/{reference}.jpg", "instructions": "Submit your transaction hash and payment screenshot after sending."}


@app.post("/api/crypto/submit")
async def pte_crypto_submit(request: Request):
    user = _web_user(request)
    if not user: raise HTTPException(401, "Please sign in.")
    body = await request.json()
    ref = str(body.get("reference") or body.get("order_reference") or "").strip()
    txhash = str(body.get("transaction_hash") or "").strip()
    proof = str(body.get("proof_path") or "").strip()
    if not ref or not txhash or not proof or len(txhash) > 220 or len(proof) > 600:
        raise HTTPException(400, "Payment reference, transaction hash and screenshot are required.")
    if not proof.startswith(f"crypto-proofs/{user['firebase_uid']}/"):
        raise HTTPException(400, "Invalid payment screenshot path.")
    with connect_db() as db:
        order = db.execute("SELECT * FROM web_crypto_orders WHERE external_ref=? AND web_user_id=?", (ref, user["id"])).fetchone()
        if not order: raise HTTPException(404, "Crypto payment not found.")
        if order["status"] in ("PAID", "APPROVED"): return {"ok": True, "status": order["status"]}
        db.execute("UPDATE web_crypto_orders SET transaction_hash=?,proof_path=?,status='PENDING_VERIFY',submitted_at=? WHERE external_ref=?", (txhash, proof, utcnow().isoformat(), ref))
    await _pte_whatsapp_send(f"PRIME TIPS EMPIRE — CRYPTO PAYMENT REVIEW\nCustomer: {user['email']}\nPackage: {order['plan']}\nAmount: KES {order['amount_kes']}\nCoin: {order['amount_coin']} {order['coin_name']} ({order['ticker']})\nReference: {ref}\nTransaction: {txhash}\nPlease review in the admin dashboard.")
    return {"ok": True, "status": "PENDING_VERIFY"}


@app.get("/api/admin/vip/settings")
async def pte_admin_vip_settings(request: Request):
    _pte_require_admin(request)
    events = json.loads(_pte_admin_setting("whatsapp_events", "{}") or "{}")
    return {"whatsapp": {"recipientNumber": _pte_admin_setting("whatsapp_recipient", env_str("WHATSAPP_ADMIN_NUMBER")), "enabled": _pte_admin_setting("whatsapp_enabled", "0") == "1", "events": events}, "cryptoConfigured": bool(get_cryptapi_wallets_map()), "whatsappConfigured": bool(env_str("WHATSAPP_ACCESS_TOKEN") and env_str("WHATSAPP_PHONE_NUMBER_ID"))}


@app.get("/api/admin/payments")
async def pte_admin_payments(request: Request, search: str = "", status: str = ""):
    _pte_require_admin(request)
    search = search.strip().lower()[:120]
    rows = []
    with connect_db() as db:
        crypto = db.execute("SELECT * FROM web_crypto_orders ORDER BY created_at DESC LIMIT 300").fetchall()
        mpesa = db.execute("SELECT * FROM web_orders ORDER BY created_at DESC LIMIT 300").fetchall()
        for row in crypto:
            item = {"reference": row["external_ref"], "email": row["email"], "plan": row["plan"], "amountKsh": row["amount_kes"], "paymentMethod": "CRYPTO", "network": row["ticker"].upper(), "walletAddress": row["wallet_address"], "transactionHash": row["transaction_hash"] or "", "transactionReference": row["transaction_hash"] or row["external_ref"], "cryptoProofPath": row["proof_path"] or "", "status": row["status"], "createdAt": row["created_at"], "cryptoSubmittedAt": row["submitted_at"], "internalNote": row["internal_note"], "minConfirmations": int(get_setting("cryptapi_confirmations", "1") or "1")}
            if (not status or item["status"] == status) and (not search or search in json.dumps(item).lower()): rows.append(item)
        for row in mpesa:
            item = {"reference": row["external_ref"], "email": row["email"], "plan": row["plan"], "amountKsh": row["amount"], "paymentMethod": "PAYHERO", "transactionReference": row["mpesa_receipt"] or row["external_ref"], "status": row["status"], "createdAt": row["created_at"], "cryptoProofPath": "", "internalNote": ""}
            if (not status or item["status"] == status) and (not search or search in json.dumps(item).lower()): rows.append(item)
    rows.sort(key=lambda x: x.get("createdAt") or "", reverse=True)
    return rows[:300]


@app.get("/api/admin/vip/subscribers")
async def pte_admin_subscribers(request: Request):
    _pte_require_admin(request)
    with connect_db() as db:
        rows = db.execute("SELECT e.web_user_id,e.plan,e.expires_at,e.is_lifetime,e.updated_at,u.email,u.firebase_uid FROM web_entitlements e JOIN web_users u ON u.id=e.web_user_id ORDER BY e.updated_at DESC LIMIT 500").fetchall()
    now = utcnow()
    return [{"uid": str(r["web_user_id"]), "email": r["email"], "package": r["plan"], "startDate": r["updated_at"], "expiryDate": r["expires_at"], "status": "ACTIVE" if r["is_lifetime"] or parse_utc(r["expires_at"]) > now else "EXPIRED"} for r in rows]


@app.get("/api/admin/vip/analytics")
async def pte_admin_vip_analytics(request: Request):
    _pte_require_admin(request)
    with connect_db() as db:
        users = db.execute("SELECT COUNT(*) AS n FROM web_users").fetchone()["n"]
        paid = db.execute("SELECT COUNT(*) AS n,COALESCE(SUM(amount),0) AS total FROM web_orders WHERE status='PAID'").fetchone()
        crypto = db.execute("SELECT COUNT(*) AS n,COALESCE(SUM(amount_kes),0) AS total FROM web_crypto_orders WHERE status IN ('PAID','APPROVED')").fetchone()
        active = db.execute("SELECT COUNT(*) AS n FROM web_entitlements WHERE is_lifetime=1 OR expires_at> ?", (utcnow().isoformat(),)).fetchone()["n"]
    return {"customers": int(users), "activeSubscribers": int(active), "paidOrders": int(paid["n"])+int(crypto["n"]), "revenueKsh": int(paid["total"])+int(crypto["total"]), "totalRevenueKsh": int(paid["total"])+int(crypto["total"]), "payheroRevenueKsh": int(paid["total"]), "cryptoRevenueKsh": int(crypto["total"])}


@app.get("/api/admin/payments/{reference}/proof")
async def pte_admin_payment_proof(reference: str, request: Request):
    _pte_require_admin(request)
    with connect_db() as db:
        row = db.execute("SELECT proof_path FROM web_crypto_orders WHERE external_ref=?", (reference,)).fetchone()
    if not row or not row["proof_path"]: raise HTTPException(404, "Payment screenshot not found.")
    # The browser obtains a short-lived Firebase Storage download URL using its
    # authenticated Firebase SDK; no public URL or storage credential is exposed.
    return {"proof_path": row["proof_path"]}


@app.post("/api/admin/payments/{reference}/decision")
async def pte_admin_payment_decision(reference: str, request: Request):
    admin, admin_email = _pte_require_admin(request)
    body = await request.json(); action = str(body.get("action") or "").lower(); note = str(body.get("note") or "")[:1000]
    if action not in ("approve", "reject", "request_screenshot", "pending"):
        raise HTTPException(400, "Unsupported payment decision.")
    with connect_db() as db:
        order = db.execute("SELECT * FROM web_crypto_orders WHERE external_ref=?", (reference,)).fetchone()
        if not order: raise HTTPException(404, "Crypto payment not found.")
        if action == "approve":
            if not order["transaction_hash"] or not order["proof_path"]: raise HTTPException(400, "A transaction hash and screenshot are required before approval.")
            _pte_activate_web_vip(db, order)
            db.execute("UPDATE web_crypto_orders SET status='APPROVED',internal_note=?,reviewed_at=? WHERE external_ref=?", (note, utcnow().isoformat(), reference))
        else:
            new_status = {"reject": "REJECTED", "request_screenshot": "PENDING_PROOF", "pending": "PENDING_VERIFY"}[action]
            db.execute("UPDATE web_crypto_orders SET status=?,internal_note=?,reviewed_at=? WHERE external_ref=?", (new_status, note, utcnow().isoformat(), reference))
    log.info("Website crypto payment %s reviewed by %s: %s", reference, admin_email, action)
    return {"ok": True, "status": "APPROVED" if action == "approve" else new_status}


@app.post("/api/admin/vip/subscribers/{uid}/access")
async def pte_admin_set_vip_access(uid: str, request: Request):
    _pte_require_admin(request)
    body = await request.json()
    try: days = int(body.get("days", 0))
    except Exception: days = 0
    if days < 1 or days > 36500: raise HTTPException(400, "Enter a valid VIP duration.")
    with connect_db() as db:
        user = db.execute("SELECT id,email FROM web_users WHERE id=?", (int(uid),)).fetchone()
        if not user: raise HTTPException(404, "Customer not found.")
        order = {"web_user_id": user["id"], "plan": "ADMIN_GRANT", "days": days}
        expiry = _pte_activate_web_vip(db, order)
    return {"ok": True, "expiryDate": expiry}


@app.post("/api/admin/vip/whatsapp")
async def pte_admin_save_whatsapp(request: Request):
    _pte_require_admin(request)
    body = await request.json(); number = re.sub(r"[^0-9+]", "", str(body.get("recipient_number") or ""))
    if number.startswith("0"): number = "+254" + number[1:]
    if number and not re.fullmatch(r"\+?[1-9]\d{7,14}", number): raise HTTPException(400, "Enter a valid international WhatsApp number.")
    _pte_set_admin_setting("whatsapp_recipient", number)
    _pte_set_admin_setting("whatsapp_enabled", "1" if body.get("enabled") else "0")
    _pte_set_admin_setting("whatsapp_events", body.get("events") if isinstance(body.get("events"), dict) else {})
    return {"ok": True, "configured": bool(env_str("WHATSAPP_ACCESS_TOKEN") and env_str("WHATSAPP_PHONE_NUMBER_ID"))}


@app.post("/api/admin/vip/whatsapp/test")
async def pte_admin_test_whatsapp(request: Request):
    _pte_require_admin(request)
    result = await _pte_whatsapp_send("PRIME TIPS EMPIRE: WhatsApp notification test. Your private admin alerts are connected.")
    if result.get("status") != "sent":
        raise HTTPException(503, "WhatsApp is not ready. Configure WhatsApp Cloud API credentials and enable notifications.")
    return result


@app.api_route("/cryptapi/web-callback", methods=["GET", "POST"])
async def pte_crypto_web_callback(request: Request):
    params = dict(request.query_params)
    nonce = str(params.get("nonce") or "")
    reference = str(params.get("order_ref") or "")
    with connect_db() as db:
        order = db.execute("SELECT * FROM web_crypto_orders WHERE external_ref=?", (reference,)).fetchone()
        saved = db.execute("SELECT value FROM app_settings WHERE key=?", ("pte_crypto_nonce_" + reference,)).fetchone()
    if not order or not saved or not nonce or not secrets.compare_digest(nonce, saved["value"]):
        return PlainTextResponse("unauthorized", status_code=403)
    # Never grant VIP based only on a client-provided hash or screenshot. The
    # CryptAPI provider callback is acknowledged, while admin review remains
    # the final activation gate for website crypto orders.
    return PlainTextResponse("*ok*")


@app.post("/api/admin/vip/packages")
async def pte_admin_save_packages(request: Request):
    _pte_require_admin(request)
    body = await request.json()
    packages = body.get("packages") if isinstance(body, dict) else None
    currencies = body.get("cryptoCurrencies") if isinstance(body, dict) else None
    if not isinstance(packages, list) or not packages:
        raise HTTPException(400, "At least one VIP package is required.")
    with connect_db() as db:
        for item in packages[:30]:
            name = str(item.get("name") or "").strip()[:80]
            title = name[:100]
            try: price, days = int(item.get("price", 0)), int(item.get("days", 0))
            except Exception: continue
            if not name or price < 1 or days < 1: continue
            benefits = item.get("benefits", [])
            if not isinstance(benefits, list): benefits = []
            db.execute("INSERT INTO plans(name,title,price,days,benefits,is_lifetime) VALUES(?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET title=excluded.title,price=excluded.price,days=excluded.days,benefits=excluded.benefits,is_lifetime=excluded.is_lifetime", (name,title,price,days,", ".join(str(x)[:100] for x in benefits[:20]),1 if days >= 36500 else 0))
    if isinstance(currencies, list):
        for item in currencies[:40]:
            ticker = re.sub(r"[^a-z0-9]", "", str(item.get("id") or "").lower())
            address = str(item.get("walletAddress") or "").strip()
            if ticker:
                save_cryptapi_wallet(ticker, address if item.get("enabled") else "")
    return {"ok": True}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=int(os.getenv("PORT", "10000")))

