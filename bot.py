import os
import re
import html
import random
import asyncio
import threading
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
from bs4 import BeautifulSoup
import gspread
from google.oauth2.service_account import Credentials
from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes

load_dotenv()

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
SHEET_NAME = os.getenv("SHEET_NAME", "DealBot_DB")
CHANNEL_ID = os.getenv("CHANNEL_ID", "")
AMAZON_TAG = os.getenv("AMAZON_TAG", "")

DAILY_POST_LIMIT = 6
SCAN_ITEMS_TARGET = 12  # Daily scan mein max kitne naye items queue karne hain

# Post gap (minutes): har post ke beech 1 se 2.5 ghante ka random gap
MIN_POST_GAP_MIN = 60
MAX_POST_GAP_MIN = 150

is_scanning = False

# Google Sheets Connection
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]
creds = Credentials.from_service_account_file("credentials.json", scopes=SCOPES)
gc = gspread.authorize(creds)
wb = gc.open(SHEET_NAME)
tracked_sheet = wb.worksheet("tracked_items")
categories_sheet = wb.worksheet("categories")
seen_sheet = wb.worksheet("seen_deals")
state_sheet = wb.worksheet("bot_state")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/125.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-IN,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

DEFAULT_DEPARTMENTS = [
    ("Clothing & Accessories", "1571272031", 40),
    ("Shoes & Handbags", "1571284031", 40),
    ("Bags, Wallets and Luggage", "2454170031", 40),
    ("Watches", "1350388031", 40),
    ("Fashion", "6648218031", 40),
    ("Home & Kitchen", "976443031", 35),
    ("Home Improvement", "3704993031", 35),
    ("Outdoor Living", "2454176031", 35),
    ("Electronics", "976420031", 30),
    ("Beauty", "1355017031", 35),
    ("Health & Personal Care", "1350385031", 35),
    ("Sports, Fitness & Outdoors", "1984444031", 35),
    ("Car & Motorbike", "4772061031", 35),
]

# --- Sheet Header & Status Helpers ---
def get_row_status(row: dict) -> str:
    """Sheet mein column header 'status' ho ya 'tracked_items', dono ko handle karega."""
    val = row.get("status")
    if val is None:
        val = row.get("tracked_items", "PENDING")
    return str(val or "PENDING").strip().upper()

def get_status_col_index() -> int:
    """Tracked sheet mein status column ka exact index nikalta hai (default 12)."""
    headers = [h.strip().lower() for h in tracked_sheet.row_values(1)]
    for col_name in ("status", "tracked_items"):
        if col_name in headers:
            return headers.index(col_name) + 1
    return 12

def normalize_title_prefix(title: str) -> str:
    """Color/size variants pakadne ke liye title ke pehle 32 clean characters."""
    cleaned = re.sub(r"[^a-z0-9\s]", "", str(title).lower()).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:32]

def parse_demand_score(demand_text: str) -> int:
    """'10K+ bought' ya '800+ bought' ko numeric score mein badalta hai priority sorting ke liye."""
    txt = str(demand_text or "").upper()
    m_k = re.search(r"(\d+(?:\.\d+)?)\s*K\+", txt)
    if m_k:
        return int(float(m_k.group(1)) * 1000)
    m_num = re.search(r"(\d+)\+", txt)
    if m_num:
        return int(m_num.group(1))
    m_rev = re.search(r"\((\d[\d,]*)\)", txt)
    if m_rev:
        return int(m_rev.group(1).replace(",", "")) // 10
    return 0

# --- State Helpers (bot_state tab) ---
def get_state(key: str, default: str = "") -> str:
    rows = state_sheet.get_all_records()
    for r in rows:
        if str(r.get("key", "")).strip() == key:
            return str(r.get("value", default)).strip()
    return default

def set_state(key: str, value: str):
    rows = state_sheet.get_all_records()
    for idx, r in enumerate(rows, start=2):
        if str(r.get("key", "")).strip() == key:
            state_sheet.update_cell(idx, 2, str(value))
            return
    state_sheet.append_row([key, str(value)])

# --- Utils ---
def build_deals_url(dept_id: str) -> str:
    return (
        "https://www.amazon.in/deals?ref_=nav_cs_gb&discounts-widget="
        f"%2522%257B%255C%2522state%255C%2522%253A%257B%255C%2522refinementFilters%255C%2522"
        f"%253A%257B%255C%2522departments%255C%2522%253A%255B%255C%2522{dept_id}%255C%2522"
        "%255D%257D%257D%252C%255C%2522version%255C%2522%253A1%257D%2522"
    )

def sync_categories_to_sheet() -> int:
    existing = categories_sheet.get_all_records()
    existing_names = {str(r.get("category_name", "")).strip().lower() for r in existing}
    added = 0
    for name, dept_id, min_disc in DEFAULT_DEPARTMENTS:
        if name.lower() not in existing_names:
            categories_sheet.append_row([name, build_deals_url(dept_id), min_disc, "TRUE"])
            added += 1
    return added

def clean_price(text: str):
    if not text:
        return None
    nums = re.sub(r"[^\d.]", "", text.replace(",", ""))
    try:
        return float(nums) if nums else None
    except ValueError:
        return None

def make_affiliate_url(asin: str) -> str:
    base = f"https://www.amazon.in/dp/{asin}"
    if AMAZON_TAG:
        return f"{base}?tag={AMAZON_TAG}"
    return base

def today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")

def get_today_posted_count() -> int:
    rows = seen_sheet.get_all_records()
    t = today_str()
    return sum(1 for r in rows if str(r.get("posted_at", "")).startswith(t))

def get_seen_asins_set() -> set:
    """Ek hi API call mein saare posted ASINs fetch karta hai."""
    keys = seen_sheet.col_values(1)
    seen = set()
    for k in keys:
        k = str(k).strip()
        if "_" in k:
            seen.add(k.split("_")[0])
        elif k:
            seen.add(k)
    return seen

# --- Scraper ---
async def fetch_html(url: str):
    try:
        async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, timeout=20.0) as client:
            resp = await client.get(url)
            if resp.status_code == 200:
                return resp.text
            print(f"HTTP {resp.status_code} for {url[:75]}")
    except Exception as e:
        print(f"Fetch error ({url[:75]}): {e}")
    return None

async def discover_asins_from_page(page_url: str, limit: int = 5):
    html_text = await fetch_html(page_url)
    if not html_text:
        return []
    soup = BeautifulSoup(html_text, "lxml")
    asins = []

    for el in soup.select("[data-asin]"):
        asin = el.get("data-asin", "").strip()
        if len(asin) == 10 and asin not in asins:
            asins.append(asin)
        if len(asins) >= limit:
            break

    if len(asins) < limit:
        for a in soup.select("a[href*='/dp/']"):
            m = re.search(r"/dp/([A-Z0-9]{10})", a.get("href", ""))
            if m and m.group(1) not in asins:
                asins.append(m.group(1))
            if len(asins) >= limit:
                break

    if len(asins) < limit:
        for m in re.findall(r'\\?"asin\\?"\s*:\s*\\?"(B0[A-Z0-9]{8})\\?"', html_text):
            if m not in asins:
                asins.append(m)
            if len(asins) >= limit:
                break

    print(f"Found {len(asins)} ASINs from {page_url[:60]}...")
    return asins

async def scrape_amazon_product(asin: str):
    url = f"https://www.amazon.in/dp/{asin}"
    html_text = await fetch_html(url)
    if not html_text:
        return None
    soup = BeautifulSoup(html_text, "lxml")

    t_el = soup.select_one("#productTitle")
    title = t_el.get_text(strip=True)[:120] if t_el else None

    price = None
    for sel in [".priceToPay .a-price-whole", ".a-price .a-price-whole", "#priceblock_dealprice", "#priceblock_ourprice"]:
        p_el = soup.select_one(sel)
        if p_el:
            price = clean_price(p_el.get_text(strip=True))
            if price:
                break

    mrp = None
    mrp_el = soup.select_one(".basisPrice .a-offscreen") or soup.select_one(".a-text-price .a-offscreen")
    if mrp_el:
        mrp = clean_price(mrp_el.get_text(strip=True))

    demand = ""
    bought_el = soup.select_one("#social-proofing-faceout-title-tk_bought span")
    rev_el = soup.select_one("#acrCustomerReviewText")
    if bought_el:
        demand = bought_el.get_text(strip=True)
    elif rev_el:
        demand = rev_el.get_text(strip=True)

    image_url = ""
    img_el = soup.select_one("#landingImage") or soup.select_one("#imgBlkFront")
    if img_el:
        image_url = img_el.get("data-old-hires") or img_el.get("src") or ""

    discount_pct = 0
    if price and mrp and mrp > price:
        discount_pct = round(((mrp - price) / mrp) * 100)

    return {
        "asin": asin,
        "title": title or f"Amazon Product ({asin})",
        "price": price,
        "mrp": mrp or price,
        "discount_pct": discount_pct,
        "demand": demand or "Popular Deal",
        "image_url": image_url,
        "url": url,
    }

# --- Core Automated Workers ---
async def run_scan(notify_chat_id=None, bot=None) -> int:
    global is_scanning
    if is_scanning:
        if notify_chat_id and bot:
            await bot.send_message(chat_id=notify_chat_id, text="⏳ Ek scan pehle se chal raha hai...")
        return 0

    is_scanning = True
    added_count = 0
    try:
        cats = categories_sheet.get_all_records()
        if not cats:
            sync_categories_to_sheet()
            cats = categories_sheet.get_all_records()

        existing_rows = tracked_sheet.get_all_records()
        existing_asins = {str(r.get("asin", "")).strip() for r in existing_rows}
        existing_prefixes = {
            normalize_title_prefix(r.get("title", ""))
            for r in existing_rows
            if r.get("title")
        }
        seen_asins = get_seen_asins_set()
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")

        for cat in cats:
            if added_count >= SCAN_ITEMS_TARGET:
                break
            if str(cat.get("active", "TRUE")).strip().upper() != "TRUE":
                continue

            cat_name = str(cat.get("category_name", "General")).strip()
            cat_url = str(cat.get("amazon_bestseller_url", "")).strip()
            min_disc = int(clean_price(str(cat.get("min_discount_pct", 35))) or 35)
            if not cat_url:
                continue

            asins = await discover_asins_from_page(cat_url, limit=4)
            for asin in asins:
                if added_count >= SCAN_ITEMS_TARGET:
                    break
                if asin in existing_asins or asin in seen_asins:
                    continue

                data = await scrape_amazon_product(asin)
                if not data or not data["price"]:
                    await asyncio.sleep(3)
                    continue

                # Variant duplicate check (same jacket/watch ke alag colors skip)
                prefix = normalize_title_prefix(data["title"])
                if prefix and prefix in existing_prefixes:
                    await asyncio.sleep(2)
                    continue

                if data["discount_pct"] >= min_disc:
                    tracked_sheet.append_row([
                        asin, cat_name, data["title"], data["demand"],
                        data["price"], data["mrp"], data["price"], data["discount_pct"],
                        data["image_url"], data["url"], now_str, "PENDING"
                    ])
                    existing_asins.add(asin)
                    if prefix:
                        existing_prefixes.add(prefix)
                    added_count += 1

                await asyncio.sleep(3)

        set_state("last_scan_at", now_str)
        if notify_chat_id and bot:
            await bot.send_message(
                chat_id=notify_chat_id,
                text=(
                    f"✅ <b>Scan Complete!</b>\n"
                    f"Naye unique items queue mein add (PENDING): <b>{added_count}</b>\n\n"
                    f"Auto-poster high-demand deals ko 1–2.5 ghante ke gap par daalta rahega."
                ),
                parse_mode="HTML"
            )
    finally:
        is_scanning = False
    return added_count

async def post_one_pending_deal(bot, fallback_chat_id=None) -> bool:
    """High-demand PENDING deals mein se 1 non-duplicate deal post karta hai."""
    posted_today = get_today_posted_count()
    if posted_today >= DAILY_POST_LIMIT:
        return False

    rows = tracked_sheet.get_all_records()
    seen_asins = get_seen_asins_set()
    status_col = get_status_col_index()

    # Tracked sheet mein pehle se posted titles ka prefix nikal lo taaki purane variants skip hon
    posted_prefixes = {
        normalize_title_prefix(r.get("title", ""))
        for r in rows
        if get_row_status(r) == "POSTED" and r.get("title")
    }

    now = datetime.now()
    now_str = now.strftime("%Y-%m-%d %H:%M")

    # Sabhi PENDING rows ko demand score (10K+ bought pehle) ke hisaab se sort karo
    candidates = []
    for idx, r in enumerate(rows, start=2):
        if get_row_status(r) == "POSTED":
            continue
        asin = str(r.get("asin", "")).strip()
        price = clean_price(str(r.get("current_price", "")))
        if not asin or not price:
            continue

        if asin in seen_asins:
            tracked_sheet.update_cell(idx, status_col, "POSTED")
            continue

        demand_text = str(r.get("demand_signal") or r.get("demand") or "Popular Deal").strip()
        score = parse_demand_score(demand_text)
        candidates.append((score, idx, r))

    candidates.sort(key=lambda x: x[0], reverse=True)

    for score, idx, r in candidates:
        asin = str(r.get("asin", "")).strip()
        price = clean_price(str(r.get("current_price", "")))
        raw_title = str(r.get("title", "Amazon Deal")).strip().rstrip("|-/, ")
        prefix = normalize_title_prefix(raw_title)

        # Agar is product ka koi variant pehle post ho chuka hai toh skip & mark POSTED
        if prefix and prefix in posted_prefixes:
            tracked_sheet.update_cell(idx, status_col, "POSTED")
            continue

        cat_name = html.escape(str(r.get("category", "DEAL")).strip().upper())
        title = html.escape(raw_title[:85]) # Short & crisp rakhein
        demand = html.escape(str(r.get("demand_signal") or r.get("demand") or "").strip())
        demand_line = f"📊 <i>{demand}</i>\n" if demand and demand.lower() != "popular deal" else ""
        mrp = clean_price(str(r.get("mrp", ""))) or price
        disc = r.get("discount_pct", 0)
        image_url = str(r.get("image_url", "")).strip()
        aff_url = make_affiliate_url(asin)

        caption = (
            f"<b>{title}</b>\n\n"
            f"💰 <b>₹{price:,.0f}</b>  <s>₹{mrp:,.0f}</s>  <b>({disc}% OFF)</b>\n"
            f"{demand_line}\n"
            f"<i>#Ad | Amazon Affiliate Link</i>"
        )
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("Grab Deal on Amazon 🛒", url=aff_url)]])
        target_chat = CHANNEL_ID or fallback_chat_id
        if not target_chat:
            return False

        try:
            if image_url.startswith("http"):
                await bot.send_photo(
                    chat_id=target_chat,
                    photo=image_url,
                    caption=caption,
                    parse_mode="HTML",
                    reply_markup=kb,
                )
            else:
                await bot.send_message(
                    chat_id=target_chat,
                    text=caption,
                    parse_mode="HTML",
                    reply_markup=kb,
                )
            deal_key = f"{asin}_{int(price)}"
            seen_sheet.append_row([deal_key, "amazon", price, now_str])
            tracked_sheet.update_cell(idx, status_col, "POSTED")

            gap_min = random.randint(MIN_POST_GAP_MIN, MAX_POST_GAP_MIN)
            next_time = now + timedelta(minutes=gap_min)
            set_state("next_post_at", next_time.strftime("%Y-%m-%d %H:%M"))
            set_state("last_post_at", now_str)
            print(f"Posted {asin} (demand score: {score}). Next post in {gap_min} min at {next_time.strftime('%H:%M')}")
            return True
        except Exception as e:
            print(f"Post error ({asin}): {e}")
            return False

    return False

# --- Background Jobs ---
async def auto_drip_job(context: ContextTypes.DEFAULT_TYPE):
    if get_today_posted_count() >= DAILY_POST_LIMIT:
        return

    next_post_str = get_state("next_post_at", "")
    if next_post_str:
        try:
            next_dt = datetime.strptime(next_post_str, "%Y-%m-%d %H:%M")
            if datetime.now() < next_dt:
                return
        except ValueError:
            pass

    rows = tracked_sheet.get_all_records()
    pending = sum(1 for r in rows if get_row_status(r) != "POSTED")
    if pending < 2:
        await run_scan(bot=context.bot)

    await post_one_pending_deal(context.bot)

async def daily_scan_job(context: ContextTypes.DEFAULT_TYPE):
    await run_scan(bot=context.bot)

# --- Commands ---
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = (
        "<b>🤖 Amazon DealBot Control Panel</b>\n\n"
        "/list — Tracked items dekho (tabular + ASIN)\n"
        "/check — Aaj ki posts (out of 6) aur next post time\n"
        "/scan — Abhi fresh items scan karke queue mein add karo\n"
        "/post — Turant 1 pending deal abhi post karo\n"
        "/status — Full live dashboard\n"
        "/sync_cats — 13 Amazon categories Sheet mein sync karo"
    )
    await update.message.reply_text(msg, parse_mode="HTML")

async def sync_cats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    added = sync_categories_to_sheet()
    await update.message.reply_text(f"✅ Categories sync ho gayi! Nayi added: {added}")

async def list_items(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = tracked_sheet.get_all_records()
    if not rows:
        await update.message.reply_text("Abhi Sheet mein koi product nahi hai. /scan chalao.")
        return

    posted_rows = [r for r in rows if get_row_status(r) == "POSTED"]
    pending_rows = [r for r in rows if get_row_status(r) != "POSTED"]

    lines = ["ASIN       | CAT        | NAME              | PRICE | ST", "-" * 56]
    for r in pending_rows[:15]:
        asin = str(r.get("asin", ""))[:10].ljust(10)
        cat = str(r.get("category", ""))[:10].ljust(10)
        name = str(r.get("title", ""))[:17].ljust(17)
        price = f"₹{int(clean_price(str(r.get('current_price', 0))) or 0)}".ljust(5)
        lines.append(f"{asin} | {cat} | {name} | {price} | Q")

    msg = (
        f"<b>📦 Tracked: {len(rows)} (✅ {len(posted_rows)} Posted | ⏳ {len(pending_rows)} Pending)</b>\n"
        f"<i>Next 15 Pending Deals in Queue:</i>\n"
        f"<pre>{html.escape(chr(10).join(lines))}</pre>"
    )
    await update.message.reply_text(msg, parse_mode="HTML")

async def check_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    posted_today = get_today_posted_count()
    rows = tracked_sheet.get_all_records()
    pending = sum(1 for r in rows if get_row_status(r) != "POSTED")
    next_post = get_state("next_post_at", "Ready now")
    msg = (
        f"<b>📊 Aaj Ka Check ({today_str()})</b>\n\n"
        f"• Posts done today: <b>{posted_today} / {DAILY_POST_LIMIT}</b>\n"
        f"• Pending in queue: <b>{pending}</b>\n"
        f"• Next auto-post at: <b>{next_post}</b>"
    )
    await update.message.reply_text(msg, parse_mode="HTML")

async def scan_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("🔍 Fresh unique deals scan kar raha hoon...")
    await run_scan(notify_chat_id=update.effective_chat.id, bot=context.bot)

async def post_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ok = await post_one_pending_deal(context.bot, fallback_chat_id=update.effective_chat.id)
    if ok:
        await update.message.reply_text(
            f"✅ 1 high-demand deal post ho gayi! Aaj ka total: <b>{get_today_posted_count()} / {DAILY_POST_LIMIT}</b>\n"
            f"Agli auto-post: <b>{get_state('next_post_at')}</b>",
            parse_mode="HTML"
        )
    else:
        await update.message.reply_text("Abhi koi nayi pending deal nahi hai ya aaj ki 6 posts poori ho chuki hain.")

async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = tracked_sheet.get_all_records()
    seen_rows = seen_sheet.get_all_records()
    posted_today = get_today_posted_count()
    pending = sum(1 for r in rows if get_row_status(r) != "POSTED")
    msg = (
        f"<b>📈 DealBot Live Status ({today_str()})</b>\n\n"
        f"• <b>Today's Posts:</b> {posted_today} / {DAILY_POST_LIMIT}\n"
        f"• <b>Next Auto-Post:</b> {get_state('next_post_at', 'Ready')}\n"
        f"• <b>Last Scan:</b> {get_state('last_scan_at', 'Never')}\n"
        f"• <b>Pending Queue:</b> {pending}\n"
        f"• <b>All-Time Unique Posts:</b> {len(seen_rows)}\n"
        f"• <b>Total Tracked:</b> {len(rows)}"
    )
    await update.message.reply_text(msg, parse_mode="HTML")

# --- Health Check Server ---
class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"DealBot is alive!")

    def log_message(self, format, *args):
        return

def start_health_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
    server.serve_forever()

if __name__ == "__main__":
    app = ApplicationBuilder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("sync_cats", sync_cats_cmd))
    app.add_handler(CommandHandler("list", list_items))
    app.add_handler(CommandHandler("check", check_cmd))
    app.add_handler(CommandHandler("scan", scan_cmd))
    app.add_handler(CommandHandler("post", post_cmd))
    app.add_handler(CommandHandler("status", status_cmd))

    app.job_queue.run_repeating(auto_drip_job, interval=900, first=120)
    app.job_queue.run_repeating(daily_scan_job, interval=86400, first=86400)
    threading.Thread(target=start_health_server, daemon=True).start()

    print("Auto-Drip Amazon DealBot chal raha hai (Priority + Anti-Variant Mode)...")
    app.run_polling()