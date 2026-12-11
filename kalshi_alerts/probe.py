"""One-shot verification of the Kalshi side of the bot.

The Kalshi API could not be reached from the development machine, so the
exact JSON field names for the 15-minute contracts were never confirmed
against the live API. Run this on the VPS (or anywhere with Kalshi access)
once, and it prints:

* which endpoint works and what the raw market object looks like,
* which field the target ("to beat") price was read from,
* how close the contract expiry time is,
* whether the websocket connects and delivers ``market_ticker`` frames.

Usage::

    python -m kalshi_alerts --probe
    python -m kalshi_alerts --probe --asset gold --ws-seconds 15
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any, Dict, List, Optional

from .config import Config
from .kalshi import (BASE_URL, KalshiClient, KalshiStream, WS_URL,
                     parse_market, parse_target_price)

#: Fields we try, in order, to read the "to beat" price from.
#: Must mirror the order used by ``kalshi.parse_target_price`` so the probe
#: reports where the number really came from.
TARGET_FIELDS = ("target_price", "strike_price", "expiration_value", "strike",
                 "floor_strike", "cap_strike")


def describe_target_source(raw: Dict[str, Any]) -> str:
    """Tell the user which field the target price came from."""
    for field in TARGET_FIELDS:
        if raw.get(field) not in (None, ""):
            return f"structured field '{field}' = {raw.get(field)!r}"
    for field in ("yes_sub_title", "no_sub_title", "rules_primary",
                  "rules_secondary", "title", "subtitle"):
        text = raw.get(field)
        if text:
            return f"parsed out of '{field}': {str(text)[:120]!r}"
    return "NOT FOUND - the bot would skip this market"


async def probe_asset(client: KalshiClient, name: str, series: str,
                      ws_seconds: int = 0) -> int:
    """Probe one configured asset. Returns a process exit code."""
    print("=" * 70)
    print(f"ASSET {name}  series={series}")
    print("=" * 70)

    # --- REST ---------------------------------------------------------------
    try:
        markets = await client.list_open_markets(series, limit=5)
    except Exception as exc:
        print(f"  REST FAILED: {exc}")
        return 2

    print(f"  REST OK - {len(markets)} open market(s)")
    if not markets:
        print("  No open markets right now (weekend / session closed / wrong series).")
        print(f"  Endpoint used: {BASE_URL}/markets?series_ticker={series}&status=open")
        return 1

    raw = markets[0]
    print("  --- raw market object (first one) ---")
    print("  " + json.dumps(raw, indent=2, default=str)[:3000].replace("\n", "\n  "))
    print("  --- parsed ---")
    print(f"  target price source: {describe_target_source(raw)}")

    snapshot = parse_market(raw, series, time.time())
    print(f"  ticker        : {snapshot.ticker}")
    print(f"  event_ticker  : {snapshot.event_ticker}")
    print(f"  target_price  : {snapshot.target_price}")
    print(f"  yes_bid/ask   : {snapshot.yes_bid} / {snapshot.yes_ask}")
    print(f"  no_bid/ask    : {snapshot.no_bid} / {snapshot.no_ask}")
    print(f"  open_time     : {snapshot.open_time}")
    print(f"  close_time    : {snapshot.close_time}")
    if snapshot.close_time:
        print(f"  minutes left  : {(snapshot.close_time - time.time()) / 60:.1f}")
    print(f"  status        : {snapshot.status}")

    if snapshot.target_price is None:
        print("  !! target price could NOT be parsed - the bot would ignore this market.")
        print("     Fix parse_target_price() in kalshi_alerts/kalshi.py to match the field above.")

    # --- WebSocket ----------------------------------------------------------
    if ws_seconds > 0:
        frames: List[Dict[str, Any]] = []

        async def on_tick(payload: Dict[str, Any]) -> None:
            frames.append(payload)

        stream = KalshiStream(client, on_tick)
        stream.set_tickers([snapshot.ticker])
        # The probe always tries the socket, even without credentials, so it
        # can show the real handshake result instead of skipping the check.
        stream.start(force=True)
        print(f"  --- websocket {WS_URL} (listening {ws_seconds}s) ---")
        await asyncio.sleep(ws_seconds)
        await stream.stop()
        print(f"  websocket connected: {stream.connected}  last_error: {stream.last_error}")
        print(f"  market_ticker frames received: {len(frames)}")
        if not stream.connected and not frames:
            print("  note: the 2026 Kalshi websocket needs signed headers")
            print("        (KALSHI_API_KEY_ID + KALSHI_PRIVATE_KEY). Without them the")
            print("        bot runs on the REST polling path, which still carries the")
            print("        YES/NO quotes - just less often.")
        if frames:
            print("  " + json.dumps(frames[0], indent=2, default=str)[:1500].replace("\n", "\n  "))
    return 0


async def run_probe(config: Config, assets: Optional[List[str]] = None,
                    ws_seconds: int = 0) -> int:
    client = KalshiClient(api_key=os.environ.get("KALSHI_API_KEY", ""))
    worst = 0
    names = assets or config.enabled_assets
    for name in names:
        series = config.series_ticker(name)
        code = await probe_asset(client, name, series, ws_seconds)
        worst = max(worst, code)
    await client.close()
    print()
    print("If the REST section shows the target price and a sane expiry time, you are done.")
    print("If not, paste the raw market object above into the README issue and adjust")
    print("parse_target_price() in kalshi_alerts/kalshi.py accordingly.")
    return worst
