import os
import re
import json
import logging
import asyncio
import hashlib
from datetime import datetime
from typing import Optional

import httpx
from bs4 import BeautifulSoup
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    ContextTypes, MessageHandler, filters,
)

logging.basicConfig(format="%(asctime)s | %(levelname)s | %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────────────────────
MIN_DISCOUNT_PCT = 80          # Alert only if discount >= this %
SCAN_INTERVAL_SECONDS = 3600  # Every 1 hour
DEALS_FILE = "/tmp/seen_deals.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

# ── Seen deals persistence ────────────────────────────────────────────────────
def load_seen() -> set:
    try:
        with open(DEALS_FILE) as f:
            return set(json.load(f))
    except Exception:
        return set()

def save_seen(seen: set):
    try:
        with open(DEALS_FILE, "w") as f:
            json.dump(list(seen), f)
    except Exception:
        pass

def deal_id(title: str, price: str, source: str) -> str:
    raw = f"{source}:{title[:40]}:{price}"
    return hashlib.md5(raw.encode()).hexdigest()

# ── Amazon.sa scraper ─────────────────────────────────────────────────────────
async def scan_amazon(client: httpx.AsyncClient) -> list[dict]:
    deals = []
    urls = [
        ("Electronics", "https://www.amazon.sa/s?i=electronics&rh=p_n_specials_match%3A19785716031&s=price-desc-rank&language=en_AE"),
        ("Mobile & Tablets", "https://www.amazon.sa/s?i=mobile&rh=p_n_specials_match%3A19785716031&s=price-desc-rank&language=en_AE"),
        ("Flash Deals", "https://www.amazon.sa/deals?language=en_AE"),
    ]
    for category, url in urls:
        try:
            resp = await client.get(url, headers=HEADERS, timeout=20, follow_redirects=True)
            if resp.status_code != 200:
                continue
            soup = BeautifulSoup(resp.text, "html.parser")

            # Product cards
            cards = soup.select("div[data-component-type='s-search-result']")
            for card in cards[:30]:
                title_el = card.select_one("h2 a span")
                title = title_el.get_text(strip=True) if title_el else ""
                if not title:
                    continue

                link_el = card.select_one("h2 a")
                link = "https://www.amazon.sa" + link_el["href"] if link_el and link_el.get("href") else ""

                # Current price
                price_whole = card.select_one(".a-price-whole")
                price_frac = card.select_one(".a-price-fraction")
                if not price_whole:
                    continue
                current_price = price_whole.get_text(strip=True).replace(",", "").replace(".", "")
                if price_frac:
                    current_price += "." + price_frac.get_text(strip=True)
                try:
                    current_price_f = float(current_price)
                except Exception:
                    continue

                # Original price
                orig_el = card.select_one(".a-text-price .a-offscreen")
                if not orig_el:
                    continue
                orig_str = re.sub(r"[^\d.]", "", orig_el.get_text(strip=True))
                try:
                    orig_price_f = float(orig_str)
                except Exception:
                    continue

                if orig_price_f <= 0 or current_price_f >= orig_price_f:
                    continue

                discount = int(((orig_price_f - current_price_f) / orig_price_f) * 100)
                if discount < MIN_DISCOUNT_PCT:
                    continue

                # Image
                img_el = card.select_one("img.s-image")
                image = img_el["src"] if img_el else None

                deals.append({
                    "source": "🛒 Amazon.sa",
                    "category": category,
                    "title": title[:120],
                    "current_price": f"SAR {current_price_f:.2f}",
                    "original_price": f"SAR {orig_price_f:.2f}",
                    "discount": discount,
                    "link": link,
                    "image": image,
                })
        except Exception as e:
            logger.warning("Amazon scan error (%s): %s", category, e)

    return deals

# ── Noon.com scraper ──────────────────────────────────────────────────────────
async def scan_noon(client: httpx.AsyncClient) -> list[dict]:
    deals = []
    urls = [
        ("Electronics", "https://www.noon.com/saudi-en/electronics/?limit=50&sort[by]=discount&sort[dir]=desc"),
        ("Mobile & Tablets", "https://www.noon.com/saudi-en/mobile-tablets/?limit=50&sort[by]=discount&sort[dir]=desc"),
    ]
    for category, url in urls:
        try:
            resp = await client.get(url, headers=HEADERS, timeout=20, follow_redirects=True)
            if resp.status_code != 200:
                continue
            soup = BeautifulSoup(resp.text, "html.parser")

            # Noon product cards
            cards = soup.select("div[class*='productContainer']") or soup.select("div[class*='sc-']")

            # Try JSON embedded data
            scripts = soup.find_all("script", type="application/json")
            for script in scripts:
                try:
                    data = json.loads(script.string or "")
                    items = []
                    # Try to find product list in JSON
                    if isinstance(data, dict):
                        for key in ["props", "pageProps", "catalog", "hits", "items"]:
                            if key in data:
                                data = data[key]
                    if isinstance(data, list):
                        items = data
                    for item in items[:30]:
                        if not isinstance(item, dict):
                            continue
                        title = item.get("name") or item.get("title", "")
                        sale_price = item.get("sale_price") or item.get("price")
                        orig_price = item.get("price") or item.get("was_price")
                        if not (title and sale_price and orig_price):
                            continue
                        try:
                            sp = float(sale_price)
                            op = float(orig_price)
                        except Exception:
                            continue
                        if op <= 0 or sp >= op:
                            continue
                        discount = int(((op - sp) / op) * 100)
                        if discount < MIN_DISCOUNT_PCT:
                            continue
                        sku = item.get("sku") or item.get("id", "")
                        deals.append({
                            "source": "🟡 Noon.com",
                            "category": category,
                            "title": str(title)[:120],
                            "current_price": f"SAR {sp:.2f}",
                            "original_price": f"SAR {op:.2f}",
                            "discount": discount,
                            "link": f"https://www.noon.com/saudi-en/p/{sku}/" if sku else url,
                            "image": item.get("image") or item.get("thumbnail"),
                        })
                except Exception:
                    continue

            # Fallback: HTML parsing
            for card in cards[:30]:
                try:
                    title_el = card.select_one("[class*='name']") or card.select_one("h3") or card.select_one("p")
                    if not title_el:
                        continue
                    title = title_el.get_text(strip=True)

                    price_els = card.select("[class*='price']")
                    prices = []
                    for p in price_els:
                        txt = re.sub(r"[^\d.]", "", p.get_text(strip=True))
                        if txt:
                            try: prices.append(float(txt))
                            except: pass
                    if len(prices) < 2:
                        continue
                    prices.sort()
                    sp, op = prices[0], prices[-1]
                    if op <= 0 or sp >= op:
                        continue
                    discount = int(((op - sp) / op) * 100)
                    if discount < MIN_DISCOUNT_PCT:
                        continue

                    link_el = card.select_one("a")
                    link = "https://www.noon.com" + link_el["href"] if link_el and link_el.get("href", "").startswith("/") else url

                    img_el = card.select_one("img")
                    image = img_el.get("src") or img_el.get("data-src") if img_el else None

                    deals.append({
                        "source": "🟡 Noon.com",
                        "category": category,
                        "title": title[:120],
                        "current_price": f"SAR {sp:.2f}",
                        "original_price": f"SAR {op:.2f}",
                        "discount": discount,
                        "link": link,
                        "image": image,
                    })
                except Exception:
                    continue
        except Exception as e:
            logger.warning("Noon scan error (%s): %s", category, e)

    return deals

# ── Extra.com.sa scraper ──────────────────────────────────────────────────────
async def scan_extra(client: httpx.AsyncClient) -> list[dict]:
    deals = []
    urls = [
        ("Electronics", "https://www.extra.com/en-sa/c/electronics/?start=0&sz=48&srule=best-sellers"),
        ("Mobile & Tablets", "https://www.extra.com/en-sa/c/mobiles-tablets/?start=0&sz=48&srule=best-sellers"),
    ]
    for category, url in urls:
        try:
            resp = await client.get(url, headers=HEADERS, timeout=20, follow_redirects=True)
            if resp.status_code != 200:
                continue
            soup = BeautifulSoup(resp.text, "html.parser")

            cards = (
                soup.select(".product-tile") or
                soup.select("[class*='product-card']") or
                soup.select("article")
            )

            for card in cards[:30]:
                try:
                    title_el = (
                        card.select_one(".product-name") or
                        card.select_one("[class*='title']") or
                        card.select_one("h2") or card.select_one("h3")
                    )
                    if not title_el:
                        continue
                    title = title_el.get_text(strip=True)

                    # Find sale and original prices
                    sale_el = card.select_one(".sales .value") or card.select_one("[class*='sale']") or card.select_one("[class*='discount-price']")
                    orig_el = card.select_one(".strike-through .value") or card.select_one("[class*='original']") or card.select_one("[class*='was']")

                    if not (sale_el and orig_el):
                        # fallback: collect all prices
                        price_texts = [re.sub(r"[^\d.]", "", p.get_text()) for p in card.select("[class*='price']")]
                        price_nums = []
                        for pt in price_texts:
                            try: price_nums.append(float(pt))
                            except: pass
                        if len(price_nums) < 2:
                            continue
                        price_nums.sort()
                        sp, op = price_nums[0], price_nums[-1]
                    else:
                        sp_txt = re.sub(r"[^\d.]", "", sale_el.get_text())
                        op_txt = re.sub(r"[^\d.]", "", orig_el.get_text())
                        try:
                            sp = float(sp_txt)
                            op = float(op_txt)
                        except Exception:
                            continue

                    if op <= 0 or sp >= op:
                        continue
                    discount = int(((op - sp) / op) * 100)
                    if discount < MIN_DISCOUNT_PCT:
                        continue

                    link_el = card.select_one("a")
                    link = ""
                    if link_el:
                        href = link_el.get("href", "")
                        link = "https://www.extra.com" + href if href.startswith("/") else href

                    img_el = card.select_one("img")
                    image = None
                    if img_el:
                        image = img_el.get("src") or img_el.get("data-src") or img_el.get("data-lazy-src")

                    deals.append({
                        "source": "🔵 Extra.com.sa",
                        "category": category,
                        "title": title[:120],
                        "current_price": f"SAR {sp:.2f}",
                        "original_price": f"SAR {op:.2f}",
                        "discount": discount,
                        "link": link,
                        "image": image,
                    })
                except Exception:
                    continue
        except Exception as e:
            logger.warning("Extra scan error (%s): %s", category, e)

    return deals

# ── Master scanner ─────────────────────────────────────────────────────────────
async def run_all_scanners() -> list[dict]:
    async with httpx.AsyncClient(follow_redirects=True, timeout=25) as client:
        results = await asyncio.gather(
            scan_amazon(client),
            scan_noon(client),
            scan_extra(client),
            return_exceptions=True,
        )
    all_deals = []
    for r in results:
        if isinstance(r, list):
            all_deals.extend(r)
    # Sort by discount % descending
    all_deals.sort(key=lambda x: x.get("discount", 0), reverse=True)
    return all_deals

# ── Format deal message ───────────────────────────────────────────────────────
def format_deal(deal: dict) -> str:
    bar = "🔥" * min(10, deal["discount"] // 10)
    return (
        f"{deal['source']} — {deal['category']}\n"
        f"*{deal['title']}*\n\n"
        f"💰 *Now:* {deal['current_price']}\n"
        f"~~Was: {deal['original_price']}~~\n"
        f"{bar} *{deal['discount']}% OFF!*\n\n"
        f"🔗 [View Deal]({deal['link']})"
    )

# ── Scheduled job ─────────────────────────────────────────────────────────────
async def scheduled_scan(context: ContextTypes.DEFAULT_TYPE):
    chat_id = context.job.data
    logger.info("Running scheduled scan for chat_id: %s", chat_id)

    await context.bot.send_message(chat_id=chat_id, text="🔍 Scanning for deals over 80% off…")

    try:
        deals = await run_all_scanners()
    except Exception as e:
        await context.bot.send_message(chat_id=chat_id, text=f"❌ Scan failed: {e}")
        return

    seen = load_seen()
    new_deals = []
    for deal in deals:
        did = deal_id(deal["title"], deal["current_price"], deal["source"])
        if did not in seen:
            new_deals.append((did, deal))

    if not new_deals:
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"✅ Scan done at {datetime.now().strftime('%H:%M')}. No new deals above 80% off found this hour."
        )
        return

    await context.bot.send_message(
        chat_id=chat_id,
        text=f"🎉 Found *{len(new_deals)} new deal(s)* above 80% off!",
        parse_mode="Markdown"
    )

    new_seen = set(seen)
    for did, deal in new_deals[:20]:  # Max 20 per scan
        try:
            msg = format_deal(deal)
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("🛍️ Buy Now", url=deal["link"])
            ]])
            if deal.get("image"):
                try:
                    await context.bot.send_photo(
                        chat_id=chat_id,
                        photo=deal["image"],
                        caption=msg,
                        parse_mode="Markdown",
                        reply_markup=kb,
                    )
                except Exception:
                    await context.bot.send_message(
                        chat_id=chat_id, text=msg,
                        parse_mode="Markdown", reply_markup=kb,
                        disable_web_page_preview=False,
                    )
            else:
                await context.bot.send_message(
                    chat_id=chat_id, text=msg,
                    parse_mode="Markdown", reply_markup=kb,
                    disable_web_page_preview=False,
                )
            new_seen.add(did)
            await asyncio.sleep(0.5)  # Avoid Telegram flood limits
        except Exception as e:
            logger.warning("Error sending deal: %s", e)

    save_seen(new_seen)

# ── Handlers ──────────────────────────────────────────────────────────────────
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id

    # Remove existing jobs for this chat
    current_jobs = context.job_queue.get_jobs_by_name(str(chat_id))
    for job in current_jobs:
        job.schedule_removal()

    # Schedule hourly scan
    context.job_queue.run_repeating(
        scheduled_scan,
        interval=SCAN_INTERVAL_SECONDS,
        first=5,  # First scan in 5 seconds
        name=str(chat_id),
        data=chat_id,
    )

    await update.message.reply_text(
        "👋 *Welcome to Deal Hunter Bot!*\n\n"
        "🔍 I scan these sites every hour:\n"
        "• 🛒 Amazon.sa\n"
        "• 🟡 Noon.com\n"
        "• 🔵 Extra.com.sa\n\n"
        "📦 Categories: Electronics, Mobile & Tablets\n"
        "🔥 Alert threshold: *80%+ discount*\n\n"
        "✅ *Scanning started! First scan in 5 seconds.*\n\n"
        "Commands:\n"
        "/start — Start scanning\n"
        "/scan — Manual scan now\n"
        "/stop — Stop scanning\n"
        "/status — Check bot status",
        parse_mode="Markdown",
    )

async def manual_scan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    msg = await update.message.reply_text("🔍 Running manual scan… please wait.")
    try:
        deals = await run_all_scanners()
    except Exception as e:
        await msg.edit_text(f"❌ Scan failed: {e}")
        return

    seen = load_seen()
    new_deals = [(deal_id(d["title"], d["current_price"], d["source"]), d)
                 for d in deals
                 if deal_id(d["title"], d["current_price"], d["source"]) not in seen]

    if not new_deals:
        all_count = len(deals)
        await msg.edit_text(
            f"✅ Scan complete!\n\n"
            f"📦 Products checked: {all_count}\n"
            f"🔥 New deals above 80% off: 0\n\n"
            f"_All current deals were already shown before._",
            parse_mode="Markdown"
        )
        return

    await msg.edit_text(f"🎉 Found *{len(new_deals)} new deal(s)!* Sending now…", parse_mode="Markdown")

    new_seen = set(seen)
    for did, deal in new_deals[:15]:
        try:
            msg_text = format_deal(deal)
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🛍️ Buy Now", url=deal["link"])]])
            if deal.get("image"):
                try:
                    await context.bot.send_photo(
                        chat_id=chat_id, photo=deal["image"],
                        caption=msg_text, parse_mode="Markdown", reply_markup=kb,
                    )
                except Exception:
                    await context.bot.send_message(
                        chat_id=chat_id, text=msg_text,
                        parse_mode="Markdown", reply_markup=kb,
                    )
            else:
                await context.bot.send_message(
                    chat_id=chat_id, text=msg_text,
                    parse_mode="Markdown", reply_markup=kb,
                )
            new_seen.add(did)
            await asyncio.sleep(0.5)
        except Exception as e:
            logger.warning("Send error: %s", e)

    save_seen(new_seen)

async def stop_scanning(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    jobs = context.job_queue.get_jobs_by_name(str(chat_id))
    if jobs:
        for job in jobs:
            job.schedule_removal()
        await update.message.reply_text("⏹️ Deal scanning stopped. Send /start to resume.")
    else:
        await update.message.reply_text("ℹ️ No active scan. Send /start to begin.")

async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    jobs = context.job_queue.get_jobs_by_name(str(chat_id))
    seen = load_seen()
    if jobs:
        next_run = jobs[0].next_t
        next_str = next_run.strftime("%H:%M:%S") if next_run else "soon"
        await update.message.reply_text(
            f"✅ *Bot is active*\n\n"
            f"⏰ Next scan: {next_str}\n"
            f"🔁 Scan interval: Every 1 hour\n"
            f"📋 Deals tracked so far: {len(seen)}\n"
            f"🔥 Min discount threshold: {MIN_DISCOUNT_PCT}%\n\n"
            f"Sites: Amazon.sa | Noon.com | Extra.com.sa\n"
            f"Categories: Electronics | Mobile & Tablets",
            parse_mode="Markdown"
        )
    else:
        await update.message.reply_text("⏹️ Bot is not scanning. Send /start to begin.")

# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise ValueError("TELEGRAM_BOT_TOKEN not set!")

    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("scan", manual_scan))
    app.add_handler(CommandHandler("stop", stop_scanning))
    app.add_handler(CommandHandler("status", status))

    logger.info("Deal Hunter Bot running…")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
