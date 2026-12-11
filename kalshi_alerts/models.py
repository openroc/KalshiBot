"""Shared data structures used across the bot."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional


@dataclass
class PriceTick:
    """One Pyth price update."""

    asset: str
    price: float
    ts: float            # unix seconds (local clock at receive time)
    publish_time: float = 0.0   # pyth publish time when available

    def to_dict(self) -> Dict[str, Any]:
        return {
            "asset": self.asset,
            "price": self.price,
            "ts": self.ts,
            "publish_time": self.publish_time,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PriceTick":
        return cls(
            asset=data["asset"],
            price=float(data["price"]),
            ts=float(data.get("ts", 0.0)),
            publish_time=float(data.get("publish_time", 0.0)),
        )


@dataclass
class MarketSnapshot:
    """Current Kalshi 15-minute contract state."""

    ticker: str
    series_ticker: str
    event_ticker: str = ""
    target_price: Optional[float] = None      # the "To Beat" price
    yes_bid: Optional[int] = None             # cents
    yes_ask: Optional[int] = None             # cents
    no_bid: Optional[int] = None              # cents
    no_ask: Optional[int] = None              # cents
    last_price: Optional[int] = None          # cents
    open_time: Optional[float] = None         # unix seconds
    close_time: Optional[float] = None        # unix seconds
    volume: int = 0                           # contracts traded (liquidity gate)
    status: str = ""
    ts: float = 0.0
    raw: Dict[str, Any] = field(default_factory=dict)

    # -- derived ------------------------------------------------------------
    @property
    def seconds_left(self) -> Optional[float]:
        if self.close_time is None:
            return None
        return self.close_time - self.ts

    @property
    def minutes_left(self) -> Optional[float]:
        secs = self.seconds_left
        return None if secs is None else secs / 60.0

    def ask_for(self, direction: str) -> Optional[int]:
        """Ask price of the side we want to buy ('YES' or 'NO')."""
        if direction.upper() == "YES":
            return self.yes_ask
        return self.no_ask

    def bid_for(self, direction: str) -> Optional[int]:
        if direction.upper() == "YES":
            return self.yes_bid
        return self.no_bid

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ticker": self.ticker,
            "series_ticker": self.series_ticker,
            "event_ticker": self.event_ticker,
            "target_price": self.target_price,
            "yes_bid": self.yes_bid,
            "yes_ask": self.yes_ask,
            "no_bid": self.no_bid,
            "no_ask": self.no_ask,
            "last_price": self.last_price,
            "open_time": self.open_time,
            "close_time": self.close_time,
            "volume": self.volume,
            "status": self.status,
            "ts": self.ts,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MarketSnapshot":
        return cls(
            ticker=data.get("ticker", ""),
            series_ticker=data.get("series_ticker", ""),
            event_ticker=data.get("event_ticker", ""),
            target_price=data.get("target_price"),
            yes_bid=data.get("yes_bid"),
            yes_ask=data.get("yes_ask"),
            no_bid=data.get("no_bid"),
            no_ask=data.get("no_ask"),
            last_price=data.get("last_price"),
            open_time=data.get("open_time"),
            close_time=data.get("close_time"),
            volume=int(data.get("volume", 0) or 0),
            status=data.get("status", ""),
            ts=float(data.get("ts", 0.0)),
        )


@dataclass
class Alert:
    """An alert produced by a setup, ready to be sent to Telegram."""

    asset: str
    label: str
    setup: str                 # internal name: dip / momentum / fade
    setup_display: str         # human name: "Setup A — Dip Reversal"
    ticker: str
    direction: str             # "YES" or "NO"
    target_price: Optional[float]
    ask: Optional[int]         # cents we can buy at right now
    max_entry: Optional[int]   # cents, max price we accept
    take_profit: Optional[int]  # cents target price (absolute), None = hold to expiry
    minutes_left: Optional[float]
    window_close_time: Optional[float]
    details: Dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> str:
        """Cooldown key: asset + setup + window ticker."""
        return f"{self.asset}:{self.setup}:{self.ticker}"
