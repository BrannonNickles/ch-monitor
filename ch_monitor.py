#!/usr/bin/env python3
"""
Chrome Hearts drop monitor -> Discord.

How it works
------------
chromehearts.com runs on Salesforce Commerce Cloud. New drops show up in three ways:
  1. A brand-new category page appears (e.g. /hoodie, /eyewear). Some are in the sitemap.
  2. New product pages appear, at URLs like /socks/ch-logo-socks/176354XXXXXX349.html
     (the last segment is the product ID).
  3. Hidden drops: the category page itself redirects to the homepage and isn't linked
     anywhere (e.g. /silichrome), but the products are already listed in the site-wide
     "root" product grid - often before stock is live.

Every run, this script:
  - reads the site-wide product grid (catches hidden drops),
  - reads the sitemap + homepage to get every category, and pages through every category grid,
  - for new products, reads the stock API to tell "page is up, stock not live yet" apart
    from "in stock", and keeps checking not-yet-live products until stock goes live,
  - posts a Discord embed for new categories / new products / stock going live / restocks.

The first run only records what's already there (no alerts), so you don't get spammed.

Usage
-----
  python ch_monitor.py              # one check (what GitHub Actions runs)
  python ch_monitor.py --loop 120   # keep running, check every 120 seconds (run on your PC)
  python ch_monitor.py --test       # send a test message to Discord and exit

Config (environment variables)
------------------------------
  DISCORD_WEBHOOK_URL   required - Discord channel webhook URL
  DISCORD_PING          optional - e.g. "@everyone" or "<@&ROLE_ID>" to ping on drops
  CH_STATE_FILE         optional - path to the state file (default: state.json)
  CH_WATCH              optional - comma-separated product IDs/URLs to stock-check every run
  CH_DEEP_CHECK         optional - 1 = stock-check every listed product every run
  CH_COOLDOWN_MIN       optional - don't repeat the same alert for a product within N minutes (30)
  CH_WATCH_NEW_HOURS    optional - keep checking a new, not-yet-live product for N hours (72)
"""

import argparse
import json
import os
import random
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from html import unescape
from urllib.parse import urljoin, urlparse

import requests

BASE = "https://www.chromehearts.com"
STORE = f"{BASE}/on/demandware.store/Sites-ChromeHearts-Site/en_US"
SITEMAP_INDEX = f"{BASE}/sitemap_index.xml"
STATE_FILE = os.environ.get("CH_STATE_FILE", "state.json")
WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
PING = os.environ.get("DISCORD_PING", "").strip()
STATE_VERSION = 2

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# Product URL: /<category>/<slug>/<PRODUCTID>.html  (bundle IDs contain "_", e.g. 175364_216257)
PRODUCT_RE = re.compile(r"^/(?P<cat>[a-z0-9-]+)/(?P<slug>[a-z0-9-]+)/(?P<pid>[A-Za-z0-9_]{6,})\.html$")
# Paths on the site that are never categories
NON_CATEGORY = {
    "", "login", "cart", "contact", "locations.html", "magazine.html", "general.html",
    "terms.html", "privacy.html", "disclosure.html", "account", "checkout", "search",
    "wishlist", "sitemap_index.xml",
}
# Product grids return at most 12 tiles per request, whatever sz= says, so we page.
PAGE_SIZE = 12
MAX_PAGES = 40

CH_RED = 0xB0001E
RESTOCK_YELLOW = 0xF5C518
LIVE_GREEN = 0x2ECC71
PRICE_BLUE = 0x3498DB
PENDING_GREY = 0x95A5A6

DEEP_CHECK = os.environ.get("CH_DEEP_CHECK", "").strip().lower() in ("1", "true", "yes")
WATCH = {w.strip().rstrip("/").split("/")[-1].split("?")[0].replace(".html", "")
         for w in os.environ.get("CH_WATCH", "").split(",") if w.strip()}
COOLDOWN_MIN = float(os.environ.get("CH_COOLDOWN_MIN", "30"))
WATCH_NEW_HOURS = float(os.environ.get("CH_WATCH_NEW_HOURS", "72"))


def _csv(name, default):
    return {x.strip().lower() for x in os.environ.get(name, default).split(",") if x.strip()}


# No RESTOCK alerts for these categories (by URL path) or for products whose name contains
# any of the CH_MUTE_RESTOCK_WORDS. New products, stock-live and price alerts still come through.
MUTE_RESTOCK_CATS = _csv("CH_MUTE_RESTOCK", "scents,baccarat,underwear,boxers-leggings,socks")
MUTE_RESTOCK_WORDS = _csv("CH_MUTE_RESTOCK_WORDS", "incense")
# Always alert on these product IDs, even inside a muted category, and stock-check them every run.
ALWAYS_ALERT = {x.upper() for x in _csv("CH_ALWAYS_ALERT", "148310SLVXXX186")}
WATCH |= ALWAYS_ALERT
# Priority: any product whose name contains one of these words (including future versions
# with new IDs) always alerts, is stock-checked every run, and gets a 🔥 in the alert title.
PRIORITY_WORDS = _csv("CH_PRIORITY_WORDS", "matchstick")


def is_priority(pid, rec):
    name = (rec.get("name") or "").lower() + " " + (rec.get("url") or "").lower()
    return pid.upper() in ALWAYS_ALERT or any(w in name for w in PRIORITY_WORDS)


def restock_muted(pid, rec):
    if is_priority(pid, rec):
        return False
    name = (rec.get("name") or "").lower()
    return rec.get("category", "").lower() in MUTE_RESTOCK_CATS or any(w in name for w in MUTE_RESTOCK_WORDS)
session = requests.Session()
session.headers.update(HEADERS)


# ---------------------------------------------------------------- fetching
def get(url, retries=3):
    """Page text, or None if missing. A redirect to the homepage counts as missing
    (that's what the site does for hidden categories and not-yet-public products)."""
    for attempt in range(retries):
        try:
            r = session.get(url, timeout=25)
            if r.status_code == 200:
                if r.history and urlparse(r.url).path in ("", "/") and urlparse(url).path not in ("", "/"):
                    return None
                return r.text
            if r.status_code == 404:
                return None
            log(f"  {r.status_code} on {url}")
        except requests.RequestException as e:
            log(f"  error on {url}: {e}")
        time.sleep(2 + attempt * 3)
    return None


def get_json(url, retries=1):
    text = get(url, retries)
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def polite():
    time.sleep(random.uniform(0.6, 1.5))


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


# ---------------------------------------------------------------- categories
def normalize_category(url):
    """Turn a category URL into a stable key, or None if it isn't a category."""
    p = urlparse(urljoin(BASE, url))
    if p.scheme not in ("http", "https") or "chromehearts.com" not in p.netloc:
        return None
    # Search-Show?cgid=SWEATPANTS style URLs
    m = re.search(r"[?&]cgid=([^&]+)", p.query)
    if m:
        return f"cgid:{m.group(1)}"
    path = p.path.strip("/")
    if "/" in path or path.lower() in NON_CATEGORY or path.startswith("on/") or "." in path:
        return None
    return path.lower()


def cgid_of(key):
    return key[5:] if key.startswith("cgid:") else key


def category_url(key):
    if key.startswith("cgid:"):
        return f"{STORE}/Search-Show?cgid={key[5:]}"
    return f"{BASE}/{key}"


def categories_from_sitemap():
    cats = set()
    idx = get(SITEMAP_INDEX)
    sitemap_urls = [f"{BASE}/sitemap_0.xml"]
    if idx:
        try:
            root = ET.fromstring(idx)
            found = [el.text.strip() for el in root.iter() if el.tag.endswith("loc") and el.text]
            if found:
                sitemap_urls = found
        except ET.ParseError:
            pass
    for sm in sitemap_urls:
        xml = get(sm)
        if not xml:
            continue
        try:
            root = ET.fromstring(xml)
        except ET.ParseError:
            continue
        for el in root.iter():
            if el.tag.endswith("loc") and el.text:
                key = normalize_category(el.text.strip())
                if key:
                    cats.add(key)
    return cats


def links_in(html):
    return [unescape(h) for h in re.findall(r'href=["\']([^"\']+)["\']', html or "")]


def categories_from_homepage():
    html = get(BASE + "/")
    cats = set()
    for href in links_in(html):
        key = normalize_category(href)
        if key:
            cats.add(key)
    return cats


# ---------------------------------------------------------------- product grids
def tile_prices(html):
    """pid -> price from the hidden <span class="product-metadata" data-price=...> on each tile."""
    prices = {}
    for chunk in (html or "").split('class="product-metadata')[1:]:
        span = chunk.split(">", 1)[0]
        m = re.search(r'data-price="([\d.,]+)"', span)
        link = re.search(r'href="([^"]+\.html)', chunk)
        pm = PRODUCT_RE.match(urlparse(urljoin(BASE, unescape(link.group(1)))).path) if link else None
        if m and pm:
            try:
                prices.setdefault(pm.group("pid"), float(m.group(1).replace(",", "")))
            except ValueError:
                pass
    return prices


def money(v):
    return f"${v:,.2f}"


def products_in(html):
    products = {}
    prices = tile_prices(html)
    for href in links_in(html):
        p = urlparse(urljoin(BASE, href))
        if "chromehearts.com" not in p.netloc:
            continue
        m = PRODUCT_RE.match(p.path)
        if m:
            products.setdefault(m.group("pid"), {
                "url": f"{BASE}{p.path}",
                "name": m.group("slug").replace("-", " ").upper(),
                "category": m.group("cat"),
            })
            if m.group("pid") in prices:
                products[m.group("pid")]["price"] = prices[m.group("pid")]
    return products


def paged_listing(url_for_start):
    """Page through a product grid. None if the first page couldn't be loaded."""
    products = {}
    for page in range(MAX_PAGES):
        html = get(url_for_start(page * PAGE_SIZE))
        if html is None:
            return None if page == 0 else products
        found = products_in(html)
        fresh = {k: v for k, v in found.items() if k not in products}
        products.update(fresh)
        if len(found) < PAGE_SIZE or not fresh:
            break
        polite()
    return products


def grid_listing(cgid):
    return paged_listing(lambda s: f"{STORE}/Search-UpdateGrid?cgid={cgid}&start={s}&sz={PAGE_SIZE}")


def products_from_category(key):
    """All products in a category. The site's path URL and its grid endpoint don't always
    agree, so we read both and combine. None only if neither could be loaded."""
    results = [grid_listing(cgid_of(key))]
    if not key.startswith("cgid:"):
        polite()
        results.append(paged_listing(lambda s: f"{BASE}/{key}?start={s}&sz={PAGE_SIZE}"))
    results = [r for r in results if r is not None]
    if not results:
        return None
    merged = {}
    for r in results:
        for pid, info in r.items():
            merged.setdefault(pid, info)
            if "price" not in merged[pid] and "price" in info:
                merged[pid]["price"] = info["price"]
    return merged


# ---------------------------------------------------------------- product stock
def meta(html, prop):
    m = re.search(
        rf'<meta[^>]+(?:property|name|itemprop)=["\']{re.escape(prop)}["\'][^>]*content=["\']([^"\']*)', html, re.I
    ) or re.search(
        rf'<meta[^>]+content=["\']([^"\']*)["\'][^>]*(?:property|name|itemprop)=["\']{re.escape(prop)}["\']', html, re.I
    )
    return unescape(m.group(1)).strip() if m else None


def stock_from_api(pid):
    """Name / price / image / stock per size from the site's Product-Variation JSON.
    Works even while the product page itself still redirects to the homepage."""
    data = get_json(f"{STORE}/Product-Variation?pid={pid}")
    p = (data or {}).get("product")
    if not p:
        return None
    d = {}
    if p.get("productName"):
        d["name"] = p["productName"]
    price = ((p.get("price") or {}).get("sales") or {}).get("formatted")
    if price:
        d["price"] = price
    imgs = (p.get("images") or {}).get("large") or (p.get("images") or {}).get("small") or []
    if imgs and imgs[0].get("url"):
        d["image"] = imgs[0]["url"]
    sizes = []
    for a in p.get("variationAttributes") or []:
        for v in a.get("values") or []:
            label = v.get("displayValue") or v.get("value")
            if label:
                sizes.append({"attr": a.get("displayName") or a.get("id"), "label": label,
                              "live": bool(v.get("selectable"))})
    d["sizes"] = sizes
    avail = p.get("available")
    d["available"] = bool(avail) if avail is not None else None
    msgs = (p.get("availability") or {}).get("messages") or []
    d["message"] = msgs[0] if msgs else None
    return d


def stock_from_page(url):
    """Fallback: scrape the product page HTML."""
    html = get(url)
    if not html:
        return None
    d = {}
    title = meta(html, "og:title")
    if title:
        d["name"] = title.split("|")[0].strip()
    img = meta(html, "og:image")
    if img:
        d["image"] = urljoin(BASE, img)
    price = meta(html, "price") or meta(html, "product:price:amount")
    if price:
        d["price"] = price if price.startswith("$") else f"${price}"
    d["available"] = availability(html)
    return d


def availability(html):
    """True = buyable, False = sold out, None = couldn't tell."""
    states = re.findall(r'schema\.org/(InStock|OutOfStock|SoldOut|PreOrder|LimitedAvailability|Discontinued)', html)
    if states:
        return any(s in ("InStock", "PreOrder", "LimitedAvailability") for s in states)
    m = re.search(r'"available"\s*:\s*(true|false)', html)
    if m:
        return m.group(1) == "true"
    low = html.lower()
    if re.search(r'<button[^>]*add-to-cart[^>]*disabled', low):
        return False
    if "add to cart" in low or "add to bag" in low:
        return "sold out" not in low
    if "sold out" in low or "out of stock" in low:
        return False
    return None


def product_stock(pid, url):
    return stock_from_api(pid) or stock_from_page(url) or {}


def live_labels(d):
    return sorted(s["label"] for s in d.get("sizes", []) if s["live"])


# ---------------------------------------------------------------- discord
def send(embeds, content=None):
    if not WEBHOOK:
        log("DISCORD_WEBHOOK_URL not set - would have sent:")
        for e in embeds:
            log(f"  {e.get('title')} {e.get('url', '')}")
        return
    for i in range(0, len(embeds), 10):  # Discord allows max 10 embeds per message
        payload = {"username": "Chrome Hearts Monitor", "embeds": embeds[i:i + 10]}
        if content and i == 0:
            payload["content"] = content
            payload["allowed_mentions"] = {"parse": ["everyone", "roles", "users"]}
        for _ in range(3):
            r = requests.post(WEBHOOK, json=payload, timeout=20)
            if r.status_code == 429:  # rate limited
                time.sleep(float(r.json().get("retry_after", 2)))
                continue
            if r.status_code >= 300:
                log(f"Discord error {r.status_code}: {r.text[:200]}")
            break
        time.sleep(1)


LABEL_COLORS = {
    "STOCK LIVE": LIVE_GREEN,
    "RESTOCK": RESTOCK_YELLOW,
    "NEW - STOCK NOT LIVE YET": PENDING_GREY,
    "PRICE UP": PRICE_BLUE,
    "PRICE DROP": PRICE_BLUE,
}


def product_embed(pid, info, label, d):
    fields = [{"name": "Category", "value": info["category"], "inline": True}]
    if d.get("price"):
        fields.append({"name": "Price", "value": d["price"], "inline": True})
    if d.get("available") is True:
        fields.append({"name": "Stock", "value": "In stock", "inline": True})
    elif d.get("available") is False:
        fields.append({"name": "Stock", "value": d.get("message") or "Not available", "inline": True})
    if d.get("sizes"):
        sizes = "  ".join(f"{s['label']} {'✅' if s['live'] else '❌'}" for s in d["sizes"])
        fields.append({"name": "Sizes / colours", "value": sizes[:1024], "inline": False})
    fields.append({"name": "Product ID", "value": pid, "inline": False})
    e = {
        "title": f"{label}: {d.get('name') or info['name']}"[:256],
        "url": info["url"],
        "color": LABEL_COLORS.get(label, CH_RED),
        "fields": fields,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "footer": {"text": "chromehearts.com"},
    }
    if label == "NEW - STOCK NOT LIVE YET":
        e["description"] = ("The page is up but checkout isn't open yet. "
                            "The monitor will keep checking and post again when stock goes live.")
    if d.get("image"):
        e["thumbnail"] = {"url": d["image"]}
    return e


def category_embed(key, count, label):
    return {
        "title": f"{label}: /{key}",
        "url": category_url(key),
        "description": f"{count} product(s) listed right now." if count else "No products listed yet - watch this one.",
        "color": CH_RED,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# ---------------------------------------------------------------- state
def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            return json.load(f)
    return None


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2, sort_keys=True)


# ---------------------------------------------------------------- main check
def recently_alerted(rec, label):
    t = (rec.get("alerts") or {}).get(label)
    if not t:
        return False
    age = datetime.now(timezone.utc) - datetime.fromisoformat(t)
    return age.total_seconds() < COOLDOWN_MIN * 60


def check():
    prev = load_state()
    first_run = prev is None
    prev = prev or {"categories": {}, "products": {}}
    # State from the old version only saw the first 12 products of each category and no
    # hidden categories. Re-baseline quietly instead of alerting on everything it missed.
    upgrading = not first_run and prev.get("version", 1) < STATE_VERSION
    quiet = first_run or upgrading

    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    products = {pid: dict(rec) for pid, rec in prev["products"].items()}
    new_state = {"version": STATE_VERSION, "categories": {}, "products": products}
    alerts = []
    new_pids = []
    seen = {}

    def alert(pid, label, d):
        rec = products[pid]
        if label == "RESTOCK" and restock_muted(pid, rec):
            log(f"  (muted) skipping RESTOCK for {rec.get('name')} ({pid})")
            return
        if recently_alerted(rec, label):
            log(f"  (cooldown) skipping {label} for {pid}")
            return
        e = product_embed(pid, rec, label, d)
        if is_priority(pid, rec):
            e["title"] = ("🔥 " + e["title"])[:256]
        alerts.append(e)
        rec.setdefault("alerts", {})[label] = now

    # ---- pass 1: site-wide grid (catches hidden categories) + every category grid
    root = grid_listing("root")
    if root is not None:
        seen.update(root)
        log(f"  site-wide grid: {len(root)} products")

    cats = (categories_from_sitemap() | categories_from_homepage() | set(prev["categories"])
            | {info["category"] for info in seen.values()})
    if not cats and root is None:
        log("Couldn't reach chromehearts.com (or got blocked). Not saving anything this run.")
        return
    log(f"Checking {len(cats)} categories..." + (" (deep stock check on)" if DEEP_CHECK else ""))

    failed = set()
    for key in sorted(cats):
        polite()
        prods = products_from_category(key)
        if prods is None:
            failed.add(key)
            if key in prev["categories"]:
                new_state["categories"][key] = prev["categories"][key]
            continue
        # a category whose own page redirects can still have products in the site-wide grid
        count = max(len(prods), sum(1 for i in seen.values() if i["category"] == key))
        for pid, info in prods.items():
            seen.setdefault(pid, info)
            if "price" not in seen[pid] and "price" in info:
                seen[pid]["price"] = info["price"]
        new_state["categories"][key] = {"count": count}
        old_count = prev["categories"].get(key, {}).get("count")
        if not quiet:
            if key not in prev["categories"]:
                alerts.append(category_embed(key, count, "NEW CATEGORY"))
            elif not old_count and count:
                alerts.append(category_embed(key, count, "CATEGORY NOW LIVE"))
        log(f"  /{key}: {count} products")

    if not seen:
        log("Every product grid came back empty or failed - probably blocked. Not saving this run.")
        return

    # ---- products that left / came back to the grids
    restocked = set()
    for pid, rec in products.items():
        if pid not in seen and root is not None and rec.get("category") not in failed:
            rec["in_grid"] = False
    for pid, info in seen.items():
        if pid not in products:
            products[pid] = {**info, "first_seen": now, "in_grid": True}
            new_pids.append(pid)
            continue
        rec = products[pid]
        was_gone = rec.get("in_grid") is False
        rec.update(url=info["url"], category=info["category"], in_grid=True)
        new_price, old_price = info.get("price"), rec.get("price")
        if new_price is not None:
            rec["price"] = new_price
            if old_price is not None and abs(new_price - old_price) >= 0.01 and not quiet:
                label = "PRICE UP" if new_price > old_price else "PRICE DROP"
                alert(pid, label, {"price": f"{money(old_price)} → {money(new_price)}"})
        if was_gone and not quiet:
            d = product_stock(pid, rec["url"])
            if d.get("available") is not False:
                rec["available"] = True
                restocked.add(pid)
                alert(pid, "RESTOCK", d)

    # ---- new products: say whether stock is live, and keep watching ones that aren't
    for pid in new_pids:
        polite()
        rec = products[pid]
        d = product_stock(pid, rec["url"])
        rec["available"] = d.get("available")
        rec["live_sizes"] = live_labels(d)
        if d.get("available") is not True:
            rec["watch_until"] = (now_dt + timedelta(hours=WATCH_NEW_HOURS)).isoformat()
        if not quiet:
            alert(pid, "NEW PRODUCT" if d.get("available") is not False else "NEW - STOCK NOT LIVE YET", d)
        log(f"  new: {rec['name']} ({pid}) available={d.get('available')}")

    # ---- pass 2: stock checks (watched, recently-dropped not-yet-live, or deep check)
    def watching(pid, r):
        wu = r.get("watch_until")
        return (pid in WATCH or is_priority(pid, r) or (DEEP_CHECK and r.get("in_grid"))
                or (wu and datetime.fromisoformat(wu) > now_dt))
    to_check = [pid for pid, r in products.items()
                if pid not in restocked and pid not in new_pids and watching(pid, r)]
    if to_check:
        log(f"Stock-checking {len(to_check)} product(s)...")
    for pid in to_check:
        polite()
        rec = products[pid]
        d = product_stock(pid, rec["url"])
        now_avail = d.get("available")
        if now_avail is None:
            continue  # couldn't tell; keep previous state
        was_avail = rec.get("available")
        old_live = set(rec.get("live_sizes") or [])
        new_live = set(live_labels(d))
        rec["available"] = now_avail
        rec["live_sizes"] = sorted(new_live)
        if now_avail and rec.get("watch_until"):
            rec.pop("watch_until", None)  # it's live; normal restock tracking from here
            if not quiet:
                alert(pid, "STOCK LIVE", d)
        elif was_avail is False and now_avail is True and not quiet:
            alert(pid, "RESTOCK", d)
        elif now_avail and was_avail and (new_live - old_live) and old_live and not quiet:
            alert(pid, "RESTOCK", d)  # a size/colour came back
        elif was_avail is True and now_avail is False:
            log(f"  sold out: {rec.get('name')} ({pid})")

    save_state(new_state)

    if first_run:
        log(f"First run: saved {len(products)} products across "
            f"{len(new_state['categories'])} categories. Alerts start next run.")
        send([{
            "title": "Chrome Hearts monitor is live",
            "description": f"Watching {len(new_state['categories'])} categories and "
                           f"{len(products)} products for drops and restocks.",
            "color": CH_RED,
        }])
    elif upgrading:
        log(f"Upgraded state: {len(new_pids)} products the old version couldn't see.")
        lines = [f"[{products[p]['name']}]({products[p]['url']})"
                 + (" - not live yet, watching" if products[p].get("watch_until") else "")
                 for p in new_pids]
        send([{
            "title": "Chrome Hearts monitor upgraded",
            "description": ("Now reading the site-wide product list and every page of each category. "
                            f"Found {len(new_pids)} product(s) the old version couldn't see:\n"
                            + "\n".join(lines))[:4000],
            "color": CH_RED,
        }])
    elif alerts:
        log(f"{len(alerts)} alert(s) - sending to Discord")
        kinds = set()
        for e in alerts:
            t = e["title"].removeprefix("🔥 ")
            kinds.add("stock live" if t.startswith("STOCK LIVE") else
                      "restock" if t.startswith("RESTOCK") else
                      "price change" if t.startswith("PRICE") else "drop")
        msg = "Chrome Hearts " + " + ".join(sorted(kinds)) + " detected"
        if any(e["title"].startswith("🔥") for e in alerts):
            msg = "🔥 PRIORITY ITEM - " + msg
        send(alerts, content=f"{PING} {msg}".strip())
    else:
        log("Nothing new.")


def main():
    ap = argparse.ArgumentParser(description="Chrome Hearts drop monitor")
    ap.add_argument("--loop", type=int, metavar="SECONDS", help="keep checking every N seconds")
    ap.add_argument("--test", action="store_true", help="send a test Discord message and exit")
    args = ap.parse_args()

    if args.test:
        send([{"title": "Test - Chrome Hearts monitor", "description": "Webhook works.",
               "url": BASE, "color": CH_RED}], content=PING or None)
        log("Test message sent.")
        return

    if not args.loop:
        check()
        return
    while True:
        try:
            check()
        except Exception as e:  # keep the loop alive
            log(f"Check failed: {e}")
        time.sleep(max(30, args.loop) + random.uniform(0, 15))


if __name__ == "__main__":
    sys.exit(main())
