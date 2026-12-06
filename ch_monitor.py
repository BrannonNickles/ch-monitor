#!/usr/bin/env python3
"""
Chrome Hearts drop monitor -> Discord.

How it works
------------
chromehearts.com runs on Salesforce Commerce Cloud. New drops show up in two ways:
  1. A brand-new category page appears (e.g. /hoodie, /eyewear). Many of these are
     NOT in the nav menu, but they are listed in the site's sitemap.
  2. New product pages appear inside a category, at URLs like
     /socks/ch-logo-socks/176354XXXXXX349.html  (the last segment is the product ID).

Every run, this script:
  - reads the sitemap + homepage to get every category,
  - scrapes every category page for product links,
  - compares against what it saw last time (state.json),
  - posts a Discord embed for every new category / new product / category going live.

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
"""

import argparse
import json
import os
import random
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from html import unescape
from urllib.parse import urljoin, urlparse

import requests

BASE = "https://www.chromehearts.com"
SITEMAP_INDEX = f"{BASE}/sitemap_index.xml"
STATE_FILE = os.environ.get("CH_STATE_FILE", "state.json")
WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
PING = os.environ.get("DISCORD_PING", "").strip()

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# Product URL: /<category>/<slug>/<PRODUCTID>.html
PRODUCT_RE = re.compile(r"^/(?P<cat>[a-z0-9-]+)/(?P<slug>[a-z0-9-]+)/(?P<pid>[A-Za-z0-9]{8,})\.html$")
# Paths on the site that are never categories
NON_CATEGORY = {
    "", "login", "cart", "contact", "locations.html", "magazine.html", "general.html",
    "terms.html", "privacy.html", "disclosure.html", "account", "checkout", "search",
    "wishlist", "sitemap_index.xml",
}

CH_RED = 0xB0001E
RESTOCK_YELLOW = 0xF5C518

# Restock options
# CH_DEEP_CHECK=1   -> open every product page each run to check stock (catches size restocks,
#                      but ~1 extra request per product; best with --loop on your own machine)
# CH_WATCH=ids/urls -> comma-separated product IDs or URLs to stock-check every run
#                      even with deep check off (cheap way to watch the pieces you want)
# CH_COOLDOWN_MIN   -> don't re-alert the same product within this many minutes (default 30)
DEEP_CHECK = os.environ.get("CH_DEEP_CHECK", "").strip().lower() in ("1", "true", "yes")
WATCH = {w.strip().rstrip("/").split("/")[-1].replace(".html", "")
         for w in os.environ.get("CH_WATCH", "").split(",") if w.strip()}
COOLDOWN_MIN = float(os.environ.get("CH_COOLDOWN_MIN", "30"))
session = requests.Session()
session.headers.update(HEADERS)


# ---------------------------------------------------------------- fetching
def get(url, retries=3):
    for attempt in range(retries):
        try:
            r = session.get(url, timeout=25)
            if r.status_code == 200:
                return r.text
            if r.status_code == 404:
                return None
            log(f"  {r.status_code} on {url}")
        except requests.RequestException as e:
            log(f"  error on {url}: {e}")
        time.sleep(2 + attempt * 3)
    return None


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


# ---------------------------------------------------------------- parsing
def normalize_category(url):
    """Turn a category URL into a stable key, or None if it isn't a category."""
    p = urlparse(urljoin(BASE, url))
    if p.netloc and "chromehearts.com" not in p.netloc:
        return None
    # Search-Show?cgid=SWEATPANTS style URLs
    m = re.search(r"[?&]cgid=([^&]+)", p.query)
    if m:
        return f"cgid:{m.group(1)}"
    path = p.path.strip("/")
    if "/" in path or path.lower() in NON_CATEGORY or path.startswith("on/") or "." in path:
        return None
    return path.lower()


def category_url(key):
    if key.startswith("cgid:"):
        return f"{BASE}/on/demandware.store/Sites-ChromeHearts-Site/en_US/Search-Show?cgid={key[5:]}&sz=200"
    return f"{BASE}/{key}?sz=200"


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


def products_from_category(key):
    html = get(category_url(key))
    if html is None:
        return None  # page missing / blocked -> don't treat as "empty"
    products = {}
    for href in links_in(html):
        p = urlparse(urljoin(BASE, href))
        if "chromehearts.com" not in p.netloc:
            continue
        m = PRODUCT_RE.match(p.path)
        if m:
            pid = m.group("pid")
            products.setdefault(pid, {
                "url": f"{BASE}{p.path}",
                "name": m.group("slug").replace("-", " ").upper(),
                "category": key,
            })
    return products


def meta(html, prop):
    m = re.search(
        rf'<meta[^>]+(?:property|name|itemprop)=["\']{re.escape(prop)}["\'][^>]*content=["\']([^"\']*)', html, re.I
    ) or re.search(
        rf'<meta[^>]+content=["\']([^"\']*)["\'][^>]*(?:property|name|itemprop)=["\']{re.escape(prop)}["\']', html, re.I
    )
    return unescape(m.group(1)).strip() if m else None


def product_details(url):
    """Best-effort name / price / image / availability from the product page."""
    html = get(url) or ""
    d = {}
    title = meta(html, "og:title")
    if title:
        d["name"] = title.split("|")[0].strip()
    img = meta(html, "og:image")
    if img:
        d["image"] = urljoin(BASE, img)
    price = meta(html, "price") or meta(html, "product:price:amount")
    if not price:
        m = re.search(r'"price"\s*:\s*"?([\d,]+(?:\.\d+)?)', html)
        price = m.group(1) if m else None
    if not price:
        m = re.search(r"\$\s?([\d,]+(?:\.\d{2})?)", html)
        price = m.group(1) if m else None
    if price:
        d["price"] = f"${price}" if not price.startswith("$") else price
    avail = availability(html)
    if avail is True:
        d["stock"] = "In stock"
    elif avail is False:
        d["stock"] = "Sold out"
    d["available"] = avail
    return d


def availability(html):
    """True = buyable, False = sold out, None = couldn't tell.

    Salesforce Commerce Cloud product pages carry structured stock data. We read it in
    order of reliability: schema.org JSON-LD -> itemprop -> SFRA data attributes -> button text.
    """
    if not html:
        return None
    states = re.findall(r'schema\.org/(InStock|OutOfStock|SoldOut|PreOrder|LimitedAvailability|Discontinued)', html)
    if states:
        # one in-stock variant is enough to count as a restock
        return any(s in ("InStock", "PreOrder", "LimitedAvailability") for s in states)
    m = re.search(r'"(?:available|readyToOrder)"\s*:\s*(true|false)', html)
    if m:
        return m.group(1) == "true"
    m = re.search(r'data-available=["\'](true|false)["\']', html)
    if m:
        return m.group(1) == "true"
    low = html.lower()
    # add-to-cart button that is disabled = sold out
    if re.search(r'<button[^>]*add-to-cart[^>]*disabled', low):
        return False
    if "add to cart" in low or "add to bag" in low:
        return "sold out" not in low
    if "sold out" in low or "out of stock" in low:
        return False
    return None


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


def product_embed(pid, info, label="NEW PRODUCT", details=None):
    d = details if details is not None else product_details(info["url"])
    fields = [{"name": "Category", "value": info["category"], "inline": True}]
    if d.get("price"):
        fields.append({"name": "Price", "value": d["price"], "inline": True})
    if d.get("stock"):
        fields.append({"name": "Stock", "value": d["stock"], "inline": True})
    fields.append({"name": "Product ID", "value": pid, "inline": False})
    e = {
        "title": f"{label}: {d.get('name') or info['name']}",
        "url": info["url"],
        "color": RESTOCK_YELLOW if "RESTOCK" in label else CH_RED,
        "fields": fields,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "footer": {"text": "chromehearts.com"},
    }
    if d.get("image"):
        e["thumbnail"] = {"url": d["image"]}
    return e


def category_embed(key, count, label):
    url = category_url(key).replace("?sz=200", "").replace("&sz=200", "")
    return {
        "title": f"{label}: /{key}",
        "url": url,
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
def recently_alerted(rec):
    t = rec.get("last_alert")
    if not t:
        return False
    age = datetime.now(timezone.utc) - datetime.fromisoformat(t)
    return age.total_seconds() < COOLDOWN_MIN * 60


def check():
    prev = load_state()
    first_run = prev is None
    prev = prev or {"categories": {}, "products": {}}

    cats = categories_from_sitemap() | categories_from_homepage() | set(prev["categories"])
    if not cats:
        log("Couldn't reach chromehearts.com (or got blocked). Not saving anything this run.")
        return
    log(f"Checking {len(cats)} categories..." + (" (deep stock check on)" if DEEP_CHECK else ""))

    now = datetime.now(timezone.utc).isoformat()
    products = {pid: dict(rec) for pid, rec in prev["products"].items()}
    new_state = {"categories": {}, "products": products}
    alerts = []
    restocked = set()

    def alert(pid, label, details=None):
        rec = products[pid]
        if recently_alerted(rec):
            log(f"  (cooldown) skipping {label} for {pid}")
            return
        alerts.append(product_embed(pid, rec, label, details))
        rec["last_alert"] = now

    # ---- pass 1: category grids (new products + grid-based restocks)
    for key in sorted(cats):
        time.sleep(random.uniform(0.8, 2.0))  # be polite
        prods = products_from_category(key)
        old_count = prev["categories"].get(key, {}).get("count")
        if prods is None:
            # couldn't load - keep old info, don't alert
            if key in prev["categories"]:
                new_state["categories"][key] = prev["categories"][key]
            continue
        new_state["categories"][key] = {"count": len(prods)}

        if not first_run:
            if key not in prev["categories"]:
                alerts.append(category_embed(key, len(prods), "NEW CATEGORY"))
            elif not old_count and prods:
                alerts.append(category_embed(key, len(prods), "CATEGORY NOW LIVE"))

        # products from this category that dropped off the grid -> probably sold out
        for pid, rec in products.items():
            if rec.get("category") == key and pid not in prods:
                rec["in_grid"] = False

        for pid, info in prods.items():
            if pid not in products:
                products[pid] = {**info, "first_seen": now, "in_grid": True}
                if not first_run:
                    alert(pid, "NEW PRODUCT")
            else:
                rec = products[pid]
                was_gone = rec.get("in_grid") is False
                rec.update(url=info["url"], category=key, in_grid=True)
                if was_gone and not first_run:
                    rec["available"] = True
                    restocked.add(pid)
                    alert(pid, "RESTOCK")
        log(f"  /{key}: {len(prods)} products")

    # ---- pass 2: product-page stock checks (size/colour restocks)
    to_check = [pid for pid, r in products.items()
                if pid not in restocked and (pid in WATCH or (DEEP_CHECK and r.get("in_grid")))]
    if to_check:
        log(f"Stock-checking {len(to_check)} product page(s)...")
    for pid in to_check:
        time.sleep(random.uniform(0.8, 2.0))
        rec = products[pid]
        d = product_details(rec["url"])
        now_avail = d.get("available")
        if now_avail is None:
            continue  # couldn't tell; keep previous state
        was_avail = rec.get("available")
        rec["available"] = now_avail
        if was_avail is False and now_avail is True and not first_run:
            alert(pid, "RESTOCK", d)
        elif was_avail is True and now_avail is False:
            log(f"  sold out: {rec.get('name')} ({pid})")

    if not new_state["categories"]:
        log("Every category page failed to load - probably blocked. Not saving this run.")
        return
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
    elif alerts:
        log(f"{len(alerts)} alert(s) - sending to Discord")
        kinds = {("RESTOCK" if "RESTOCK" in e["title"] else "DROP") for e in alerts}
        msg = "Chrome Hearts " + " + ".join(sorted(k.lower() for k in kinds)) + " detected"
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
