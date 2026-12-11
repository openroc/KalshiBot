"""Tick recorder — writes the raw input stream to JSONL so it can be replayed.

The replay mode (:mod:`kalshi_alerts.replay`) reads exactly this format, so
you can record a live session for a while and then test new thresholds
against that recording without touching the live market.

One JSON object per line::

    {"ts": 1796977293.12, "type": "price",  "asset": "gold", "price": 3710.26}
    {"ts": 1796977293.20, "type": "market", "asset": "gold", "market": {...}}
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional

from .models import MarketSnapshot


class Recorder:
    """Append-only JSONL writer."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = open(self.path, "a", encoding="utf-8")
        self.count = 0

    def _write(self, record: Dict[str, Any]) -> None:
        self._handle.write(json.dumps(record, separators=(",", ":")) + "\n")
        self._handle.flush()
        self.count += 1

    def price(self, asset: str, price: float, ts: float) -> None:
        self._write({"ts": ts, "type": "price", "asset": asset, "price": price})

    def market(self, asset: str, snapshot: MarketSnapshot) -> None:
        self._write(
            {
                "ts": snapshot.ts or 0.0,
                "type": "market",
                "asset": asset,
                "market": snapshot.to_dict(),
            }
        )

    def close(self) -> None:
        try:
            self._handle.close()
        except Exception:  # pragma: no cover
            pass

    def __enter__(self) -> "Recorder":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()
