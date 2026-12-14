# Chrome Hearts Drop Monitor → Discord

Checks chromehearts.com every few minutes and posts to a Discord channel when:

- **a new product appears** (embed with name, price, stock, image, link)
- **a new category page appears** — drops like hoodies, eyewear and sweatpants often live on
  pages that aren't in the nav menu, but they're in the site's sitemap, which this reads
- **an empty category goes live** (went from 0 products to some)
- **hidden drops** — some drops (e.g. `/silichrome`) have no category page and aren't in the sitemap or nav,
  but their products already appear in the site-wide product list, which this reads every run
- **page up, stock not live yet** (grey embed) — the product page exists but checkout isn't open.
  The monitor keeps checking it (for `CH_WATCH_NEW_HOURS`, default 72) and posts **STOCK LIVE** (green) the moment it opens,
  with every size/colour marked ✅ or ❌
- **restocks** (yellow embed) — see below
- **price changes** (blue embed) — "PRICE UP" / "PRICE DROP" with old → new price, read from the product grids (no extra requests)

## How restock detection works

The monitor remembers whether each product was buyable last time and alerts when it flips from sold out to available. It checks two ways:

1. **Listing pages (always on):** Chrome Hearts drops sold-out items from category pages. If a product disappears and later reappears, that's a restock. Costs no extra requests.
2. **Product pages (opt-in):** reads the stock data built into each product page, which catches a single size or colour coming back.
   - `CH_WATCH` — comma-separated product IDs or links you care about, e.g.
     `196451F3FOSZ02E,https://www.chromehearts.com/hoodie/...html`. Only these get checked every run. Cheap — best for GitHub Actions.
   - `CH_DEEP_CHECK=1` — checks *every* product page each run. Thorough but slower (about 1–2 seconds per product). Best with `--loop` on your own machine.

**Muted restocks:** restock alerts are off for `scents`, `baccarat`, `underwear`/`boxers-leggings` and `socks`,
and for anything with "incense" in the name. New products, stock-live and price alerts for them still come through.
Anything with "matchstick" in its name (the holder `148310SLVXXX186`, or any future version under a new ID) always alerts, is stock-checked every run, and gets a 🔥 in the title (`CH_PRIORITY_WORDS`).
Change these with the `CH_MUTE_RESTOCK`, `CH_MUTE_RESTOCK_WORDS` and `CH_ALWAYS_ALERT` variables (comma-separated).

`CH_COOLDOWN_MIN` (default 30) stops the same item pinging over and over if it flickers in and out of stock.

The first run just records what's already up (and posts "monitor is live"), so you only get pinged for new stuff.

---

## Step 1 — Make a Discord webhook (2 min)

1. In your server, right-click the channel you want alerts in → **Edit Channel** → **Integrations** → **Webhooks** → **New Webhook**.
2. Name it (e.g. "Chrome Hearts"), click **Copy Webhook URL**. Keep this private — anyone with it can post to your channel.

Optional ping: to tag a role, enable Developer Mode (User Settings → Advanced), right-click the role → Copy ID, and use `<@&THAT_ID>`. Or just use `@everyone`.

## Step 2 — Pick where it runs

### Option A: GitHub Actions (free, runs 24/7 without your PC) — recommended

1. Create a new **private** GitHub repo and upload everything in this folder (including the `.github` folder).
2. Repo → **Settings** → **Secrets and variables** → **Actions** → **New repository secret**:
   - `DISCORD_WEBHOOK_URL` = your webhook URL
   - `DISCORD_PING` = `@everyone` or `<@&ROLE_ID>` (optional)
   - Optional, under the **Variables** tab (not Secrets): `CH_WATCH` with the product IDs you want restock-checked, or `CH_DEEP_CHECK` = `1`
3. Go to the **Actions** tab → enable workflows → open "Chrome Hearts monitor" → **Run workflow**.
4. You should see "Chrome Hearts monitor is live" in Discord. After that it runs every ~5 minutes on its own.

Notes: GitHub's scheduler can lag a few minutes at busy times, and it pauses scheduled runs if the repo has no activity for 60 days (the state commits usually count as activity, but check back occasionally). If the logs show errors loading chromehearts.com, the site is probably blocking GitHub's servers. If that happens, use Option B.

### Option B: Run it on your own computer (faster checks)

```bash
pip install requests
# Mac/Linux
export DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/..."
export DISCORD_PING="@everyone"
# Windows PowerShell
$env:DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/..."

python ch_monitor.py --test        # confirm Discord works
python ch_monitor.py --loop 120    # check every 2 minutes, forever

# restock checks on every product page (Mac/Linux; on Windows use $env:CH_DEEP_CHECK="1")
export CH_DEEP_CHECK=1
```

Works only while your computer is on. A cheap always-on box (Raspberry Pi, or a free Oracle Cloud / $5 VPS) is the same commands.

## Tuning

- **Check speed:** keep it at 1–2 minutes or slower. Hammering the site gets your IP blocked.
- **Reset:** delete `state.json` to re-baseline (the next run won't alert).
- **What it can't see:** in-store-only releases. Chrome Hearts puts very little online, so pair this with their Instagram notifications.

## Files

| File | What it is |
|---|---|
| `ch_monitor.py` | The monitor |
| `requirements.txt` | Python dependency (`requests`) |
| `.github/workflows/monitor.yml` | GitHub Actions schedule |
| `state.json` | Created automatically — what's been seen so far |
