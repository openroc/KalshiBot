"""Filters that can veto an alert before it is sent.

Every filter is individually switchable per asset. A filter that cannot make
up its mind (not enough history yet, or an unreachable data source) fails
**open** — it reports why it was skipped but does not block the alert, so a
single flaky dependency cannot silently kill the bot.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import aiohttp

from .history import OddsHistory, PriceHistory
from .utils import correlation, pct_change

#: Yahoo Finance chart endpoint for the US Dollar Index.
DXY_URL = "https://query1.finance.yahoo.com/v8/finance/chart/DX-Y.NYB"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


@dataclass
class FilterResult:
    ok: bool
    reason: str = ""

    def __bool__(self) -> bool:  # pragma: no cover - convenience
        return self.ok


ALLOWED = FilterResult(True, "")


def _direction(value: Optional[float], epsilon: float = 0.0) -> int:
    if value is None:
        return 0
    if value > epsilon:
        return 1
    if value < -epsilon:
        return -1
    return 0


class TrendFilter:
    """Higher time-frame trend (1H / 4H) built from our own tick history.

    ``allowed_trend``:
        ``1``     only fire when the trend is up
        ``-1``    only fire when the trend is down
        ``0``     no restriction
        ``same``  the alert direction must follow the trend
    """

    def __init__(self, asset: str, config: Dict[str, Any], history: PriceHistory):
        self.asset = asset
        self.config = config or {}
        self.history = history

    def check(self, alert_direction: str, alert_type: str, now: float) -> FilterResult:
        applies_to = self.config.get("applies_to") or []
        if applies_to and alert_type not in applies_to:
            return ALLOWED

        lookback = float(self.config.get("lookback_minutes", 60)) * 60.0
        min_history = float(self.config.get("min_history_minutes", 20)) * 60.0
        age = self.history.age_seconds(self.asset, now)
        if age is None:
            return FilterResult(True, "trend: no price history yet (skipped)")
        if age < min_history:
            return FilterResult(
                True, f"trend: only {int(age / 60)}m of history (skipped)"
            )

        change = self.history.change_pct(self.asset, lookback, now)
        if change is None:
            return FilterResult(True, "trend: not enough history (skipped)")

        trend = _direction(change, epsilon=0.01)
        allowed = self.config.get("allowed_trend", 1)
        expected = 1 if alert_direction.upper() == "YES" else -1

        if allowed == "same":
            if trend != 0 and trend != expected:
                return FilterResult(
                    False, f"trend {change:+.2f}% over {self.config.get('lookback_minutes')}m is against this alert"
                )
            return ALLOWED
        if isinstance(allowed, (int, float)) and int(allowed) != 0:
            if trend != int(allowed):
                return FilterResult(
                    False,
                    f"trend {change:+.2f}% over {self.config.get('lookback_minutes')}m, "
                    f"only allowed in {'up' if int(allowed) > 0 else 'down'}trend",
                )
        return ALLOWED

    def trend_pct(self, now: float) -> Optional[float]:
        return self.history.change_pct(
            self.asset, float(self.config.get("lookback_minutes", 60)) * 60.0, now
        )


class CorrelationFilter:
    """Gold/silver correlation check.

    ``mode: confirm``  the *other* metal must move in the same direction as
                       the alert (the complex is moving together).
    ``mode: diverge``  the two metals must NOT be strongly correlated
                       (``abs(corr) <= max_abs_corr``).
    """

    def __init__(self, asset: str, config: Dict[str, Any], history: PriceHistory, other_assets):
        self.asset = asset
        self.config = config or {}
        self.history = history
        self.other_assets = list(other_assets)

    def _other(self) -> Optional[str]:
        for name in self.other_assets:
            if name != self.asset:
                return name
        return None

    def check(self, alert_direction: str, alert_type: str, now: float) -> FilterResult:
        other = self._other()
        if not other:
            return FilterResult(True, "correlation: no second asset configured (skipped)")

        window = float(self.config.get("window_minutes", 30)) * 60.0
        min_samples = int(self.config.get("min_samples", 60))
        series_a = self.history.returns(self.asset, window / 60.0, now)
        series_b = self.history.returns(other, window / 60.0, now)
        if len(series_a) < 3 or len(series_b) < 3:
            return FilterResult(True, "correlation: not enough samples (skipped)")

        corr = correlation(series_a[-min_samples:], series_b[-min_samples:])
        if corr is None:
            return FilterResult(True, "correlation: not computable (skipped)")

        mode = str(self.config.get("mode", "confirm")).lower()
        if mode == "diverge":
            limit = float(self.config.get("max_abs_corr", 0.9))
            if abs(corr) > limit:
                return FilterResult(
                    False, f"correlation {corr:+.2f} too high for a divergent setup"
                )
            return ALLOWED

        # confirm: the other metal must move in the same direction as the alert
        other_move = self.history.change_pct(other, window, now)
        if other_move is None:
            return FilterResult(True, "correlation: no history for the other metal (skipped)")
        expected = 1 if alert_direction.upper() == "YES" else -1
        if other_move * expected < 0:
            return FilterResult(
                False,
                f"correlation: {other} moved {other_move:+.2f}% against this alert (corr {corr:+.2f})",
            )
        return ALLOWED


class DxyCache:
    """Shared DXY cache.

    One cache is used for every asset so the Yahoo endpoint is queried once
    per minute no matter how many assets are configured.
    """

    def __init__(self) -> None:
        self.value: Optional[float] = None
        self.history: List = []          # (timestamp, value)
        self.last_fetch: float = 0.0
        self.error: Optional[str] = None

    async def refresh(self, session: aiohttp.ClientSession, now: Optional[float] = None) -> Optional[float]:
        now = now or time.time()
        if now - self.last_fetch < 60 and self.value is not None:
            return self.value
        self.last_fetch = now
        params = {"interval": "1m", "range": "1d"}
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        try:
            async with session.get(DXY_URL, params=params, headers=headers,
                                   timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status != 200:
                    self.error = f"HTTP {resp.status}"
                    return self.value
                data = await resp.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            self.error = str(exc)[:120]
            return self.value

        try:
            result = data["chart"]["result"][0]
            closes = [c for c in result["indicators"]["quote"][0].get("close", []) if c is not None]
            if not closes:
                self.error = "no closes in response"
                return self.value
            value = float(closes[-1])
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            self.error = f"unexpected payload: {exc}"
            return self.value

        self.error = None
        self.value = value
        self.history.append((now, value))
        if len(self.history) > 4000:
            self.history = self.history[-2000:]
        return value

    def change_pct(self, lookback_minutes: float, now: float) -> Optional[float]:
        if len(self.history) < 2 or self.value is None:
            return None
        cutoff = now - lookback_minutes * 60.0
        old = None
        for ts, value in self.history:
            if ts <= cutoff:
                old = value
            else:
                break
        if old is None:
            old = self.history[0][1]
        return pct_change(self.value, old)


class DxyFilter:
    """US Dollar Index direction.

    The endpoint is keyless but officially delayed and its robots.txt
    disallows crawling; it is used here as a low-rate, single-symbol
    reference query (one request per minute).
    """

    def __init__(self, config: Dict[str, Any], cache: Optional[DxyCache] = None):
        self.config = config or {}
        self.cache = cache or DxyCache()

    async def refresh(self, session: aiohttp.ClientSession, now: Optional[float] = None) -> Optional[float]:
        return await self.cache.refresh(session, now)

    def change_pct(self, lookback_minutes: float, now: float) -> Optional[float]:
        return self.cache.change_pct(lookback_minutes, now)

    async def check(self, session: aiohttp.ClientSession, alert_direction: str,
                    alert_type: str, now: float) -> FilterResult:
        value = await self.refresh(session, now)
        if value is None:
            return FilterResult(True, "DXY: unavailable (skipped)")
        lookback = float(self.config.get("lookback_minutes", 15))
        change = self.change_pct(lookback, now)
        if change is None:
            return FilterResult(True, "DXY: not enough history (skipped)")

        limit = float(self.config.get("max_change_pct", 0.15))
        expected = 1 if alert_direction.upper() == "YES" else -1  # metal direction
        require_agreement = bool(self.config.get("require_agreement", False))

        if require_agreement:
            # A rising dollar argues against a bullish metal alert.
            if change * expected > limit:
                return FilterResult(
                    False, f"DXY {change:+.2f}% over {lookback}m works against this alert"
                )
            return ALLOWED

        if abs(change) > limit:
            return FilterResult(
                False, f"DXY moved {change:+.2f}% over {lookback}m (limit {limit}%)"
            )
        return ALLOWED


class FilterEngine:
    """Runs every enabled filter and combines the results.

    One :class:`FilterEngine` is kept per asset for the whole run so that the
    filter state (DXY history in particular) is not thrown away between
    evaluations. The DXY cache is shared between all assets: one Yahoo
    request per minute serves every configured metal.
    """

    def __init__(self, asset: str, config: Dict[str, Any], history: PriceHistory,
                 odds_history: OddsHistory, dxy_cache: DxyCache, other_assets):
        self.asset = asset
        self.config = config or {}
        self.history = history
        self.odds_history = odds_history
        self.dxy_cache = dxy_cache
        self.trend = TrendFilter(asset, self.config.get("filters", {}).get("trend", {}), history)
        self.correlation = CorrelationFilter(
            asset, self.config.get("filters", {}).get("correlation", {}), history, other_assets
        )
        self.dxy_filter = DxyFilter(self.config.get("filters", {}).get("dxy", {}), dxy_cache)

    def enabled(self, name: str) -> bool:
        return bool((self.config.get("filters", {}).get(name, {}) or {}).get("enabled", False))

    async def check(self, session: aiohttp.ClientSession, alert_direction: str,
                    alert_type: str, now: float):
        """Return (allowed, notes). ``notes`` explains every skipped filter."""
        notes = []
        if self.enabled("trend"):
            result = self.trend.check(alert_direction, alert_type, now)
            if not result.ok:
                return False, [result.reason]
            if result.reason:
                notes.append(result.reason)
        if self.enabled("correlation"):
            result = self.correlation.check(alert_direction, alert_type, now)
            if not result.ok:
                return False, [result.reason]
            if result.reason:
                notes.append(result.reason)
        if self.enabled("dxy"):
            result = await self.dxy_filter.check(session, alert_direction, alert_type, now)
            if not result.ok:
                return False, [result.reason]
            if result.reason:
                notes.append(result.reason)
        return True, notes
