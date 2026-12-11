# Kalshi 15-Minute Metals Alert Bot

An **alert-only** bot for the Kalshi 15-minute gold and silver markets
(`KXGOLD15M`, `KXSILVER15M`). It watches the price feed and the live contract
and sends you a Telegram message the moment a setup triggers.

> **It never places a trade.** The Kalshi client can only issue `GET` requests
> against a small allow-list of market-data endpoints. Any path containing
> `/orders`, `/portfolio`, `/trades`, `/transactions`, `/positions`,
> `/resting` or `/cancel` raises `KalshiReadOnlyError` before a request is
> made — there is no order-placing code anywhere in this project, and
> `tests/test_safety_and_commands.py` locks that guarantee down.

---

## 1. What you get

| Feature | Where |
|---|---|
| Setup A – Dip Reversal | `kalshi_alerts/setups.py` → `setup_dip()` |
| Setup B – Momentum Scalp | `kalshi_alerts/setups.py` → `setup_momentum()` |
| Setup C – Overreaction Fade | `kalshi_alerts/setups.py` → `setup_fade()` |
| 3 filters (trend / correlation / DXY) | `kalshi_alerts/filters.py` |
| Telegram alerts + control commands | `kalshi_alerts/telegram.py`, `kalshi_alerts/commands.py` |
| Per-window cooldowns, TP follow-ups | `kalshi_alerts/alerter.py` |
| Metals trading-hours gating | `kalshi_alerts/schedule.py` |
| CSV log of every alert | `kalshi_alerts/csvlog.py` |
| Paper mode + replay | `kalshi_alerts/__main__.py`, `kalshi_alerts/replay.py` |
| All thresholds, one file | `config.yaml` |
| Secrets | `.env` (copy from `.env.example`) |

### File layout

```
config.yaml                 every threshold, per asset
.env                        secrets (never commit)
requirements.txt
kalshi_alerts/
    __main__.py              CLI: run / --paper / --check / --probe / --replay
    app.py                   wiring + the event loop
    config.py                YAML + runtime-override merge, /set and /toggle paths
    state.py                 atomic JSON store for toggles and /set values
    models.py                PriceTick, MarketSnapshot, Alert
    prices.py                pluggable price sources (pyth/goldapi/goldprice/yahoo)
    kalshi.py                read-only REST + websocket client
    history.py               rolling price / odds history
    setups.py                the three setups
    filters.py               trend / correlation / DXY
    schedule.py              Pyth session schedule (trading hours)
    alerter.py               cooldowns, take-profit tracking, health
    telegram.py              Bot API client + message formats
    csvlog.py                CSV alert log
    recorder.py / replay.py  record and replay raw ticks
    probe.py                 one-shot Kalshi API verification
deploy/
    install.sh               VPS installer
    kalshi-alerts.service    systemd unit
tests/                      unittest suite (42 tests)
logs/                       alerts.csv, paper_alerts.csv
state/                      runtime_state.json (toggles + /set values)
```

---

## 2. Quick start (local, 5 minutes)

```bash
python3 -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env              # then edit it
python -m kalshi_alerts --check    # validate config + secrets
python -m kalshi_alerts --paper    # paper run: prints alerts, sends nothing
python -m kalshi_alerts            # live run
python -m unittest discover -s tests
```

### `.env`

```ini
TELEGRAM_BOT_TOKEN=123456:ABC...   # from @BotFather
TELEGRAM_CHAT_ID=987654321          # from @userinfobot — only this id may control the bot
KALSHI_API_KEY=                     # optional, read-only market data does not need one
PYTH_API_KEY=                       # optional, see "Price sources"
```

**Getting the Telegram chat id:** message `@userinfobot` from your own
account; it replies with your numeric id. The bot only accepts commands from
exactly that id — every other chat is ignored and logged.

**Getting the bot token:** message `@BotFather` → `/newbot` → copy the token.

---

## 3. Price sources

| `price_source` | What it is | Key needed | Notes |
|---|---|---|---|
| `pyth_ws` | Pyth Hermes **WebSocket** — the settlement source, push based | `PYTH_API_KEY` | **Default.** Lowest latency: the feed pushes every price instead of us polling. Verified working 2026-12-11; falls back to REST if the socket drops. |
| `pyth` | Pyth Network (Hermes) over REST — the settlement source | `PYTH_API_KEY` | `GET /v2/updates/price/latest?ids[]=<feed id>` + `Authorization: Bearer <key>` → `200` (verified 2026-12-11). One request per second. |
| `goldapi` | `api.gold-api.com` spot XAU/XAG | none | **Free and keyless.** Used automatically when `price_source` is `pyth`/`pyth_ws` but `PYTH_API_KEY` is empty. |
| `goldprice` | `goldprice.dev` | `GOLDPRICE_API_KEY` | Free tier is 15 min delayed; Basic $19/mo live; Plus $39/mo adds a WebSocket stream. |
| `yahoo` | Yahoo Finance chart API | none | Delayed futures quotes, useful as a cross-check. |

Get a Pyth key by creating a free account at <https://app.pyth.com> (Pyth
Terminal). Check that your plan covers the `Metal.XAU/USD` and `Metal.XAG/USD`
feeds — the free tier is view-only, and metals coverage may require a paid
plan (Starter $500/mo, Pro $2,500/mo were the published tiers). The bot
degrades gracefully: with no key it runs on the free gold-api feed.

**Verified on 2026-12-11 with a real Hermes key** whose grant list explicitly
includes `Metal.XAU/USD` and `Metal.XAG/USD` (so the key covers both metals
feeds — the plan tier itself was not verified):

```bash
curl -s -H "Authorization: Bearer $PYTH_API_KEY" \
  "https://hermes.pyth.network/v2/updates/price/latest?ids[]=$GOLD_FEED_ID"
```

The response is `{"binary": {...}, "parsed": [{id, price: {price, expo, conf,
publish_time}, metadata, ema_price}]}`. The real price is
`int(price) * 10 ** expo` (gold `expo = -3`, silver `expo = -5`).

**The websocket (used by `price_source: pyth_ws`) — verified protocol:**

| Step | Message |
|---|---|
| Connect | `wss://hermes.pyth.network/ws`, header `Authorization: Bearer <key>` |
| Subscribe | `{"type": "subscribe", "ids": ["<feed id>"], "id": 1}` |
| Reply | `{"type": "response", "status": "success"}` |
| Update | `{"type": "price_update", "price_feed": {"id": ..., "price": {"price", "expo", "conf", "publish_time"}, "ema_price": {...}}}` |

Note the update carries the **spot** price; `ema_price` is the smoothed
average — the bot uses `price`, because that is what settles the contract.

**Clock skew, measured.** The metals feeds publish **once per second**, but
the `publish_time` they carry is stamped with the publisher's clock. On the
test machine the local clock ran **3.9–4.0 s ahead** of the publisher (constant
to within 50 ms over 20 s), so a naive "now − publish_time" made a perfectly
fresh price look 4 s stale. The bot now estimates that offset from the
smallest `(now − publish_time)` it ever observes and subtracts it: the
corrected age of a live price measures **0.2–0.6 s**. Keep the VPS clock NTP
synced anyway (`timedatectl`); the compensation is a safety net, not a
replacement for a correct clock.

**Staleness detection.** The bot keeps `publish_time` on every tick and the
health check uses the skew-corrected age: if the exchange publish time stops
advancing for longer than `health.stale_after_seconds`, you get an
`exchange publish time is Ns old` Telegram warning — that separates "the feed
stopped updating" from "my network is slow". The engine applies the same
limit: it refuses to fire an alert on a price that is older than
`health.stale_after_seconds`, so a feed that dies mid-window cannot produce a
phantom setup.

**When the socket drops.** The websocket reconnects with exponential backoff
(1 s → 15 s) and re-learns the clock offset on every reconnect. While it is
down the bot falls back to the REST endpoint, throttled to one request per
second per asset; the health check reports `price websocket disconnected` and
the REST price keeps the bot running at REST latency instead of breaking it.

---

## 4. The three setups

All thresholds live under `assets.<asset>.params` and are adjustable
**separately for gold and silver**, and at runtime with `/set`.

### Setup A — Dip Reversal (`params.dip`)

| Condition | Default |
|---|---|
| Price is **below** the contract target price | — |
| YES ask ≤ `max_entry_cents` | 15 ¢ |
| Minutes left in the window | 4 – 8 |
| Price bounced ≥ `bounce_pct` within `bounce_lookback_s` | 0.1 % / 60 s |

→ **Buy YES.** A dip that is already starting to come back.

### Setup B — Momentum Scalp (`params.momentum`)

| Condition | Default |
|---|---|
| Underlying moved ≥ `move_pct` within `lookback_s` | 0.08 % / 45 s |
| Contract odds moved **less** than `odds_move_max_cents` | 5 ¢ |
| Minutes left in the window | 5 – 12 |

→ **Buy YES / Buy NO** in the direction of the move, with a take-profit
target of `take_profit_cents` (default +12 ¢). You get a second Telegram
message when the TP price is reached.

### Setup C — Overreaction Fade (`params.fade`)

| Condition | Default |
|---|---|
| Minutes left in the window (early) | ≥ 10 |
| Price is far past the target | ≥ 0.15 % |
| Contract is one-sided | YES ≥ 85 ¢ or YES ≤ 15 ¢ |

→ **Buy the cheap side**, and only if it costs ≤ `max_entry_cents` (15 ¢).

---

## 5. Filters

Each filter is independently switchable per asset and lives under
`assets.<asset>.filters`. **When a filter is on, it must agree before the
alert fires.** A filter that cannot decide (not enough history, unreachable
data source) fails **open** and says so in the alert note — a flaky
dependency can never silently mute the bot.

| Filter | What it does | Config |
|---|---|---|
| `trend` | 1 H (or 4 H) trend from the bot's own price history. `allowed_trend`: `1` = only uptrends, `-1` = only downtrends, `0` = no restriction, `"same"` = the alert must follow the trend. `applies_to` limits it to specific setups (default `dip_buy_yes`). | `lookback_minutes`, `min_history_minutes`, `allowed_trend`, `applies_to` |
| `correlation` | Gold vs silver. `mode: confirm` = the other metal must move the same way as the alert; `mode: diverge` = the two metals must **not** be strongly correlated (`abs(corr) ≤ max_abs_corr`). | `mode`, `window_minutes`, `min_samples`, `max_abs_corr` |
| `dxy` | US Dollar Index (Yahoo chart endpoint, keyless). `require_agreement: true` = block when DXY moves *against* the alert beyond `max_change_pct`; `false` = block on any move beyond it. | `lookback_minutes`, `max_change_pct`, `require_agreement` |

---

## 6. Telegram controls

Only the configured chat id is accepted. Every change is written to
`state/runtime_state.json` (atomic write) and merged over `config.yaml` at
startup, so **changes survive a restart**.

| Command | Effect |
|---|---|
| `/status` | Per asset: contract, target price, YES ask, time left, price, session open/closed, every setup/filter on-off state and all current numbers |
| `/toggle <asset> <setup\|filter> <on\|off>` | e.g. `/toggle gold dip off`, `/toggle silver dxy on` (omit the value to flip) |
| `/set <asset> <setting> <value>` | e.g. `/set gold max_entry 12` |
| `/pause` | Stop all alerts (persisted) |
| `/resume` | Start alerts again |
| `/settings` | List every setting you can change |
| `/help` | Short help |

Settable names: `max_entry`, `dip_min_minutes`, `dip_max_minutes`,
`dip_bounce_pct`, `dip_bounce_lookback_s`, `mom_move_pct`, `mom_lookback_s`,
`mom_odds_max_move_cents`, `mom_min_minutes`, `mom_max_minutes`,
`mom_take_profit_cents`, `fade_min_minutes`, `fade_spike_pct`,
`fade_extreme_yes_cents`, `fade_extreme_no_cents`.

Toggleable names: `dip`, `momentum`, `fade` (setups) and `trend`,
`correlation`, `dxy` (filters).

The same thing from the shell: `python -m kalshi_alerts --set gold max_entry 12`.

---

## 7. Reliability

* **Cooldown** — one alert per setup per contract window (hard rule) plus a
  global cooldown per asset+setup across windows (`global_cooldown_seconds`,
  default 60 s).
* **Health checks** — every 10 s the bot checks feed age. If a price feed
  goes stale (`health.stale_after_seconds`, default 45 s) or the Kalshi side
  stops answering, you get a Telegram message; you get another when it
  recovers.
* **Trading hours** — the bot downloads Pyth's own session schedule for each
  feed (free, keyless, authoritative) and stays quiet outside the metals
  session, on weekends and on holidays. If the schedule cannot be parsed it
  fails open and keeps running.
* **Rollover** — the bot discovers the current contract itself and follows
  every new 15-minute contract, re-subscribing the websocket stream each time.
* **Rate limiting** — Telegram sends are capped at 20/minute.

---

## 8. Logging, paper mode, replay

**CSV log** — `logs/alerts.csv`, one row per alert:

```
timestamp, asset, setup, ticker, target_price, direction, entry_price,
odds_at_alert, take_profit, odds_at_tp, odds_at_expiry, final_outcome,
pnl_cents, notes
```

Rows are updated in place when the TP is hit and again when the contract
expires (`final_outcome` = `YES (win)` / `NO (loss)` / `expired`,
`pnl_cents` = gross cents per contract).

**Paper mode** — `--paper` prints the alert to the console instead of sending
it, and writes to `logs/paper_alerts.csv`. Nothing is traded either way; the
bot simply does not message you.

**Record & replay** — record a live session and test new thresholds against
it later, with no market risk and no network:

```bash
python -m kalshi_alerts --record recordings/session.jsonl   # run live and record
python -m kalshi_alerts --replay recordings/session.jsonl    # re-run the setups
```

The replay uses the exact same `evaluate()` function as the live bot.

---

## 9. Deploying 24/7 on a VPS (step by step)

The bot is a single Python process with four dependencies. Any small Linux
box works; a 1 GB / 1 vCPU instance is plenty (it idles at ~40 MB RSS).

### 9.1 DigitalOcean (recommended)

1. Create an account, then *Create → Droplet*.
2. Image **Ubuntu 24.04 LTS x64**, plan **Basic → 1 GB / $6 per month**
   (or 512 MB / $4 if you are happy with a tighter memory margin; 1 GB is
   the comfortable choice). Add your SSH key, pick a region near New York
   (the Kalshi API and Yahoo DXY are both US-hosted).
3. SSH in and run the installer:

   ```bash
   sudo apt update && sudo apt install -y git rsync
   git clone <your-repo> kalshi-alerts && cd kalshi-alerts
   sudo bash deploy/install.sh
   ```

4. Add your secrets and validate:

   ```bash
   sudo nano /opt/kalshi-alerts/.env
   sudo -u kalshibot bash -c "cd /opt/kalshi-alerts && venv/bin/python -m kalshi_alerts --check"
   sudo -u kalshibot bash -c "cd /opt/kalshi-alerts && venv/bin/python -m kalshi_alerts --probe"
   ```

5. Start it and watch:

   ```bash
   systemctl start kalshi-alerts
   journalctl -u kalshi-alerts -f
   ```

6. Survive reboots: `sudo systemctl enable kalshi-alerts` (the installer
   already did this).

### 9.2 AWS Lightsail

1. *Create instance* → **Linux/Unix** → **Ubuntu 24.04 LTS** → plan
   **$7/month (1 GB IPv4)** — also available as a $5 plan with IPv6-only
   networking (not suitable here, the bot needs outbound IPv4).
2. Connect via the browser-based SSH or your own SSH client.
3. Run exactly the same steps as 9.1 from step 3 onward.

### 9.3 Railway (zero-ops alternative)

1. `npm i -g @railway/cli && railway login && railway init`.
2. `railway add --plugin python` (or set the build to install
   `requirements.txt`), set the start command to `python -m kalshi_alerts`,
   and add the secrets as Railway variables.
3. `railway up`.

Railway's Hobby plan is $5/month minimum with usage-based charges. The bot
uses very little CPU, so the bill stays near the floor.

### 9.4 systemd cheat sheet

```bash
systemctl status kalshi-alerts      # status
systemctl restart kalshi-alerts     # restart (e.g. after editing config.yaml)
journalctl -u kalshi-alerts -f      # live log
journalctl -u kalshi-alerts -n 100  # last 100 lines
```

---

## 10. Price quote — what it costs to run this 24/7

The software is yours and free. These are the infrastructure prices, as
published when this was written (**December 2026**) — re-check the pricing
pages before you buy:

| Option | Spec | Monthly | One-off / notes |
|---|---|---|---|
| **DigitalOcean Basic 1 GB** (recommended) | 1 vCPU, 1 GB RAM, 25 GB SSD, 1 TB transfer | **$6.00** | No extra fee. Optional: a droplet backup snapshot +20 % of the price. |
| **DigitalOcean Basic 512 MB** | Cheapest workable option | **$4.00** | Fine with `goldapi`; tight if you enable all filters. |
| **AWS Lightsail Linux 1 GB** | 1 vCPU, 1 GB RAM, 40 GB SSD, 1 TB transfer | **$7.00** | AWS route if you already use the ecosystem. |
| **Railway Hobby** | Container, usage-based | **$5.00** minimum | Metered above that; this workload stays at the minimum. |
| **Cheapest domain** (optional) | e.g. `.xyz` / a subdomain | ≈ **$1–2/month** | Only if you want a hostname instead of the raw IP. |

**Total recommended setup: $6/month** (DigitalOcean 1 GB) plus an optional
~$12/year for a domain. Add-ons are priced separately in sections 11 and 12.

Operational notes:

* A 1 GB instance runs the bot at ~40 MB RSS; the only disk growth is
  `logs/alerts.csv` (a few rows per day) and `state/runtime_state.json`.
* Outbound traffic is tiny: a few hundred KB/hour (market polls + price
  ticks), far inside every plan's transfer allowance.
* Pick a US region — the Kalshi API, the Yahoo DXY endpoint and the Pyth
  catalogue are all US-hosted, and a distant region adds latency to your
  alerts.

---

## 11. Add-on 1 — economic news filter (quoted separately)

**Cost: $0.** The bot can consult a free, keyless macro-calendar feed that
covers CPI, FOMC decisions, employment reports, PPI, retail sales and
non-farm payrolls:

* Source: `https://api.cev-os.com/v1/macro-calendar` (published official
  BLS / BEA / Census / DOL / Federal Reserve release schedules — no key, no
  sign-up, no rate limit that matters at a 15-minute polling cadence).
* Config: `addons.macro_calendar` in `config.yaml` — `events`,
  `block_before_minutes`, `block_after_minutes` (default 15 before and 15
  after each release), `refresh_seconds`.
* Behaviour: while a high-impact event is inside its window, alerts are
  suppressed (or flagged, depending on the mode you pick) and Telegram tells
  you why.

If you would rather have a calendar with analyst commentary and automatic
"high impact" classification, the paid alternatives are roughly:

| Provider | Monthly | Notes |
|---|---|---|
| **Trading Economics** API | ~$49–199/mo | Widest coverage, futures calendar, API access |
| **Invest economic calendar** | ~$30–60/mo | Live calendar + API, per-seat pricing |
| **Finnhub** premium | ~$60/mo | Macro calendar endpoint, developer-friendly API |
| **CEV (free endpoint above)** | **$0** | Release dates only, no commentary — enough to block a window |

**Recommendation: start with the free endpoint.** For a 15-minute metals
bot, knowing *when* CPI lands matters much more than the commentary.

---

## 12. Add-on 2 — COMEX gold/silver futures feed (quoted separately)

| Provider | Plan | Monthly | Data you get |
|---|---|---|---|
| **Massive / Polygon Futures** | Developer | **$79** | COMEX GC (gold) + SI (silver) quotes, **10-minute delayed** |
| **Massive / Polygon Futures** | Advanced | **$199** | Same feeds, **real-time** (10 ms) |
| **Databento** | Standard | **$199** | Institutional-grade futures data, CME official, historical included |
| **goldprice.dev** | Plus | **$39** | Spot XAU/XAG WebSocket (2–4 ticks/s) — the cheapest real-time option, but **spot, not COMEX futures** |
| **goldprice.dev** | Basic | **$19** | Live spot REST only (no stream) |

My pick if you want this add-on:

* **Cheapest usable: goldprice.dev Plus, $39/month** — real-time ticks for
  spot gold and silver over WebSocket, and it plugs straight into the
  existing `prices.py` source interface.
* **Proper COMEX futures: Massive Advanced, $199/month** — real-time GC and
  SI, the benchmark the metals markets actually trade against.
* **If delayed data is acceptable: Massive Developer, $79/month** — half the
  price, 10-minute delay. For a 15-minute contract, a 10-minute delay on the
  *filter* signal is usually tolerable (it is used as a confirmation, not as
  the trigger).

Config: `addons.comex` in `config.yaml` (`provider`, `gold_symbol`, `silver_symbol`,
`require_agreement`, `max_divergence_pct`). The key goes in `.env` as
`MASSIVE_API_KEY`, `DATABENTO_API_KEY` or `GOLDPRICE_API_KEY`.

Note that the COMEX futures feed is a **filter/confirmation** input, never a
trigger: the trigger is always the 15-minute Kalshi contract plus the spot
price feed. A futures feed that disagrees with the contract by more than
`max_divergence_pct` can be configured to block an alert.

---

## 13. What is verified, and what still needs your one-time check

Being straight about this, because it matters before you trust the bot with
real money:

**Verified working** (tested from this machine):

* Pyth's price-feed **metadata** endpoint works without a key (needs a
  browser-like `User-Agent`, otherwise 403) and returns the session schedule
  in the exact format `schedule.py` parses.
* `https://api.gold-api.com/price/XAU` and `/price/XAG` return live spot
  prices with no credentials — this is the bot's default free feed.
* The schedule parser is unit-tested against the verbatim schedule string
  from both metal feeds (weekends, the daily 17:00–18:00 ET break, early
  closes and holidays).
* All 42 unit tests pass, including the read-only guarantee.

**Needs your one-time check on the VPS:**

* **The Kalshi API was unreachable from the development machine** (all
  Kalshi hosts time out here), so the exact JSON field names of the
  15-minute market object were never confirmed against the live API. The
  parser tries `target_price`, then `strike_price`, `expiration_value`,
  `strike`, and finally parses `"Target Price: $X"` / `"to beat $X"` out of
  the rules text. Run this once on the VPS:

  ```bash
  cd /opt/kalshi-alerts
  sudo -u kalshibot venv/bin/python -m kalshi_alerts --probe --ws-seconds 15
  ```

  It prints the raw market object and tells you which field the target price
  came from. If the target price is `NOT FOUND`, paste the raw object into
  `parse_target_price()` in `kalshi_alerts/kalshi.py` — it is a two-line
  change — and re-run the probe.
* **Pyth live prices need an API key** (`401` without one). **Resolved 2026-12-11:**
  with a Hermes key in `.env` whose grants include `Metal.XAU/USD` and
  `Metal.XAG/USD`, the `pyth_ws` source streams live prices for both metals
  over the websocket (verified: corrected price age 0.2–0.6 s, feed publishes
  1×/second), with REST as the automatic fallback if the socket drops.
  Without `PYTH_API_KEY` the bot transparently uses the keyless gold-api feed
  instead, which is spot XAU/USD from a free provider, not Pyth itself, so it
  can differ from the settlement price by a few cents.
* **Yahoo's DXY endpoint returns 403 from some regions/IPs.** It should work
  from a US VPS. If it does not, the DXY filter fails open and reports
  `DXY: unavailable (skipped)` in the alert notes instead of blocking it.

---

## 14. Troubleshooting

| Symptom | Fix |
|---|---|
| No alerts at all | `/status` — it shows the contract, the price and whether the metals session is open. Check `journalctl -u kalshi-alerts -f`. |
| "Contract: (none open right now)" | The series has no live 15-minute contract (outside the session, weekend, or the series ticker is wrong). |
| Alerts stop around 17:00 ET | Expected: that is the daily metals break, taken from Pyth's own schedule. |
| `401 unauthorized` from Pyth | Missing `PYTH_API_KEY`; the bot falls back to gold-api automatically. |
| Telegram says nothing | Check `TELEGRAM_CHAT_ID` (numeric, no `@`), and that you messaged *your* bot, not another. |
| `/set` works but is lost after a restart | `state/runtime_state.json` must be writable by the service user. |
| Alerts arrive but the prices look wrong | Check which price source is active: `python -m kalshi_alerts --check`. |

---

## 15. Adding another series (no code change)

Copy one `assets:` block in `config.yaml`:

```yaml
  bitcoin:
    enabled: true
    label: "BITCOIN 15M"
    series_ticker: KXBTC15M
    pyth_feed_id: <the feed id from https://hermes.pyth.network/v2/price_feeds>
    price_source: pyth
    respect_trading_hours: true
    params:
      max_entry_cents: 15
      dip:    { min_minutes_left: 4, max_minutes_left: 8, bounce_pct: 0.1, bounce_lookback_s: 60 }
      momentum: { move_pct: 0.08, lookback_s: 45, odds_move_max_cents: 5, min_minutes_left: 5, max_minutes_left: 12, take_profit_cents: 12 }
      fade:   { min_minutes_left: 10, spike_pct: 0.15, extreme_yes_cents: 85, extreme_no_cents: 15 }
    setups:
      dip: { enabled: true }
      momentum: { enabled: true }
      fade: { enabled: true }
    filters:
      trend: { enabled: false, lookback_minutes: 60, min_history_minutes: 20, applies_to: [dip_buy_yes], allowed_trend: 1 }
      correlation: { enabled: false, mode: confirm, window_minutes: 30, min_samples: 60, max_abs_corr: 0.9 }
      dxy: { enabled: false, lookback_minutes: 15, max_change_pct: 0.15, require_agreement: false }
```

The bot picks it up on the next start. `/toggle` and `/set` work for the new
asset immediately. For a non-metals series you normally also want
`respect_trading_hours: false`, and for an asset that is not gold/silver you
may want to disable the correlation filter (it compares each asset with the
*next* configured asset).

---

## 16. Sources

* Kalshi REST: `https://api.electrum.kalshi.com/trade-api/v2/markets?series_ticker=KXSILVER15M&status=open`
* Kalshi websocket: `wss://api.electrum.kalshi.com/trade-api/ws/v2` (channel `market_ticker`)
* Kalshi 15-minute market example: <https://kalshi.com/markets/kxsilver15m/silver-15minute/kxsilver15m-26nov091115>
* Pyth Hermes metadata: `https://hermes.pyth.network/v2/price_feeds/<feed id>`
* Gold feed id (`Metal.XAU/USD`): `765d2ba906dbc32ca17cc11f5310a89e9ee1f6420508c63861f2f8ba4ee34bb2`
* Silver feed id (`Metal.XAG/USD`): `f2fb02c32b055c805e7238d628e5e9dadef274376114eb1f012337cabe93871e`
* Spot fallback: `https://api.gold-api.com/price/XAU`
* DXY: `https://query1.finance.yahoo.com/v8/finance/chart/DX-Y.NYB`
* Macro calendar: `https://api.cev-os.com/v1/macro-calendar`
* Pricing pages: <https://www.digitalocean.com/pricing/droplets>, <https://aws.amazon.com/lightsail/pricing/>, <https://railway.com/pricing>, <https://massive.com/pricing>, <https://databento.com/pricing>, <https://goldprice.dev/comparison/polygon-io>
* Settlement mechanics: <https://predictionmarketspicks.com/articles/how-kalshi-15-minute-markets-settle>

---

*This bot is a notification tool. It places no orders, gives no investment
advice, and settles nothing. Every threshold is yours to tune — start in
paper mode and watch what it would have told you before you act on it.*
