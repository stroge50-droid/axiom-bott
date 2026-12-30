#!/usr/bin/env python3
"""
AXIOM PREMIUM DORK BOT
Python 3.10+
Install: pip install -U python-telegram-bot
Keep dork.txt beside this script (optional; built-in safe seeds are used otherwise).\nBOT_TOKEN, OWNER_IDS and OPENAI_API_KEY are set in YOUR SETTINGS below; never paste keys into chat or source control.

Commands:
  /start                 User menu
  /redeem CODE           Activate a premium key
  /cancel                Cancel current generation
  /genkey 7d             Owner: generate a 7-day key (also 1d, 30d, 90d, 365d, lifetime)
  /keys                  Owner: list active/unredeemed keys
  /revoke CODE           Owner: revoke a key
  /users                 Owner: premium user list
  /admin                 Owner: open admin panel
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import itertools
import json
import urllib.error
import urllib.request
import logging
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import Iterable, Iterator

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatAction
from telegram.error import RetryAfter
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    TypeHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    CallbackQueryHandler,
    filters,
)

# ----------------------------- CONFIG ---------------------------------

# ====== YOUR SETTINGS (edit here). Never share this file. ======
os.environ.update({
    "BOT_TOKEN": "9172815392:AAGBsvoyHE5N5FKW2idTTn20nzzFbQxDLtk",
    "OWNER_IDS": "8883083219",
    "OPENAI_API_KEY": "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",
})

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
# Owners are identified ONLY by numeric ID: a @username can be changed or taken over.
OWNER_IDS = {
    int(part.strip()) for part in os.getenv("OWNER_IDS", "").split(",")
    if part.strip().isdigit()
}
if not BOT_TOKEN or not OWNER_IDS:
    raise SystemExit("Set BOT_TOKEN and OWNER_IDS (your numeric Telegram ID) in bot.py")
SUPPORT_URL = "https://t.me/ItzSidyyX"
LOCKED_TEXT = (
    "🔒 Premium only. Free users have no access.\n"
    f"Buy a key: {SUPPORT_URL}\nThen send /redeem YOUR-KEY"
)

BASE_DIR = Path(__file__).resolve().parent
SOURCE_FILE = BASE_DIR / "dork.txt"
DB_FILE = BASE_DIR / "axiom_premium.sqlite3"
MAX_LINES = 5_000_000
CHUNK_LINES = 100_000
MIN_TITLE_LENGTH = 3
MAX_TITLE_LENGTH = 90
AI_MODEL = os.getenv("OPENAI_MODEL", "").strip() or "gpt-6-luna"
AI_MODELS = {
    "chatgpt": ("OPENAI_API_KEY", "https://api.openai.com/v1/chat/completions", AI_MODEL),
}
AI_MAX_HISTORY = 12
AI_MAX_REPLY_CHARS = 3500
KEYWORDTOOL_API_KEY = os.getenv("KEYWORDTOOL_API_KEY", "").strip()
KEYWORDTOOL_COUNTRY = os.getenv("KEYWORDTOOL_COUNTRY", "BD").strip().upper()
KEYWORDTOOL_LANGUAGE = os.getenv("KEYWORDTOOL_LANGUAGE", "en").strip()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
# httpx logs full request URLs, which contain the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("axiom-premium-bot")

# One running generation per user: user_id -> cancel flag.
JOBS: dict[int, threading.Event] = {}
AI_BUSY: set[int] = set()

# Deliberately restrict output to public product/catalog discovery.
# No credential, account, payment-card, login, private-file, or user-ID queries.
SAFE_DOMAINS = (
    "amazon.com", "walmart.com", "target.com", "ebay.com",
    "etsy.com", "daraz.com", "flipkart.com", "shopify.com",
    "bestbuy.com", "homedepot.com", "ikea.com", "newegg.com",
)
SAFE_SUFFIXES = (
    "product catalog", "official product page", "shopping collection",
    "product listing", "store products", "public catalog",
    "new arrivals", "product reviews", "item details",
)
SAFE_FILETYPES = ("html", "htm", "php", "aspx")
FALLBACK_SEEDS = (
    "gaming laptop", "wireless headphones", "mobile phone accessories",
    "mechanical keyboard", "office chair", "running shoes", "smart watch",
    "camera accessories", "home appliances", "computer monitor",
    "school backpack", "led desk lamp", "gaming mouse", "bookshelf",
)

# ----------------------------- DATABASE -------------------------------

@contextlib.contextmanager
def db() -> Iterator[sqlite3.Connection]:
    """Commit on success, roll back on error, and always close."""
    con = sqlite3.connect(DB_FILE, timeout=30)
    try:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA foreign_keys=ON")
        with con:
            yield con
    finally:
        con.close()


def init_db() -> None:
    with db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS keys (
                code TEXT PRIMARY KEY,
                duration_seconds INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                expires_at INTEGER,
                redeemed_by INTEGER,
                redeemed_at INTEGER,
                revoked INTEGER NOT NULL DEFAULT 0
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS premium_users (
                user_id INTEGER PRIMARY KEY,
                expires_at INTEGER NOT NULL,
                activated_by TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            )
        """)


def is_owner(user_id: int) -> bool:
    return user_id in OWNER_IDS


def get_setting(key: str, default: str = "") -> str:
    with db() as con:
        row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return str(row["value"]) if row else default


def set_setting(key: str, value: str) -> None:
    with db() as con:
        con.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def ai_is_enabled() -> bool:
    return get_setting("ai_enabled", "1") == "1"


def active_provider() -> str:
    provider = get_setting("ai_provider", "chatgpt").lower()
    return provider if provider in AI_MODELS else "chatgpt"


def premium_expiry(user_id: int) -> int | None:
    with db() as con:
        row = con.execute(
            "SELECT expires_at FROM premium_users WHERE user_id=?",
            (user_id,),
        ).fetchone()
    if not row:
        return None
    expiry = int(row["expires_at"])
    if expiry != 0 and expiry <= int(time.time()):
        with db() as con:
            con.execute("DELETE FROM premium_users WHERE user_id=?", (user_id,))
        return None
    return expiry


def has_premium(user_id: int) -> bool:
    return is_owner(user_id) or premium_expiry(user_id) is not None


def recompute_premium(con: sqlite3.Connection, user_id: int) -> None:
    """Rebuild a user's expiry from the keys they redeemed that are still valid."""
    rows = con.execute(
        "SELECT code,duration_seconds,redeemed_at FROM keys "
        "WHERE redeemed_by=? AND revoked=0 ORDER BY redeemed_at, rowid",
        (user_id,),
    ).fetchall()
    expiry, last_code = None, ""
    for row in rows:
        last_code = row["code"]
        if row["duration_seconds"] == 0:
            expiry = 0
            break
        expiry = max(row["redeemed_at"], expiry or 0) + row["duration_seconds"]
    now = int(time.time())
    if expiry is None or (expiry != 0 and expiry <= now):
        con.execute("DELETE FROM premium_users WHERE user_id=?", (user_id,))
    else:
        con.execute(
            "UPDATE premium_users SET expires_at=?, activated_by=?, updated_at=? WHERE user_id=?",
            (expiry, last_code, now, user_id),
        )


def format_duration(seconds: int) -> str:
    if seconds == 0:
        return "Lifetime"
    for size, name in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds % size == 0:
            count = seconds // size
            return f"{count} {name}{'s' if count != 1 else ''}"
    return f"{seconds} seconds"


def parse_duration(value: str) -> int:
    value = value.strip().lower()
    if value in {"lifetime", "life", "permanent"}:
        return 0
    match = re.fullmatch(r"([1-9]\d{0,4})([dhmy])", value)
    if not match:
        raise ValueError("Use 1d, 7d, 30d, 90d, 365d, or lifetime.")
    amount = int(match.group(1))
    unit = match.group(2)
    multiplier = {"d": 86400, "h": 3600, "m": 60, "y": 365 * 86400}[unit]
    seconds = amount * multiplier
    if seconds > 10 * 365 * 86400:
        raise ValueError("Maximum key duration is 10 years.")
    return seconds


def make_key() -> str:
    return "AX-" + secrets.token_urlsafe(18).replace("-", "").replace("_", "")[:24].upper()


def create_key(duration: int) -> str:
    for _ in range(10):
        code = make_key()
        try:
            with db() as con:
                con.execute(
                    "INSERT INTO keys(code,duration_seconds,created_at) VALUES(?,?,?)",
                    (code, duration, int(time.time())),
                )
            return code
        except sqlite3.IntegrityError:
            continue
    raise RuntimeError("Could not create a unique key.")


def redeem_key(user_id: int, code: str) -> tuple[bool, str]:
    code = code.strip().upper()
    now = int(time.time())
    with db() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            "SELECT * FROM keys WHERE code=? AND revoked=0", (code,)
        ).fetchone()
        if not row:
            return False, "Key is invalid, revoked, or already unavailable."
        if row["redeemed_by"] is not None:
            return False, "This key has already been redeemed."
        duration = int(row["duration_seconds"])
        current = con.execute(
            "SELECT expires_at FROM premium_users WHERE user_id=?", (user_id,)
        ).fetchone()
        if current and int(current["expires_at"]) == 0:
            return False, "You already have lifetime access. This key was not used."
        current_expiry = int(current["expires_at"]) if current else 0
        if current_expiry and current_expiry < now:
            current_expiry = 0
        if duration == 0:
            new_expiry = 0
        else:
            new_expiry = max(now, current_expiry) + duration
        con.execute(
            "UPDATE keys SET redeemed_by=?, redeemed_at=?, expires_at=? WHERE code=?",
            (user_id, now, new_expiry, code),
        )
        con.execute(
            """INSERT INTO premium_users(user_id,expires_at,activated_by,updated_at)
               VALUES(?,?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET
                 expires_at=excluded.expires_at,
                 activated_by=excluded.activated_by,
                 updated_at=excluded.updated_at""",
            (user_id, new_expiry, code, now),
        )
    return True, "Lifetime" if new_expiry == 0 else time.strftime(
        "%Y-%m-%d %H:%M UTC", time.gmtime(new_expiry)
    )



# -------------------------- AI / KEYWORDTOOL ----------------------------

def _http_json(url: str, payload: dict, headers: dict[str, str], timeout: int = 60) -> dict:
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = response.read(2_000_000)
    except urllib.error.HTTPError as exc:
        detail = exc.read(4000).decode("utf-8", "replace")
        raise RuntimeError(f"Provider HTTP {exc.code}: {detail[:700]}") from exc
    except OSError as exc:
        raise RuntimeError(f"Provider connection failed: {exc}") from exc
    try:
        result = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("Provider returned invalid JSON.") from exc
    if not isinstance(result, dict):
        raise RuntimeError("Provider returned an unexpected response.")
    return result


def call_ai_provider(provider: str, history: list[dict[str, str]]) -> str:
    provider = provider.lower()
    if provider not in AI_MODELS:
        raise RuntimeError("Unknown AI provider.")
    env_name, endpoint, model = AI_MODELS[provider]
    api_key = os.getenv(env_name, "").strip()
    if not api_key:
        raise RuntimeError(f"{env_name} is not configured on the server.")
    system_prompt = (
        "You are Axiom, a helpful assistant inside a premium Telegram bot. "
        "Be concise, safe, and accurate. Do not claim to perform actions outside chat."
    )
    messages = [{"role": "system", "content": system_prompt}]
    messages.extend({"role": m["role"], "content": m["content"]} for m in history)
    payload = {"model": model, "messages": messages, "max_completion_tokens": 900}
    if model.startswith("gpt-6-luna"):
        payload["reasoning_effort"] = "none"  # fast and cheap chat replies
    result = _http_json(
        endpoint, payload,
        {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    choice = (result.get("choices") or [{}])[0]
    answer = str((choice.get("message") or {}).get("content") or "").strip()
    if not answer:
        raise RuntimeError("AI provider returned an empty response.")
    return answer[:AI_MAX_REPLY_CHARS]


def keywordtool_suggestions(seed: str) -> list[str]:
    if not KEYWORDTOOL_API_KEY:
        raise RuntimeError("KeywordTool API key is not configured. Set KEYWORDTOOL_API_KEY.")
    payload = {
        "apikey": KEYWORDTOOL_API_KEY,
        "keyword": seed[:80],
        "category": "web",
        "country": KEYWORDTOOL_COUNTRY,
        "language": KEYWORDTOOL_LANGUAGE,
        "type": "suggestions",
        "metrics": False,
        "output": "json",
    }
    result = _http_json(
        "https://api.keywordtool.io/v2/search/suggestions/google",
        payload,
        {"Content-Type": "application/json"},
        timeout=45,
    )
    # Keyword Tool response shapes may differ by endpoint/version; normalize defensively.
    raw = result.get("results", result)
    phrases: list[str] = []
    if isinstance(raw, dict):
        for key, value in raw.items():
            if isinstance(value, str):
                phrases.append(value)
            elif isinstance(value, dict):
                phrase = value.get("string") or value.get("keyword") or key
                if isinstance(phrase, str):
                    phrases.append(phrase)
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, str):
                        phrases.append(item)
                    elif isinstance(item, dict):
                        phrase = item.get("string") or item.get("keyword")
                        if isinstance(phrase, str):
                            phrases.append(phrase)
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                phrases.append(item)
            elif isinstance(item, dict):
                phrase = item.get("string") or item.get("keyword")
                if isinstance(phrase, str):
                    phrases.append(phrase)
    seen: set[str] = set()
    clean: list[str] = []
    for phrase in phrases:
        phrase = clean_text(phrase)
        if phrase and phrase not in seen and not BLOCKED_SEED.search(phrase):
            seen.add(phrase)
            clean.append(phrase)
    return clean


# -------------------------- DORK GENERATOR ----------------------------

BLOCKED_SEED = re.compile(
    r"(?:password|passwd|credential|secret|token|session|private.?key|"
    r"api.?key|bank|credit.?card|debit.?card|cvv|cvc|carding|\bcc\b|card.?number|"
    r"login|log.?in|user.?id|username|purchase.?id|payment|billing|"
    r"checkout|account|auth|database|dump|backup|admin|config)",
    re.IGNORECASE,
)


def load_seeds(title: str) -> list[str]:
    title = clean_text(title)
    found: list[str] = []
    seen: set[str] = set()

    def add(candidate: str) -> None:
        candidate = clean_text(candidate)
        if not candidate or len(candidate) < 3 or len(candidate) > 90:
            return
        if BLOCKED_SEED.search(candidate):
            return
        key = candidate.casefold()
        if key not in seen:
            seen.add(key)
            found.append(candidate)

    add(title)
    # dork.txt is a phrase source only. Ignore its URL parameter suffixes,
    # extensions, and all potentially sensitive identifier patterns.
    if SOURCE_FILE.is_file():
        try:
            with SOURCE_FILE.open("r", encoding="utf-8", errors="ignore") as src:
                for line in src:
                    phrase = line.strip().split("?", 1)[0]
                    phrase = re.sub(r"\.[a-z0-9]{2,8}$", "", phrase, flags=re.I)
                    add(phrase)
                    if len(found) >= 6000:
                        break
        except OSError:
            log.exception("Could not read dork.txt")
    for seed in FALLBACK_SEEDS:
        add(seed)
    return found


def clean_text(value: str) -> str:
    value = re.sub(r"[^a-zA-Z0-9\s&'()-]", " ", str(value))
    return re.sub(r"\s+", " ", value).strip().lower()


def safe_name(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", value).strip("_")[:48] or "public_dorks"


def dork_candidates(title: str) -> Iterable[str]:
    seeds = load_seeds(title)
    for seed, domain, suffix, ext in itertools.product(
        seeds, SAFE_DOMAINS, SAFE_SUFFIXES, SAFE_FILETYPES
    ):
        # Search operators are constrained to public retail/catalog pages.
        yield f'site:{domain} "{seed}" "{suffix}" filetype:{ext}'


def generate_dorks(title: str, requested: int, cancel_event: threading.Event) -> tuple[str, list[str], int]:
    workdir = tempfile.mkdtemp(prefix="axiom_dorks_")
    files: list[str] = []
    current = None
    total = 0
    base = safe_name(title)
    try:
        # Seeds, domains, suffixes and types are all unique, so no dedupe table is needed.
        for query in dork_candidates(title):
            if total % 1000 == 0 and cancel_event.is_set():
                break
            if total % CHUNK_LINES == 0:
                if current:
                    current.close()
                path = Path(workdir) / f"{base}_public_dorks_{len(files)+1:03d}.txt"
                current = path.open("w", encoding="utf-8", buffering=1024 * 1024)
                files.append(str(path))
            current.write(query + "\n")
            total += 1
            if total >= requested:
                break
        if current:
            current.close()
        return workdir, files, total
    except Exception:
        if current:
            current.close()
        shutil.rmtree(workdir, ignore_errors=True)
        raise


def keyword_candidates(title: str) -> Iterable[str]:
    """Generate broad, safe topic/product keywords without duplicate phrases."""
    seeds = load_seeds(title)
    modifiers = (
        "best", "top", "latest", "new", "popular", "trending", "premium",
        "budget", "affordable", "professional", "portable", "wireless",
        "compact", "high performance", "2026", "2027", "review",
        "reviews", "comparison", "vs", "price", "cost", "features",
        "specifications", "specs", "buying guide", "user guide",
        "accessories", "replacement parts", "compatible products",
        "online store", "official product", "product catalog",
        "product listing", "new arrivals", "best seller", "top rated",
        "for home", "for office", "for gaming", "for travel",
        "for beginners", "for professionals", "for students",
        "deals", "offers", "discounts", "availability",
        "installation guide", "maintenance guide", "troubleshooting",
        "setup guide", "how to choose", "alternatives",
        "models", "series", "collection", "latest models",
        "features and benefits", "pros and cons", "full review",
        "price comparison", "product details", "shopping guide",
        "online shopping", "store collection", "catalog search",
    )
    seen: set[str] = set()

    # First emit the original topic and modifier/topic combinations.
    for seed in seeds:
        candidates = [seed]
        for modifier in modifiers:
            candidates.extend((f"{modifier} {seed}", f"{seed} {modifier}"))
        words = seed.split()
        if len(words) > 1:
            candidates.extend(
                (f"{words[0]} {modifier} {' '.join(words[1:])}" for modifier in modifiers)
            )
        for phrase in candidates:
            phrase = clean_text(phrase)
            if phrase and phrase not in seen and not BLOCKED_SEED.search(phrase):
                seen.add(phrase)
                yield phrase

    # Then add topic combinations, preserving the user's title as the anchor.
    title_words = clean_text(title).split()
    if title_words:
        for seed in seeds:
            for modifier in modifiers:
                for template in (
                    f"{title} {modifier} {seed}",
                    f"{seed} {modifier} {title}",
                    f"{modifier} {title} {seed}",
                ):
                    phrase = clean_text(template)
                    if phrase and phrase not in seen and not BLOCKED_SEED.search(phrase):
                        seen.add(phrase)
                        yield phrase


def write_keyword_results(title: str, phrases: list[str]) -> tuple[str, list[str], int]:
    workdir = tempfile.mkdtemp(prefix="axiom_keywordtool_")
    base = safe_name(title)
    filepath = Path(workdir) / f"{base}_keywordtool_results.txt"
    try:
        unique = list(dict.fromkeys(clean_text(item) for item in phrases if clean_text(item)))
        filepath.write_text("\n".join(unique) + ("\n" if unique else ""), encoding="utf-8")
        return workdir, [str(filepath)], len(unique)
    except Exception:
        shutil.rmtree(workdir, ignore_errors=True)
        raise


def generate_keywords(title: str, requested: int, cancel_event: threading.Event) -> tuple[str, list[str], int]:
    workdir = tempfile.mkdtemp(prefix="axiom_keywords_")
    files: list[str] = []
    current = None
    total = 0
    base = safe_name(title)
    try:
        for query in keyword_candidates(title):
            if total % 1000 == 0 and cancel_event.is_set():
                break
            if total % CHUNK_LINES == 0:
                if current:
                    current.close()
                path = Path(workdir) / f"{base}_keywords_{len(files)+1:03d}.txt"
                current = path.open("w", encoding="utf-8", buffering=1024 * 1024)
                files.append(str(path))
            current.write(query + "\n")
            total += 1
            if total >= requested:
                break
        if current:
            current.close()
        return workdir, files, total
    except Exception:
        if current:
            current.close()
        shutil.rmtree(workdir, ignore_errors=True)
        raise


# ----------------------------- UI FLOW --------------------------------

def user_status(user_id: int) -> str:
    if is_owner(user_id):
        return "OWNER ACCESS"
    expiry = premium_expiry(user_id)
    if expiry is None:
        return "NO ACTIVE PREMIUM"
    if expiry == 0:
        return "PREMIUM: LIFETIME"
    return "PREMIUM UNTIL " + time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(expiry))


def main_keyboard(user_id: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("🟢 GATE", callback_data="menu_gate"),
         InlineKeyboardButton("🔴 PRICING", callback_data="menu_pricing")],
        [InlineKeyboardButton("🤖 AI CHAT", callback_data="ai_chat"), InlineKeyboardButton("🔵 SUPPORT", url=SUPPORT_URL)],
    ]
    if is_owner(user_id):
        rows.append([InlineKeyboardButton("🔵 ADMIN PANEL", callback_data="admin_home")])
    return InlineKeyboardMarkup(rows)


def cancel_job(user_id: int) -> bool:
    event = JOBS.get(user_id)
    if event:
        event.set()
    return event is not None


async def access_gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs before every handler. Free users can only use /redeem."""
    user, chat = update.effective_user, update.effective_chat
    query, msg = update.callback_query, update.effective_message
    if user is None:
        raise ApplicationHandlerStop
    # Private chats only, so keys and results are never exposed in groups.
    if chat is not None and chat.type != "private":
        if query:
            await query.answer("Use the bot in private chat.", show_alert=True)
        raise ApplicationHandlerStop
    if has_premium(user.id):
        return
    if not query and msg and msg.text:
        if msg.text.split()[0].split("@")[0].lower() == "/redeem":
            return
    context.user_data.clear()
    cancel_job(user.id)
    if query:
        await query.answer("🔒 Premium only. Use /redeem YOUR-KEY", show_alert=True)
    elif msg:
        await msg.reply_text(LOCKED_TEXT)
    raise ApplicationHandlerStop


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.clear()
    msg, user = update.effective_message, update.effective_user
    if not msg or not user:
        return
    await msg.reply_text(
        "⚡ WELCOME TO Aאเσɱ\n\n"
        f"USER ➜ {user.full_name}\n"
        f"USER ID ➜ {user.id}\n"
        f"PLAN ➜ {user_status(user.id)}\n\n"
        "Choose an option below.",
        reply_markup=main_keyboard(user.id),
    )


async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    await query.answer()
    data = query.data or ""

    if data == "ai_chat":
        if not has_premium(user.id):
            await query.message.reply_text("🔒 Premium access required.")
            return
        if not ai_is_enabled():
            await query.message.reply_text("🤖 AI is currently offline. Please check again later.")
            return
        context.user_data.clear()
        await query.message.reply_text(
            f"🤖 AXIOM AI CHAT\nProvider: {active_provider().upper()}\nSend a message to begin."
        )
        return

    if data == "menu_pricing":
        await query.message.reply_text(
            "💎 AXIOM PREMIUM PRICING\n\n"
            "• 7 Days Access — $5\n"
            "• 1 Month Access — $20\n"
            "• Full Access — $75\n\n"
            "After payment, contact support to receive your one-time key.\n"
            "Support: https://t.me/ItzSidyyX"
        )
        return

    if data == "menu_gate":
        if not has_premium(user.id):
            await query.message.reply_text(
                "🔒 Premium access required. Buy a plan, then use /redeem YOUR-KEY."
            )
            return
        context.user_data.clear()
        await query.message.reply_text(
            "🚪 GATE MENU\nChoose your generator:",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔑 KEYWORDS GENERATOR", callback_data="gen_keywords")],
                [InlineKeyboardButton("⚡ UHQ DORK GENERATOR", callback_data="gen_dorks")],
            ]),
        )
        return

    if data in {"gen_keywords", "gen_dorks"}:
        if not has_premium(user.id):
            await query.message.reply_text("🔒 Premium access required. Use /redeem YOUR-KEY.")
            return
        context.user_data.clear()
        context.user_data["step"] = "title"
        context.user_data["mode"] = "keywords" if data == "gen_keywords" else "dorks"
        mode_label = "Keywords Generator" if data == "gen_keywords" else "UHQ Dork Generator"
        await query.message.reply_text(f"⚙️ {mode_label}\nSend your title or topic.")
        return

    if data == "admin_home":
        if not is_owner(user.id):
            await query.message.reply_text("⛔ Owner only.")
            return
        await query.message.reply_text(
            "👑 AXIOM ADMIN PANEL\n\n"
            "Generate customer keys, review issued keys, or inspect premium users.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔑 Generate 7-Day Key", callback_data="key_7d"),
                 InlineKeyboardButton("🔑 Generate 30-Day Key", callback_data="key_30d")],
                [InlineKeyboardButton("🔑 Generate Full-Access Key", callback_data="key_lifetime")],
                [InlineKeyboardButton("📋 View Keys", callback_data="admin_keys"),
                 InlineKeyboardButton("👥 Premium Users", callback_data="admin_users")],
                [InlineKeyboardButton("🤖 AI ON", callback_data="admin_ai_on"), InlineKeyboardButton("🛑 AI OFF", callback_data="admin_ai_off")],
            ]),
        )
        return

    if data.startswith("key_"):
        if not is_owner(user.id):
            await query.message.reply_text("⛔ Owner only.")
            return
        duration_arg = {"key_7d": "7d", "key_30d": "30d", "key_lifetime": "lifetime"}.get(data)
        if not duration_arg:
            return
        code = create_key(parse_duration(duration_arg))
        await query.message.reply_text(
            f"🔑 NEW CUSTOMER KEY\n\n`{code}`\nPlan: {duration_arg}\n"
            "One-time use. Send this key to the buyer.",
            parse_mode="Markdown",
        )
        return

    if data in {"admin_ai_on", "admin_ai_off"}:
        if not is_owner(user.id):
            await query.message.reply_text("⛔ Owner only.")
            return
        enabled = data == "admin_ai_on"
        set_setting("ai_enabled", "1" if enabled else "0")
        note = "" if os.getenv("OPENAI_API_KEY", "").strip() else "\n⚠️ OPENAI_API_KEY is missing in bot.py"
        await query.message.reply_text(("🤖 AI is now ONLINE." + note) if enabled else "🛑 AI is now OFFLINE.")
        return

    if data == "admin_keys":
        if not is_owner(user.id):
            await query.message.reply_text("⛔ Owner only.")
            return
        await keys_cmd(update, context)
        return

    if data == "admin_users":
        if not is_owner(user.id):
            await query.message.reply_text("⛔ Owner only.")
            return
        await users_cmd(update, context)
        return


async def cmds_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, user = update.effective_message, update.effective_user
    if not msg or not user:
        return
    if not is_owner(user.id):
        await msg.reply_text("🔒 [ϟ] Owner only.")
        return
    await msg.reply_text(
        "👑 [ϟ] *Aאเσɱ ADMIN COMMANDS*\n\n"
        "/start — Open main panel\n"
        "/cmds — Show this command list\n"
        "/admin — Open admin panel\n"
        "/genkey 7d — Create 7-day key\n"
        "/genkey 30d — Create 30-day key\n"
        "/genkey lifetime — Create full-access key\n"
        "/keys — View issued keys\n"
        "/users — View premium users\n"
        "/revoke KEY — Revoke a key\n"
        "/redeem KEY — Redeem premium access\n"
        "/cancel — Cancel current generation\n"
        "/ai on|off|status — Owner AI switch\n"
        "/model chatgpt — Set the only AI provider",
        parse_mode="Markdown",
    )


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, user = update.effective_message, update.effective_user
    if not msg or not user:
        return
    if not is_owner(user.id):
        await msg.reply_text("Owner only.")
        return
    await msg.reply_text(
        "👑 AXIOM ADMIN PANEL",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🔑 Generate 7-Day Key", callback_data="key_7d"),
             InlineKeyboardButton("🔑 Generate 30-Day Key", callback_data="key_30d")],
            [InlineKeyboardButton("🔑 Generate Full-Access Key", callback_data="key_lifetime")],
            [InlineKeyboardButton("📋 View Keys", callback_data="admin_keys"),
             InlineKeyboardButton("👥 Premium Users", callback_data="admin_users")],
            [InlineKeyboardButton("🤖 AI ON", callback_data="admin_ai_on"),
             InlineKeyboardButton("🛑 AI OFF", callback_data="admin_ai_off")],
        ]),
    )


async def ai_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, user = update.effective_message, update.effective_user
    if not msg or not user:
        return
    if not is_owner(user.id):
        await msg.reply_text("⛔ Owner only. AI switch is controlled by the owner.")
        return
    if not context.args or context.args[0].lower() not in {"on", "off", "status"}:
        await msg.reply_text("Usage: /ai on | /ai off | /ai status")
        return
    action = context.args[0].lower()
    if action == "status":
        await msg.reply_text(
            f"AI: {'ONLINE' if ai_is_enabled() else 'OFFLINE'}\nProvider: {active_provider().upper()}"
        )
        return
    set_setting("ai_enabled", "1" if action == "on" else "0")
    await msg.reply_text("🤖 AI ONLINE." if action == "on" else "🛑 AI OFFLINE.")


async def model_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, user = update.effective_message, update.effective_user
    if not msg or not user:
        return
    if not is_owner(user.id):
        await msg.reply_text("⛔ Owner only.")
        return
    if not context.args:
        await msg.reply_text("ChatGPT is the only available AI provider. Usage: /model chatgpt")
        return
    provider = context.args[0].lower()
    if provider != "chatgpt":
        await msg.reply_text("Only ChatGPT is enabled. Use /model chatgpt.")
        return
    set_setting("ai_provider", provider)
    await msg.reply_text(f"✅ AI provider changed to {provider.upper()}.")


async def redeem(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, user = update.effective_message, update.effective_user
    if not msg or not user:
        return
    if not context.args:
        await msg.reply_text("Usage: /redeem YOUR-KEY")
        return
    ok, detail = redeem_key(user.id, context.args[0])
    if ok:
        await msg.reply_text(f"✅ Premium activated!\nExpires: {detail}\nSend /start.")
    else:
        await msg.reply_text(f"❌ {detail}")


async def genkey(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, user = update.effective_message, update.effective_user
    if not msg or not user or not is_owner(user.id):
        if msg:
            await msg.reply_text("Owner only.")
        return
    if not context.args:
        await msg.reply_text("Usage: /genkey 7d | 30d | 90d | 365d | lifetime")
        return
    try:
        duration = parse_duration(context.args[0])
        code = create_key(duration)
    except ValueError as exc:
        await msg.reply_text(str(exc))
        return
    except Exception:
        log.exception("Key creation failed")
        await msg.reply_text("Key creation failed; check server logs.")
        return
    duration_label = format_duration(duration)
    await msg.reply_text(
        "🔑 PREMIUM KEY CREATED\n"
        f"Key: `{code}`\n"
        f"Duration: {duration_label}\n"
        "Status: unused",
        parse_mode="Markdown",
    )


async def keys_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, user = update.effective_message, update.effective_user
    if not msg or not user or not is_owner(user.id):
        if msg:
            await msg.reply_text("Owner only.")
        return
    with db() as con:
        rows = con.execute(
            """SELECT code,duration_seconds,redeemed_by,revoked
               FROM keys ORDER BY created_at DESC LIMIT 40"""
        ).fetchall()
    if not rows:
        await msg.reply_text("No keys created yet.")
        return
    lines = ["🔐 RECENT KEYS"]
    for row in rows:
        duration = format_duration(row["duration_seconds"])
        status = "REVOKED" if row["revoked"] else (
            f'USED by {row["redeemed_by"]}' if row["redeemed_by"] else "UNUSED"
        )
        lines.append(f'{row["code"]} | {duration} | {status}')
    await msg.reply_text("\n".join(lines))


async def revoke(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, user = update.effective_message, update.effective_user
    if not msg or not user or not is_owner(user.id):
        if msg:
            await msg.reply_text("Owner only.")
        return
    if not context.args:
        await msg.reply_text("Usage: /revoke KEY")
        return
    code = context.args[0].upper()
    with db() as con:
        row = con.execute("SELECT redeemed_by FROM keys WHERE code=?", (code,)).fetchone()
        if row:
            con.execute("UPDATE keys SET revoked=1 WHERE code=?", (code,))
            if row["redeemed_by"] is not None:
                recompute_premium(con, row["redeemed_by"])
    if not row:
        await msg.reply_text("Key not found.")
        return
    if row["redeemed_by"] is not None and not has_premium(row["redeemed_by"]):
        cancel_job(row["redeemed_by"])
    await msg.reply_text("✅ Key revoked; access from this key removed.")


async def users_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, user = update.effective_message, update.effective_user
    if not msg or not user or not is_owner(user.id):
        if msg:
            await msg.reply_text("Owner only.")
        return
    now = int(time.time())
    with db() as con:
        rows = con.execute(
            "SELECT user_id,expires_at FROM premium_users ORDER BY updated_at DESC LIMIT 100"
        ).fetchall()
    if not rows:
        await msg.reply_text("No premium users.")
        return
    lines = ["👑 PREMIUM USERS"]
    for row in rows:
        expiry = int(row["expires_at"])
        label = "LIFETIME" if expiry == 0 else (
            "EXPIRED" if expiry <= now else time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(expiry))
        )
        lines.append(f'{row["user_id"]} | {label}')
    await msg.reply_text("\n".join(lines))


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, user = update.effective_message, update.effective_user
    if not msg or not user:
        return
    running = cancel_job(user.id)
    context.user_data.clear()
    await msg.reply_text("🛑 Stopping your generation." if running else "Cancelled. Send /start to begin again.")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, user = update.effective_message, update.effective_user
    if not msg or not user or not msg.text or not has_premium(user.id):
        return
    step = context.user_data.get("step")
    if step == "quantity":
        await handle_quantity(update, context)
    elif step == "title":
        title = clean_text(msg.text)
        if not MIN_TITLE_LENGTH <= len(title) <= MAX_TITLE_LENGTH:
            await msg.reply_text(
                f"Enter an English title, {MIN_TITLE_LENGTH}-{MAX_TITLE_LENGTH} characters."
            )
        elif BLOCKED_SEED.search(title):
            await msg.reply_text("⛔ This topic is not allowed. Send a product or general topic.")
        else:
            context.user_data.update(title=title, step="quantity")
            await msg.reply_text(
                f"Title: {title}\n\nHow many lines? (1–{MAX_LINES:,})\n"
                "Example: 5000, 25000, 100000"
            )
    else:
        await handle_ai_chat(update, context)


async def handle_ai_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, user = update.effective_message, update.effective_user
    if not ai_is_enabled():
        await msg.reply_text("🤖 AI is offline. Use /start for the premium menu.")
        return
    if user.id in AI_BUSY:
        await msg.reply_text("⏳ Please wait for the previous answer.")
        return
    AI_BUSY.add(user.id)
    try:
        history = context.user_data.get("ai_history", [])
        request = (history + [{"role": "user", "content": msg.text[:4000]}])[-AI_MAX_HISTORY:]
        await context.bot.send_chat_action(chat_id=msg.chat_id, action=ChatAction.TYPING)
        try:
            answer = await asyncio.to_thread(call_ai_provider, active_provider(), request)
        except Exception as exc:
            log.warning("AI request failed: %s", exc)
            # Provider errors can contain account details: only the owner sees them.
            detail = str(exc)[:500] if is_owner(user.id) else "Please try again later."
            await msg.reply_text(f"⚠️ AI request failed. {detail}")
            return
        context.user_data["ai_history"] = (
            request + [{"role": "assistant", "content": answer}]
        )[-AI_MAX_HISTORY:]
        await msg.reply_text(answer)
    finally:
        AI_BUSY.discard(user.id)


async def handle_quantity(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, user = update.effective_message, update.effective_user
    try:
        amount = int(msg.text.replace(",", "").replace("_", "").strip())
    except ValueError:
        await msg.reply_text("Enter a whole number, e.g. 5000.")
        return
    if not 1 <= amount <= MAX_LINES:
        await msg.reply_text(f"Quantity must be between 1 and {MAX_LINES:,}.")
        return
    if user.id in JOBS:
        await msg.reply_text("A generation is already running. Use /cancel to stop it.")
        return
    title = context.user_data.get("title", "public_dorks")
    mode = context.user_data.get("mode", "dorks")
    context.user_data.pop("step", None)
    cancel_event = JOBS[user.id] = threading.Event()
    # Background task, so /cancel and other users are not blocked.
    context.application.create_task(
        run_generation(update, context, title, mode, amount, cancel_event), update=update
    )


async def send_file(msg, filepath: str, caption: str) -> None:
    for attempt in range(5):
        try:
            with open(filepath, "rb") as handle:
                await msg.reply_document(
                    document=handle, filename=Path(filepath).name,
                    caption=caption, parse_mode="HTML",
                    read_timeout=300, write_timeout=300, connect_timeout=60,
                )
            return
        except RetryAfter as exc:  # Telegram flood limit
            if attempt == 4:
                raise
            delay = exc.retry_after
            await asyncio.sleep(getattr(delay, "total_seconds", lambda: delay)() + 1)


async def run_generation(update: Update, context: ContextTypes.DEFAULT_TYPE,
                         title: str, mode: str, amount: int,
                         cancel_event: threading.Event) -> None:
    msg, user = update.effective_message, update.effective_user
    status, workdir = None, None

    def stopped() -> bool:
        return cancel_event.is_set() or not has_premium(user.id)

    try:
        status = await msg.reply_text("⏱️ [ϟ] Generating... please wait.")
        await context.bot.send_chat_action(chat_id=msg.chat_id, action=ChatAction.UPLOAD_DOCUMENT)
        if mode == "keywords":
            phrases = []
            if KEYWORDTOOL_API_KEY:
                try:
                    phrases = await asyncio.to_thread(keywordtool_suggestions, title)
                except RuntimeError as exc:
                    log.warning("KeywordTool failed, using local generator: %s", exc)
            if phrases:
                workdir, files, total = await asyncio.to_thread(write_keyword_results, title, phrases[:amount])
            else:
                workdir, files, total = await asyncio.to_thread(generate_keywords, title, amount, cancel_event)
        else:
            workdir, files, total = await asyncio.to_thread(generate_dorks, title, amount, cancel_event)
        if stopped():
            await status.edit_text("🛑 Generation cancelled.")
            return
        if total == 0:
            await status.edit_text("Nothing could be generated for this title.")
            return
        for index, filepath in enumerate(files, 1):
            if stopped():
                await status.edit_text("🛑 Generation cancelled.")
                return
            caption = (
                f"[ϟ] Aאเσɱ {'𝙆𝙀𝙔𝙒𝙊𝙍𝘿𝙎' if mode == 'keywords' else '𝙋𝙐𝘽𝙇𝙄𝘾 𝘿𝙊𝙍𝙆'} 𝙁𝙄𝙇𝙀\n\n"
                f"[ϟ] <b>Ti𝐓𝐋𝐄</b>: {html.escape(title)}\n"
                f"[ϟ] <b>Ƥ𝐚я𝐓</b> ☇ {index}/{len(files)}\n"
                f"[ϟ] <b>𝚄𝚗𝚒𝚚𝚞𝚎 𝚚𝚞𝚎𝚛𝚒𝚎𝚜</b> ☇ {total:,}\n"
                f"[ϟ] <b>USER</b> ☇ {html.escape(user.full_name)}\n"
                f"[ϟ] <b>USER ID</b> ☇ <code>{user.id}</code>\n"
                "✨ Generated by Aאเσɱ"
            )
            await send_file(msg, filepath, caption)
            if index < len(files):
                await asyncio.sleep(1)
        note = "\nℹ️ Fewer unique lines were available than requested." if total < amount else ""
        await status.edit_text(
            f"🔥 ✅ [ϟ] Generation complete\nRequested: {amount:,}\n"
            f"Generated: {total:,}\nFiles: {len(files)}{note}"
        )
    except Exception:
        log.exception("Generation failed")
        if status:
            await status.edit_text("🛡️ ❌ [ϟ] Generation failed. Try a smaller amount.")
    finally:
        if workdir:
            shutil.rmtree(workdir, ignore_errors=True)
        JOBS.pop(user.id, None)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Unhandled Telegram error", exc_info=context.error)


def main() -> None:
    init_db()
    if not os.getenv("OPENAI_API_KEY", "").strip():
        log.warning("OPENAI_API_KEY is missing: AI chat will not work.")
    app = Application.builder().token(BOT_TOKEN).concurrent_updates(8).build()
    app.add_handler(TypeHandler(Update, access_gate), group=-1)  # must run first
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("cmds", cmds_cmd))
    app.add_handler(CommandHandler("ai", ai_cmd))
    app.add_handler(CommandHandler("model", model_cmd))
    app.add_handler(CallbackQueryHandler(callback_router))
    app.add_handler(CommandHandler("redeem", redeem))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CommandHandler("genkey", genkey))
    app.add_handler(CommandHandler("keys", keys_cmd))
    app.add_handler(CommandHandler("revoke", revoke))
    app.add_handler(CommandHandler("users", users_cmd))
    app.add_handler(CommandHandler("cancel", cancel))
    # One state-aware text handler prevents /start flow from double-processing messages.
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_error_handler(error_handler)
    log.info("Axiom Premium Bot is running. AI enabled=%s model=%s", ai_is_enabled(), AI_MODEL)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
