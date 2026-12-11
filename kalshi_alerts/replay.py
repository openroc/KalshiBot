"""Replay recorded ticks through the setup engine.

Feed it a JSONL file produced by ``--record`` (or by the recorder itself) and
it re-runs the exact same setup logic over the recorded data, so you can test
new thresholds without the live market::

    python -m kalshi_alerts --replay recordings/session.jsonl
    python -m kalshi_alerts --replay recordings/session.jsonl --set gold mom_move_pct 0.05

The replay uses the same :func:`kalshi_alerts.setups.evaluate` function as the
live bot, so a setup that fires here would have fired live (modulo the
filters, which need live data and are therefore skipped).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import Config
from .history import OddsHistory, PriceHistory
from .models import MarketSnapshot, PriceTick
from .setups import evaluate
from .telegram import format_alert


def load_records(path: Path) -> List[Dict[str, Any]]:
    """Read a JSONL recording into a list of records sorted by timestamp."""
    records: List[Dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as handle:
        for number, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError as exc:
                print(f"[replay] skipping line {number}: {exc}")
                continue
            if "ts" in record:
                records.append(record)
    records.sort(key=lambda r: float(r["ts"]))
    return records


def replay(config: Config, path: Path, overrides: Optional[Dict[str, Any]] = None,
           quiet: bool = False) -> List[Tuple[float, Any]]:
    """Replay a recording. Returns the list of ``(ts, alert)`` that fired."""
    records = load_records(path)
    if not records:
        print(f"[replay] {path} contains no usable records")
        return []

    price_history = PriceHistory()
    odds_history = OddsHistory()
    latest_price: Dict[str, float] = {}
    latest_snapshot: Dict[str, MarketSnapshot] = {}

    # Cooldown bookkeeping, identical to the live bot.
    fired_windows: set = set()
    last_alert: Dict[str, float] = {}
    global_cooldown = float(config.bot("global_cooldown_seconds", 60))

    fired: List[Tuple[float, Any]] = []
    print(f"[replay] {len(records)} records from {path}")

    for record in records:
        ts = float(record["ts"])
        kind = record.get("type")
        asset = record.get("asset")

        if kind == "price" and asset:
            price = float(record["price"])
            latest_price[asset] = price
            price_history.add(PriceTick(asset=asset, price=price, ts=ts))
        elif kind == "market" and asset:
            snapshot = MarketSnapshot.from_dict(record.get("market", {}))
            snapshot.ts = ts
            latest_snapshot[asset] = snapshot
            odds_history.add(snapshot)

        for name, snapshot in latest_snapshot.items():
            price = latest_price.get(name)
            if price is None:
                continue
            cfg = config.asset(name)
            for alert in evaluate(name, cfg, price, snapshot, price_history,
                                  odds_history, ts):
                if alert.key in fired_windows:
                    continue
                previous = last_alert.get(f"{alert.asset}:{alert.setup}")
                if previous is not None and ts - previous < global_cooldown:
                    continue
                fired_windows.add(alert.key)
                last_alert[f"{alert.asset}:{alert.setup}"] = ts
                fired.append((ts, alert))
                if not quiet:
                    print()
                    print(f"===== replay t={ts:.0f} =====")
                    print(format_alert(alert, [f"replayed from {path.name}"]))

    print()
    print(f"[replay] {len(fired)} alert(s) would have fired")
    for ts, alert in fired:
        print(f"  {ts:.0f}  {alert.asset:8s} {alert.setup:9s} {alert.direction:3s} "
              f"@{alert.ask}c  ticker={alert.ticker}")
    return fired
