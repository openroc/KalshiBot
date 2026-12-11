"""Rolling in-memory history used by the filters and by Setup B.

We deliberately keep our own history instead of pulling candles from an
external API: it is free, has no rate limits, and the data we need is only
"what did the price do in the last N minutes / seconds".
"""

from __future__ import annotations

import math
from collections import deque
from typing import Deque, Dict, List, Optional, Tuple

from .models import MarketSnapshot, PriceTick
from .utils import correlation, pct_change


class PriceHistory:
    """Per-asset rolling window of Pyth prices."""

    def __init__(self, maxlen: int = 20000):
        self._ticks: Dict[str, Deque[Tuple[float, float]]] = {}
        self._maxlen = maxlen
        self._last: Dict[str, PriceTick] = {}

    def add(self, tick: PriceTick) -> None:
        bucket = self._ticks.setdefault(tick.asset, deque(maxlen=self._maxlen))
        bucket.append((tick.ts, tick.price))
        self._last[tick.asset] = tick

    def last(self, asset: str) -> Optional[PriceTick]:
        return self._last.get(asset)

    def last_price(self, asset: str) -> Optional[float]:
        tick = self._last.get(asset)
        return tick.price if tick else None

    def last_ts(self, asset: str) -> Optional[float]:
        tick = self._last.get(asset)
        return tick.ts if tick else None

    def age_seconds(self, asset: str, now: float) -> Optional[float]:
        ts = self.last_ts(asset)
        return None if ts is None else now - ts

    def price_at(self, asset: str, ts: float) -> Optional[float]:
        """Most recent price at or before ``ts``."""
        bucket = self._ticks.get(asset)
        if not bucket:
            return None
        found = None
        for tick_ts, price in bucket:
            if tick_ts <= ts:
                found = price
            else:
                break
        return found

    def change_pct(self, asset: str, seconds: float, now: float) -> Optional[float]:
        """Percent change over the last ``seconds`` (None if not enough data)."""
        current = self.last_price(asset)
        if current is None:
            return None
        old = self.price_at(asset, now - seconds)
        if old is None:
            return None
        return pct_change(current, old)

    def trend_pct(self, asset: str, minutes: float, now: float) -> Optional[float]:
        return self.change_pct(asset, minutes * 60.0, now)

    def min_in_window(self, asset: str, seconds: float, now: float) -> Optional[float]:
        """Lowest price seen during the last ``seconds`` (used for "bounced").

        The history is walked from the newest tick backwards and stops at the
        first tick that is older than the window.
        """
        bucket = self._ticks.get(asset)
        if not bucket:
            return None
        cutoff = now - seconds
        lowest: Optional[float] = None
        for tick_ts, price in reversed(bucket):
            if tick_ts < cutoff:
                break
            lowest = price if lowest is None else min(lowest, price)
        return lowest

    def returns(self, asset: str, window_minutes: float, now: float, max_points: int = 120) -> List[float]:
        """Small series of 1-minute returns used for the correlation filter.

        The raw ticks are first collapsed into one close per minute, then the
        percent change between two consecutive minutes is returned.
        """
        bucket = self._ticks.get(asset)
        if not bucket:
            return []
        cutoff = now - window_minutes * 60.0

        # One close per minute (the last tick inside each minute bucket).
        minute_closes: Dict[int, float] = {}
        for tick_ts, price in bucket:
            if tick_ts < cutoff:
                continue
            minute_closes[int(tick_ts // 60)] = price
        if len(minute_closes) < 2:
            return []

        samples: List[float] = []
        minutes = sorted(minute_closes)
        for previous, current in zip(minutes, minutes[1:]):
            old_price = minute_closes[previous]
            new_price = minute_closes[current]
            if old_price:
                samples.append(pct_change(new_price, old_price))
            if len(samples) >= max_points:
                break
        return samples


class OddsHistory:
    """Rolling history of the contract's own odds, per ticker."""

    def __init__(self, maxlen: int = 5000):
        self._points: Dict[str, Deque[Tuple[float, int, int]]] = {}
        self._maxlen = maxlen

    def add(self, snap: MarketSnapshot) -> None:
        if snap.yes_ask is None or snap.yes_bid is None:
            return
        bucket = self._points.setdefault(snap.ticker, deque(maxlen=self._maxlen))
        bucket.append((snap.ts, int(snap.yes_bid), int(snap.yes_ask)))

    def _at(self, ticker: str, ts: float) -> Optional[Tuple[int, int]]:
        bucket = self._points.get(ticker)
        if not bucket:
            return None
        found = None
        for point_ts, bid, ask in bucket:
            if point_ts <= ts:
                found = (bid, ask)
            else:
                break
        return found

    def odds_move_cents(self, snap: MarketSnapshot, seconds: float) -> Optional[float]:
        """Absolute change of the YES quote (bid/ask mid) over ``seconds``."""
        bucket = self._points.get(snap.ticker)
        if not bucket or len(bucket) < 2:
            return None
        past = self._at(snap.ticker, snap.ts - seconds)
        if past is None:
            return None
        past_mid = (past[0] + past[1]) / 2.0
        now_mid = (snap.yes_bid + snap.yes_ask) / 2.0
        return now_mid - past_mid

    def mid(self, ticker: str) -> Optional[float]:
        bucket = self._points.get(ticker)
        if not bucket:
            return None
        _, bid, ask = bucket[-1]
        return (bid + ask) / 2.0


def finite(value: Optional[float]) -> bool:
    return value is not None and not math.isnan(value) and not math.isinf(value)
