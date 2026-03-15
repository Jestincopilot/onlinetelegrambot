import os
import re
import json
import logging
import asyncio
import hashlib
from datetime import datetime

import httpx
from bs4 import BeautifulSoup
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    ContextTypes,
)

logging.basicConfig(format="%(asctime)s | %(levelname)s | %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────────────────────
SCAN_INTERVAL_SECONDS = 3600
DEALS_FILE      = "/tmp/seen_deals.json"
USER_PREFS_FILE = "/tmp/user_prefs.json"

# (label, min%, max%)  — first value is minimum, second is maximum
DISCOUNT_RANGES = [
    ("🔥 70% – 100%", 70, 100),
    ("⚡ 50% – 69%",  50,  69),
    ("💰 40% – 49%",  40,  49),
]
DEFAULT_RANGE_INDEX = 0

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

# ── Prefs ─────────────────────────────────────────────────────────────────────
def load_prefs() -> dict:
    try:
        with open(USER_PREFS_FILE) as f: return json.load(f)
    except Exception: return {}

def save_prefs(prefs: dict):
    try:
        with open(USER_PREFS_FILE, "w") as f: json.dump(prefs, f)
    except Exception: pass

def get_user_range(chat_id: int) -> tuple:
    prefs = load_prefs()
    idx = prefs.get(str(chat_id), DEFAULT_RANGE_INDEX)
    return DISCOUNT_RANGES[int(idx)]

def set_user_range(chat_id: int, idx: int):
    prefs = load_prefs()
    prefs[str(chat_id)] = idx
    save_prefs(prefs)

# ── Seen deals (per chat) ─────────────────────────────────────────────────────
def load_seen() -> dict:
    try:
        with open(DEALS_FILE) as f:
            return {k: set(v) for k, v in json.load(f).items()}
    except Exception: return {}

def save_seen(seen: dict):
    try:
        with open(DEALS_FILE, "w") as f:
            json.dump({k: list(v) for k, v in seen.items()}, f)
    except Exception: pass

def get_seen(chat_id: int) -> set:
    return load_seen().get(str(chat_id), set())

def add_seen(chat_id: int, ids: set):
    seen = load_seen()
    existing = seen.get(str(chat_id), set())
    existing.update(ids)
    seen[str(chat_id)] = existing
    save_seen(seen)

def deal_id(title: str, price: str, source: str) -> str:
    return hashlib.md5(f"{source}:{title[:40]}:{price}".encode()).hexdigest()

# ── Amazon.sa ─────────────────────────────────────────────────────────────────
async def scan_amazon(client: httpx.AsyncClient) -> list:
    deals = []
    urls = [
        ("Electronics",     "https://www.amazon.sa/s?i=electronics&rh=p_n_specials_match%3A19785716031&s=price-desc-rank&language=en_AE"),
        ("Mobile & Tablets","https://www.amazon.sa/s?i=mobile&rh=p_n_specials_match%3A19785716031&s=price-desc-rank&language=en_AE"),
        ("Flash Deals",     "https://www.amazon.sa/deals?language=en_AE"),
    ]
    for cat, url in urls:
        try:
            r = await client.get(url, headers=HEADERS, timeout=20, follow_redirects=True)
            if r.status_code != 200: continue
            soup = BeautifulSoup(r.text, "html.parser")
            for card in soup.select("div[data-component-type='s-search-result']")[:30]:
                try:
                    title_el = card.select_one("h2 a span")
                    if not title_el: continue
                    title = title_el.get_text(strip=True)
                    link_el = card.select_one("h2 a")
                    link = "https://www.amazon.sa" + link_el["href"] if link_el else ""
                    pw = card.select_one(".a-price-whole")
                    pf = card.select_one(".a-price-fraction")
                    if not pw: continue
                    cur = float((pw.get_text(strip=True).replace(",","").replace(".","") +
                                 ("." + pf.get_text(strip=True) if pf else "")))
                    orig_el = card.select_one(".a-text-price .a-offscreen")
                    if not orig_el: continue
                    orig = float(re.sub(r"[^\d.]", "", orig_el.get_text(strip=True)))
                    if orig <= 0 or cur >= orig: continue
                    disc = int(((orig - cur) / orig) * 100)
                    img_el = card.select_one("img.s-image")
                    deals.append({"source":"🛒 Amazon.sa","category":cat,"title":title[:120],
                        "current_price":f"SAR {cur:.2f}","original_price":f"SAR {orig:.2f}",
                        "discount":disc,"link":link,"image":img_el["src"] if img_el else None})
                except Exception: continue
        except Exception as e: logger.warning("Amazon %s: %s", cat, e)
    return deals

# ── Noon.com ──────────────────────────────────────────────────────────────────
async def scan_noon(client: httpx.AsyncClient) -> list:
    deals = []
    urls = [
        ("Electronics",     "https://www.noon.com/saudi-en/electronics/?limit=50&sort[by]=discount&sort[dir]=desc"),
        ("Mobile & Tablets","https://www.noon.com/saudi-en/mobile-tablets/?limit=50&sort[by]=discount&sort[dir]=desc"),
    ]
    for cat, url in urls:
        try:
            r = await client.get(url, headers=HEADERS, timeout=20, follow_redirects=True)
            if r.status_code != 200: continue
            soup = BeautifulSoup(r.text, "html.parser")
            # JSON embedded
            for script in soup.find_all("script", type="application/json"):
                try:
                    data = json.loads(script.string or "")
                    if isinstance(data, dict):
                        for k in ["props","pageProps","catalog","hits","items"]:
                            if k in data: data = data[k]
                    if not isinstance(data, list): continue
                    for item in data[:30]:
                        if not isinstance(item, dict): continue
                        title = item.get("name") or item.get("title","")
                        sp = item.get("sale_price") or item.get("price")
                        op = item.get("price") or item.get("was_price")
                        if not (title and sp and op): continue
                        sp, op = float(sp), float(op)
                        if op <= 0 or sp >= op: continue
                        disc = int(((op-sp)/op)*100)
                        sku = item.get("sku") or item.get("id","")
                        deals.append({"source":"🟡 Noon.com","category":cat,"title":str(title)[:120],
                            "current_price":f"SAR {sp:.2f}","original_price":f"SAR {op:.2f}",
                            "discount":disc,"link":f"https://www.noon.com/saudi-en/p/{sku}/" if sku else url,
                            "image":item.get("image") or item.get("thumbnail")})
                except Exception: continue
            # HTML fallback
            cards = soup.select("div[class*='productContainer']") or soup.select("div[class*='sc-']")
            for card in cards[:30]:
                try:
                    title_el = card.select_one("[class*='name']") or card.select_one("h3")
                    if not title_el: continue
                    title = title_el.get_text(strip=True)
                    prices = []
                    for p in card.select("[class*='price']"):
                        t = re.sub(r"[^\d.]","",p.get_text(strip=True))
                        try: prices.append(float(t))
                        except: pass
                    if len(prices) < 2: continue
                    prices.sort(); sp, op = prices[0], prices[-1]
                    if op <= 0 or sp >= op: continue
                    disc = int(((op-sp)/op)*100)
                    link_el = card.select_one("a")
                    link = ("https://www.noon.com"+link_el["href"]
                            if link_el and link_el.get("href","").startswith("/") else url)
                    img_el = card.select_one("img")
                    image = (img_el.get("src") or img_el.get("data-src")) if img_el else None
                    deals.append({"source":"🟡 Noon.com","category":cat,"title":title[:120],
                        "current_price":f"SAR {sp:.2f}","original_price":f"SAR {op:.2f}",
                        "discount":disc,"link":link,"image":image})
                except Exception: continue
        except Exception as e: logger.warning("Noon %s: %s", cat, e)
    return deals

# ── Extra.com.sa ──────────────────────────────────────────────────────────────
async def scan_extra(client: httpx.AsyncClient) -> list:
    deals = []
    urls = [
        ("Electronics",     "https://www.extra.com/en-sa/c/electronics/?start=0&sz=48&srule=best-sellers"),
        ("Mobile & Tablets","https://www.extra.com/en-sa/c/mobiles-tablets/?start=0&sz=48&srule=best-sellers"),
    ]
    for cat, url in urls:
        try:
            r = await client.get(url, headers=HEADERS, timeout=20, follow_redirects=True)
            if r.status_code != 200: continue
            soup = BeautifulSoup(r.text, "html.parser")
            cards = (soup.select(".product-tile") or
                     soup.select("[class*='product-card']") or soup.select("article"))
            for card in cards[:30]:
                try:
                    title_el = (card.select_one(".product-name") or card.select_one("[class*='title']")
                                or card.select_one("h2") or card.select_one("h3"))
                    if not title_el: continue
                    title = title_el.get_text(strip=True)
                    sp_el = card.select_one(".sales .value") or card.select_one("[class*='sale']")
                    op_el = card.select_one(".strike-through .value") or card.select_one("[class*='original']")
                    if sp_el and op_el:
                        sp = float(re.sub(r"[^\d.]","",sp_el.get_text()))
                        op = float(re.sub(r"[^\d.]","",op_el.get_text()))
                    else:
                        nums = []
                        for p in card.select("[class*='price']"):
                            try: nums.append(float(re.sub(r"[^\d.]","",p.get_text())))
                            except: pass
                        if len(nums) < 2: continue
                        nums.sort(); sp, op = nums[0], nums[-1]
                    if op <= 0 or sp >= op: continue
                    disc = int(((op-sp)/op)*100)
                    link_el = card.select_one("a")
                    href = link_el.get("href","") if link_el else ""
                    link = "https://www.extra.com"+href if href.startswith("/") else href
                    img_el = card.select_one("img")
                    image = None
                    if img_el: image = img_el.get("src") or img_el.get("data-src") or img_el.get("data-lazy-src")
                    deals.append({"source":"🔵 Extra.com.sa","category":cat,"title":title[:120],
                        "current_price":f"SAR {sp:.2f}","original_price":f"SAR {op:.2f}",
                        "discount":disc,"link":link,"image":image})
                except Exception: continue
        except Exception as e: logger.warning("Extra %s: %s", cat, e)
    return deals

# ── Jarir.com ─────────────────────────────────────────────────────────────────
async def scan_jarir(client: httpx.AsyncClient) -> list:
    deals = []
    urls = [
        ("Electronics",     "https://www.jarir.com/sa-en/electronics.html?order=discount_percent&dir=desc"),
        ("Mobile & Tablets","https://www.jarir.com/sa-en/mobile-tablets.html?order=discount_percent&dir=desc"),
    ]
    for cat, url in urls:
        try:
            r = await client.get(url, headers=HEADERS, timeout=20, follow_redirects=True)
            if r.status_code != 200: continue
            soup = BeautifulSoup(r.text, "html.parser")
            # JSON-LD
            for script in soup.find_all("script", type="application/ld+json"):
                try:
                    data = json.loads(script.string or "")
                    items = data if isinstance(data, list) else data.get("itemListElement", [])
                    for item in items:
                        prod = item.get("item", item)
                        title = prod.get("name","")
                        offers = prod.get("offers", {})
                        if isinstance(offers, list): offers = offers[0] if offers else {}
                        sp = offers.get("price")
                        op = offers.get("highPrice")
                        if not (title and sp and op): continue
                        sp, op = float(sp), float(op)
                        if op <= 0 or sp >= op: continue
                        disc = int(((op-sp)/op)*100)
                        link = prod.get("url", url)
                        img = prod.get("image")
                        image = img[0] if isinstance(img, list) else img
                        deals.append({"source":"📚 Jarir.com","category":cat,"title":str(title)[:120],
                            "current_price":f"SAR {sp:.2f}","original_price":f"SAR {op:.2f}",
                            "discount":disc,"link":link,"image":image})
                except Exception: continue
            # HTML fallback
            cards = (soup.select(".product-item") or soup.select("[class*='product-card']")
                     or soup.select("li.item"))
            for card in cards[:30]:
                try:
                    title_el = (card.select_one(".product-item-name") or card.select_one(".product-name")
                                or card.select_one("h2") or card.select_one("h3")
                                or card.select_one("[class*='title']"))
                    if not title_el: continue
                    title = title_el.get_text(strip=True)
                    sp_el = card.select_one(".special-price .price") or card.select_one("[class*='special']")
                    op_el = card.select_one(".old-price .price") or card.select_one("[class*='old-price']")
                    if sp_el and op_el:
                        sp = float(re.sub(r"[^\d.]","",sp_el.get_text()))
                        op = float(re.sub(r"[^\d.]","",op_el.get_text()))
                    else:
                        badge = card.select_one("[class*='discount']") or card.select_one("[class*='percent']")
                        if badge:
                            pct = re.search(r"(\d+)", badge.get_text())
                            if not pct: continue
                            disc = int(pct.group(1))
                            pe = card.select_one(".price")
                            if not pe: continue
                            sp = float(re.sub(r"[^\d.]","",pe.get_text()))
                            op = sp / (1 - disc/100) if disc < 100 else sp
                        else:
                            nums = []
                            for p in card.select(".price"):
                                try: nums.append(float(re.sub(r"[^\d.]","",p.get_text())))
                                except: pass
                            if len(nums) < 2: continue
                            nums.sort(); sp, op = nums[0], nums[-1]
                    if op <= 0 or sp >= op: continue
                    disc = int(((op-sp)/op)*100)
                    link_el = card.select_one("a")
                    href = link_el.get("href","") if link_el else ""
                    link = "https://www.jarir.com"+href if href.startswith("/") else href
                    img_el = card.select_one("img")
                    image = None
                    if img_el: image = img_el.get("src") or img_el.get("data-src") or img_el.get("data-lazy-src")
                    deals.append({"source":"📚 Jarir.com","category":cat,"title":title[:120],
                        "current_price":f"SAR {sp:.2f}","original_price":f"SAR {op:.2f}",
                        "discount":disc,"link":link,"image":image})
                except Exception: continue
        except Exception as e: logger.warning("Jarir %s: %s", cat, e)
    return deals

# ── Master scanner ─────────────────────────────────────────────────────────────
async def run_all_scanners() -> list:
    async with httpx.AsyncClient(follow_redirects=True, timeout=25) as client:
        results = await asyncio.gather(
            scan_amazon(client), scan_noon(client),
            scan_extra(client), scan_jarir(client),
            return_exceptions=True,
        )
    all_deals = []
    for r in results:
        if isinstance(r, list): all_deals.extend(r)
    all_deals.sort(key=lambda x: x.get("discount",0), reverse=True)
    return all_deals

def filter_range(deals: list, mn: int, mx: int) -> list:
    return [d for d in deals if mn <= d.get("discount",0) <= mx]

# ── Format ────────────────────────────────────────────────────────────────────
def format_deal(deal: dict) -> str:
    d = deal["discount"]
    fire = "🔥🔥🔥" if d >= 70 else ("⚡⚡" if d >= 50 else "💰")
    return (
        f"{deal['source']} — {deal['category']}\n"
        f"*{deal['title']}*\n\n"
        f"💵 *Now:* {deal['current_price']}\n"
        f"~~Was: {deal['original_price']}~~\n"
        f"{fire} *{d}% OFF!*\n\n"
        f"🔗 [View Deal]({deal['link']})"
    )

# ── Send helper ───────────────────────────────────────────────────────────────
async def send_deals(context, chat_id: int, new_deals: list, label: str):
    if not new_deals:
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"✅ No new deals in *{label}* range right now.\nChecking again in 1 hour! ⏰",
            parse_mode="Markdown",
        )
        return
    await context.bot.send_message(
        chat_id=chat_id,
        text=f"🎉 *{len(new_deals)} new deal(s)* in {label} range!",
        parse_mode="Markdown",
    )
    new_ids = set()
    for did, deal in new_deals[:20]:
        try:
            text = format_deal(deal)
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🛍️ Buy Now", url=deal["link"])]])
            if deal.get("image"):
                try:
                    await context.bot.send_photo(chat_id=chat_id, photo=deal["image"],
                        caption=text, parse_mode="Markdown", reply_markup=kb)
                except Exception:
                    await context.bot.send_message(chat_id=chat_id, text=text,
                        parse_mode="Markdown", reply_markup=kb)
            else:
                await context.bot.send_message(chat_id=chat_id, text=text,
                    parse_mode="Markdown", reply_markup=kb)
            new_ids.add(did)
            await asyncio.sleep(0.5)
        except Exception as e: logger.warning("Send error: %s", e)
    add_seen(chat_id, new_ids)

def range_keyboard(current_idx: int = -1) -> InlineKeyboardMarkup:
    rows = []
    for i, (label, mn, mx) in enumerate(DISCOUNT_RANGES):
        tick = "✅ " if i == current_idx else ""
        rows.append([InlineKeyboardButton(f"{tick}{label}  ({mn}%–{mx}%)", callback_data=f"range:{i}")])
    return InlineKeyboardMarkup(rows)

# ── Scheduled scan ────────────────────────────────────────────────────────────
async def scheduled_scan(context: ContextTypes.DEFAULT_TYPE):
    chat_id = context.job.data
    label, mn, mx = get_user_range(chat_id)
    await context.bot.send_message(chat_id=chat_id,
        text=f"🔍 Scanning for *{label}* deals…", parse_mode="Markdown")
    try:
        all_deals = await run_all_scanners()
    except Exception as e:
        await context.bot.send_message(chat_id=chat_id, text=f"❌ Scan failed: {e}")
        return
    filtered = filter_range(all_deals, mn, mx)
    seen = get_seen(chat_id)
    new = [(deal_id(d["title"],d["current_price"],d["source"]), d)
           for d in filtered if deal_id(d["title"],d["current_price"],d["source"]) not in seen]
    await send_deals(context, chat_id, new, label)

# ── Handlers ──────────────────────────────────────────────────────────────────
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    for job in context.job_queue.get_jobs_by_name(str(chat_id)):
        job.schedule_removal()
    await update.message.reply_text(
        "👋 *Welcome to Deal Hunter Bot!*\n\n"
        "🔍 Scans every hour across:\n"
        "• 🛒 Amazon.sa\n"
        "• 🟡 Noon.com\n"
        "• 🔵 Extra.com.sa\n"
        "• 📚 Jarir.com\n\n"
        "📦 Categories: Electronics | Mobile & Tablets\n\n"
        "👇 *Choose your discount range to start:*",
        parse_mode="Markdown",
        reply_markup=range_keyboard(),
    )

async def range_selected(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat_id
    idx = int(query.data.split(":")[1])
    set_user_range(chat_id, idx)
    label, mn, mx = DISCOUNT_RANGES[idx]

    for job in context.job_queue.get_jobs_by_name(str(chat_id)):
        job.schedule_removal()
    context.job_queue.run_repeating(
        scheduled_scan, interval=SCAN_INTERVAL_SECONDS,
        first=5, name=str(chat_id), data=chat_id,
    )
    await query.edit_message_text(
        f"✅ *Deal Hunter started!*\n\n"
        f"📊 Range: *{label}* ({mn}% – {mx}%)\n"
        f"⏰ Scanning every 1 hour\n"
        f"🔍 First scan in 5 seconds…\n\n"
        f"Commands:\n"
        f"/scan — Scan now\n"
        f"/range — Change discount range\n"
        f"/stop — Stop scanning\n"
        f"/status — View status",
        parse_mode="Markdown",
    )

async def change_range(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    prefs = load_prefs()
    cur_idx = int(prefs.get(str(chat_id), DEFAULT_RANGE_INDEX))
    await update.message.reply_text(
        "📊 *Choose your discount range:*\n"
        "Bot will alert only for deals within this range.",
        parse_mode="Markdown",
        reply_markup=range_keyboard(cur_idx),
    )

async def manual_scan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    label, mn, mx = get_user_range(chat_id)
    msg = await update.message.reply_text(
        f"🔍 Scanning *{label}* deals… please wait.", parse_mode="Markdown")
    try:
        all_deals = await run_all_scanners()
    except Exception as e:
        await msg.edit_text(f"❌ Scan failed: {e}")
        return
    filtered = filter_range(all_deals, mn, mx)
    seen = get_seen(chat_id)
    new = [(deal_id(d["title"],d["current_price"],d["source"]), d)
           for d in filtered if deal_id(d["title"],d["current_price"],d["source"]) not in seen]
    await msg.edit_text(
        f"✅ Scan complete!\n"
        f"📦 Deals in {label}: *{len(filtered)}*  |  🆕 New: *{len(new)}*",
        parse_mode="Markdown",
    )
    await send_deals(context, chat_id, new, label)

async def stop_scanning(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    jobs = context.job_queue.get_jobs_by_name(str(chat_id))
    if jobs:
        for job in jobs: job.schedule_removal()
        await update.message.reply_text("⏹️ Scanning stopped. /start to resume.")
    else:
        await update.message.reply_text("ℹ️ No active scan. /start to begin.")

async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    jobs = context.job_queue.get_jobs_by_name(str(chat_id))
    label, mn, mx = get_user_range(chat_id)
    seen = get_seen(chat_id)
    if jobs:
        nxt = jobs[0].next_t
        await update.message.reply_text(
            f"✅ *Bot is active*\n\n"
            f"📊 Range: *{label}* ({mn}%–{mx}%)\n"
            f"⏰ Next scan: {nxt.strftime('%H:%M:%S') if nxt else 'soon'}\n"
            f"🔁 Interval: Every 1 hour\n"
            f"📋 Deals tracked: {len(seen)}\n\n"
            f"Sites: Amazon.sa | Noon.com | Extra.com.sa | Jarir.com\n\n"
            f"Use /range to change discount range.",
            parse_mode="Markdown",
        )
    else:
        await update.message.reply_text(
            f"⏹️ Bot not scanning.\n📊 Last range: {label}\n/start to begin.",
            parse_mode="Markdown",
        )

# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token: raise ValueError("TELEGRAM_BOT_TOKEN not set!")
    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start",  start))
    app.add_handler(CommandHandler("scan",   manual_scan))
    app.add_handler(CommandHandler("range",  change_range))
    app.add_handler(CommandHandler("stop",   stop_scanning))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CallbackQueryHandler(range_selected, pattern=r"^range:\d$"))
    logger.info("Deal Hunter Bot running…")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
