"""CSV log of every alert.

One row per alert, updated in place when the take profit is reached and again
when the contract expires. The file is rewritten on every change — the volume
is tiny (a handful of rows per day), and this keeps the file always readable
and never half-written.

Columns:
    timestamp, asset, setup, ticker, target_price, direction, entry_price,
    odds_at_alert, take_profit, odds_at_tp, odds_at_expiry, final_outcome,
    pnl_cents, notes
"""

from __future__ import annotations

import csv
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from .models import Alert
from .utils import fmt_ts

COLUMNS = [
    "timestamp",
    "asset",
    "setup",
    "ticker",
    "target_price",
    "direction",
    "entry_price",
    "odds_at_alert",
    "take_profit",
    "odds_at_tp",
    "odds_at_expiry",
    "final_outcome",
    "pnl_cents",
    "notes",
]


class AlertLog:
    """A tiny CSV-backed store for alert records."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.rows: List[Dict[str, Any]] = []
        self._index: Dict[str, int] = {}
        self._load()

    # -- persistence --------------------------------------------------------
    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            with open(self.path, "r", encoding="utf-8", newline="") as handle:
                self.rows = [dict(row) for row in csv.DictReader(handle)]
        except Exception as exc:  # pragma: no cover
            print(f"[csv] could not read {self.path}: {exc}")
            self.rows = []
        for position, row in enumerate(self.rows):
            self._index[self._key(row)] = position

    def _write(self) -> None:
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=COLUMNS)
            writer.writeheader()
            for row in self.rows:
                writer.writerow({column: row.get(column, "") for column in COLUMNS})
        os.replace(tmp, self.path)

    @staticmethod
    def _key(row: Dict[str, Any]) -> str:
        return f"{row.get('asset')}:{row.get('setup')}:{row.get('ticker')}:{row.get('timestamp')}"

    # -- writing ------------------------------------------------------------
    def add(self, alert: Alert, notes: Optional[List[str]] = None) -> None:
        row = {
            "timestamp": fmt_ts(),
            "asset": alert.asset,
            "setup": alert.setup,
            "ticker": alert.ticker,
            "target_price": alert.target_price if alert.target_price is not None else "",
            "direction": alert.direction,
            "entry_price": alert.ask if alert.ask is not None else "",
            "odds_at_alert": alert.ask if alert.ask is not None else "",
            "take_profit": alert.take_profit if alert.take_profit is not None else "",
            "odds_at_tp": "",
            "odds_at_expiry": "",
            "final_outcome": "open",
            "pnl_cents": "",
            "notes": "; ".join(notes or []),
        }
        self.rows.append(row)
        self._index[self._key(row)] = len(self.rows) - 1
        self._write()

    def update(self, alert: Alert, **fields: Any) -> None:
        """Update the row that belongs to ``alert``."""
        key = self._key(
            {
                "asset": alert.asset,
                "setup": alert.setup,
                "ticker": alert.ticker,
                "timestamp": fields.pop("timestamp", None),
            }
        )
        position = self._index.get(key)
        if position is None:
            # Fall back to the most recent row with the same asset/setup/ticker.
            for candidate in range(len(self.rows) - 1, -1, -1):
                row = self.rows[candidate]
                if (row.get("asset"), row.get("setup"), row.get("ticker")) == (
                    alert.asset,
                    alert.setup,
                    alert.ticker,
                ):
                    position = candidate
                    break
        if position is None:
            return
        self.rows[position].update({k: v for k, v in fields.items() if v is not None})
        self._write()

    def read_all(self) -> List[Dict[str, Any]]:
        return list(self.rows)

    def recent(self, count: int = 10) -> List[Dict[str, Any]]:
        """The ``count`` most recent rows, newest last."""
        if count <= 0:
            return []
        return list(self.rows[-count:])
