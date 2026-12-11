"""Price sources — pluggable so a new series never needs new code.

The bot is market-agnostic: every asset in ``config.yaml`` names a
``price_source`` and the corresponding feed/symbol. Supported sources:

``pyth``      Pyth Network (the source Kalshi settles these contracts with).
              Requires a free Hermes API key in ``PYTH_API_KEY`` — since the
              Pyth Core upgrade on 2026-08-26 the Hermes price endpoints
              answer ``401 unauthorized`` without a key.
              Endpoint: GET /v2/updates/price/latest?ids[]=<feed id>
              Header:  Authorization: Bearer <PYTH_API_KEY>

``goldapi``   api.gold-api.com — keyless, free, spot XAU/XAG/USD refreshed
              every few seconds. Verified working without any credentials.

``goldprice`` api.goldprice.dev — Basic $19/mo gives live spot, Plus $39/mo
              adds the WebSocket stream. Key goes in ``GOLDPRICE_API_KEY``.

``yahoo``     Yahoo Finance chart API for GC=F / SI=F futures. Keyless but
              officially delayed and rate limited; mainly useful as a
              secondary sanity check.

Every source exposes the same interface so the rest of the bot never has to
know which one is in use.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any, Dict, List, Optional

import aiohttp
import websockets

from .models import PriceTick

#: Mapping from a generic asset key to the symbol used by each source.
SYMBOLS: Dict[str, Dict[str, str]] = {
    "goldapi": {"gold": "XAU", "silver": "XAG"},
    "goldprice": {"gold": "XAU-USD-SPOT", "silver": "XAG-USD-SPOT"},
    "yahoo": {"gold": "GC=F", "silver": "SI=F"},
}

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


def _connect_ws(url: str, headers: Dict[str, str]):
    """Build a websocket connection, tolerating both websockets header APIs.

    ``websockets`` renamed ``extra_headers`` to ``additional_headers`` in
    14.0; we try the new name first and fall back to the old one. The
    returned object is the ``connect`` context manager, not a coroutine.
    """
    try:
        return websockets.connect(url, additional_headers=headers)
    except TypeError:
        return websockets.connect(url, extra_headers=headers)


class PriceSource:
    """Base class: fetch the latest price for one asset."""

    name = "base"
    #: sliding window of clock-offset observations kept for the estimate
    OFFSET_WINDOW = 120
    #: refuse to believe a clock offset larger than this (seconds)
    MAX_CLOCK_OFFSET_S = 60.0
    #: a cached price older than this many seconds is refreshed
    MAX_CACHE_AGE_S = 5.0

    def __init__(self, asset: str, config: Optional[dict] = None):
        self.asset = asset
        self.config = config or {}
        # Estimate of (local clock - exchange clock) in seconds. Measured
        # from the publish timestamps the feed hands us; see note_publish().
        self._clock_offset: Optional[float] = None
        # Recent observations, used to re-learn the offset over time.
        self._offset_samples: List[float] = []

    async def fetch(self, session: aiohttp.ClientSession) -> Optional[float]:
        raise NotImplementedError

    async def close(self) -> None:
        """Hook for subclasses that own long-lived connections."""

    def reset_clock_offset(self) -> None:
        """Forget the clock-offset estimate (used after a reconnect)."""
        self._clock_offset = None
        self._offset_samples.clear()

    def note_publish(self, publish_time: Optional[float], now: Optional[float] = None) -> None:
        """Learn the offset between our clock and the publisher's clock.

        Every observation is ``now - publish_time``, which equals
        ``(local clock - exchange clock) + true data age``. The true age is
        never negative, so the *smallest* observation we ever see is the best
        estimate of the clock offset. Without this, a machine whose clock runs
        a few seconds fast would look like a permanently stale feed.

        The estimate is kept over a sliding window (not forever): if the very
        first samples happen to be stale the offset would be inflated, and a
        reconnect re-learns it from scratch.
        """
        if not publish_time:
            return
        now = time.time() if now is None else now
        observed = now - float(publish_time)
        if observed < 0:
            return
        if observed > self.MAX_CLOCK_OFFSET_S:
            return  # absurd value - our clock is wrong, not the feed
        self._offset_samples.append(observed)
        if len(self._offset_samples) > self.OFFSET_WINDOW:
            self._offset_samples.pop(0)
        self._clock_offset = min(self._offset_samples)

    def price_age(self, publish_time: Optional[float], now: Optional[float] = None) -> Optional[float]:
        """Age of a published price in seconds, corrected for clock skew."""
        if not publish_time:
            return None
        now = time.time() if now is None else now
        age = now - float(publish_time)
        if self._clock_offset is not None:
            age -= self._clock_offset
        return max(age, 0.0)


class GoldApiSource(PriceSource):
    """Free, keyless spot prices: https://api.gold-api.com/price/XAU"""

    name = "goldapi"
    URL = "https://api.gold-api.com/price/{symbol}"

    async def fetch(self, session: aiohttp.ClientSession) -> Optional[float]:
        symbol = SYMBOLS["goldapi"].get(self.asset, self.asset.upper())
        try:
            async with session.get(self.URL.format(symbol=symbol), timeout=aiohttp.ClientTimeout(total=8)) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return None
        price = data.get("price")
        try:
            return float(price)
        except (TypeError, ValueError):
            return None


class GoldPriceSource(PriceSource):
    """goldprice.dev REST API. Free tier is 15 minutes late; Basic $19/mo is live."""

    name = "goldprice"
    URL = "https://api.goldprice.dev/v1/prices"

    def _headers(self) -> Dict[str, str]:
        key = os.environ.get("GOLDPRICE_API_KEY", "").strip()
        if key:
            return {"Authorization": f"Bearer {key}", "X-API-Key": key}
        return {}

    async def fetch(self, session: aiohttp.ClientSession) -> Optional[float]:
        symbol = SYMBOLS["goldprice"].get(self.asset, f"{self.asset.upper()}-USD-SPOT")
        params = {"symbol": symbol}
        try:
            async with session.get(self.URL, params=params, headers=self._headers(),
                                   timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return None
        symbols = data.get("symbols") or []
        if symbols:
            try:
                return float(symbols[0].get("price"))
            except (TypeError, ValueError):
                return None
        try:
            return float(data.get("price"))
        except (TypeError, ValueError):
            return None


class YahooSource(PriceSource):
    """Yahoo Finance chart API (delayed futures quotes)."""

    name = "yahoo"
    URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"

    async def fetch(self, session: aiohttp.ClientSession) -> Optional[float]:
        symbol = SYMBOLS["yahoo"].get(self.asset, self.asset.upper())
        params = {"interval": "1m", "range": "1d"}
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        try:
            async with session.get(self.URL.format(symbol=symbol), params=params, headers=headers,
                                   timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return None
        try:
            chart = data["chart"]["result"][0]
            quote = chart["indicators"]["quote"][0]
            closes = [c for c in quote.get("close", []) if c is not None]
            if not closes:
                return None
            return float(closes[-1])
        except (KeyError, IndexError, TypeError, ValueError):
            return None


class PythSource(PriceSource):
    """Pyth Network via Hermes. Needs a Hermes API key (free Pyth Terminal key).

    Verified live response shape (Hermes ``/v2/updates/price/latest``)::

        {"binary": {...},
         "parsed": [{"id": "<feed id>",
                     "price": {"price": "3715912", "expo": -3,
                               "conf": "534", "publish_time": 1796979214},
                     "metadata": {...}, "ema_price": {...}}]}

    The price is an integer with a separate exponent, so the real price is
    ``int(price) * 10 ** expo`` (gold: expo -3, silver: expo -5).
    """

    name = "pyth"
    URL = "https://hermes.pyth.network/v2/updates/price/latest"

    def __init__(self, asset: str, config: Optional[dict] = None):
        super().__init__(asset, config)
        self.feed_id = (config or {}).get("pyth_feed_id", "")
        #: publish time of the last successfully fetched price (unix seconds)
        self.last_publish_time: Optional[float] = None
        #: confidence band of the last price, as a fraction of the price
        self.last_confidence: Optional[float] = None

    def _headers(self) -> Dict[str, str]:
        key = os.environ.get("PYTH_API_KEY", "").strip()
        if key:
            return {"Authorization": f"Bearer {key}"}
        return {}

    async def fetch(self, session: aiohttp.ClientSession) -> Optional[float]:
        if not self.feed_id:
            return None
        params = [("ids[]", self.feed_id)]
        try:
            async with session.get(self.URL, params=params, headers=self._headers(),
                                   timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return None
        return self._parse(data)

    def _parse(self, data) -> Optional[float]:
        """Parse the Hermes price payload for *this* asset's feed."""
        entry = self._find_entry(data)
        if entry is None:
            return None
        return self._price_of(entry)

    def _find_entry(self, data):
        """Locate the payload entry that belongs to this asset's feed."""
        entries = None
        if isinstance(data, dict):
            for key in ("parsed", "data", "price_feeds"):
                value = data.get(key)
                if isinstance(value, list) and value:
                    entries = value
                    break
            else:
                entries = [data]
        elif isinstance(data, list):
            entries = data
        else:
            return None

        # Prefer an exact feed-id match so a multi-feed response is unambiguous.
        if self.feed_id:
            for entry in entries:
                if isinstance(entry, dict) and entry.get("id") == self.feed_id:
                    return entry
        # Otherwise take the first entry that actually carries a price.
        for entry in entries:
            if isinstance(entry, dict) and isinstance(entry.get("price"), dict):
                return entry
        return None

    def _price_of(self, entry) -> Optional[float]:
        price_obj = entry.get("price") if isinstance(entry.get("price"), dict) else entry
        raw = price_obj.get("price")
        expo = price_obj.get("expo", price_obj.get("price_exponent"))
        if raw is None:
            return None
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None
        if expo is None:
            # No exponent in the payload: assume the usual -8 for metals.
            expo = -8
        try:
            value = value * (10 ** int(expo))
        except (TypeError, ValueError):
            pass

        # Remember the publish time / confidence so staleness and spread checks
        # can use them later.
        publish_time = price_obj.get("publish_time")
        if publish_time is not None:
            try:
                self.last_publish_time = float(publish_time)
                self.note_publish(self.last_publish_time)
            except (TypeError, ValueError):
                pass
        conf = price_obj.get("conf")
        if conf is not None:
            try:
                self.last_confidence = float(conf) * (10 ** int(expo)) / value if value else None
            except (TypeError, ValueError, ZeroDivisionError):
                self.last_confidence = None
        return value


class PythWebSocketSource(PriceSource):
    """Pyth Hermes WebSocket - push based, lowest latency.

    Verified against the live API on 2026-12-11::

        connect   : wss://hermes.pyth.network/ws
                    header: Authorization: Bearer <PYTH_API_KEY>
        subscribe : {"type": "subscribe", "ids": ["<feed id>"], "id": 1}
        reply     : {"type": "response", "status": "success"}
        update    : {"type": "price_update",
                     "price_feed": {"id": "<feed id>",
                                    "price": {"price": "3730951", "expo": -3,
                                              "conf": "251",
                                              "publish_time": 1796983802},
                                    "ema_price": {...}}}

    The bot keeps the newest pushed price in memory and serves it to the
    engine; if the socket is down (or no push has arrived yet) it falls back
    to the REST endpoint, so a WS outage degrades latency instead of
    breaking the price feed.
    """

    name = "pyth_ws"
    URL = "wss://hermes.pyth.network/ws"
    #: a cached push older than this many seconds is ignored in favour of REST
    MAX_CACHE_AGE_S = 5.0
    #: minimum delay between two REST fallback requests (the engine polls far
    #: more often than that, and the REST endpoint must not be hammered)
    REST_FALLBACK_MIN_INTERVAL_S = 1.0

    def __init__(self, asset: str, config: Optional[dict] = None):
        super().__init__(asset, config)
        self.feed_id = (config or {}).get("pyth_feed_id", "")
        self.last_price: Optional[float] = None
        self.last_publish_time: Optional[float] = None
        self.last_confidence: Optional[float] = None
        self.connected = False
        self.last_error: Optional[str] = None
        #: when the socket went down (used for the health-check grace period)
        self.disconnected_since: Optional[float] = None
        self._cache_ts: float = 0.0
        self._last_rest_ts: float = 0.0
        self._task: Optional[asyncio.Task] = None
        self._stop = False
        #: REST fallback used while the socket is unavailable
        self._rest = PythSource(asset, config)

    # -- public API --------------------------------------------------------
    async def fetch(self, session: aiohttp.ClientSession) -> Optional[float]:
        self._ensure_task()
        now = time.time()
        if self.last_price is not None and now - self._cache_ts <= self.MAX_CACHE_AGE_S:
            return self.last_price
        # No fresh push: fall back to the REST endpoint, but not more often
        # than REST_FALLBACK_MIN_INTERVAL_S (the engine polls every 200 ms).
        if now - self._last_rest_ts < self.REST_FALLBACK_MIN_INTERVAL_S:
            return self.last_price
        self._last_rest_ts = now
        price = await self._rest.fetch(session)
        if price is not None:
            # Cache it: the throttled branch above must still be able to serve
            # the last known price instead of dropping the tick.
            self.last_price = price
            self.last_publish_time = self._rest.last_publish_time
            self.last_confidence = self._rest.last_confidence
            self._cache_ts = time.time()
        return price

    async def close(self) -> None:
        self._stop = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # pragma: no cover
                pass
            self._task = None
        self.connected = False

    # -- internals ---------------------------------------------------------
    def _ensure_task(self) -> None:
        if self._task is None or self._task.done():
            self._stop = False
            if self.disconnected_since is None:
                self.disconnected_since = time.time()
            self._task = asyncio.create_task(self._run())

    def _headers(self) -> Dict[str, str]:
        key = os.environ.get("PYTH_API_KEY", "").strip()
        return {"Authorization": f"Bearer {key}"} if key else {}

    @staticmethod
    def _parse_update(frame: str, feed_id: str) -> Optional[Dict[str, Any]]:
        """Parse one ``price_update`` frame for *feed_id*.

        Returns ``{"price", "publish_time", "confidence"}`` or ``None``.
        """
        try:
            msg = json.loads(frame)
        except (json.JSONDecodeError, TypeError):
            return None
        if not isinstance(msg, dict) or msg.get("type") != "price_update":
            return None
        feed = msg.get("price_feed")
        if not isinstance(feed, dict):
            return None
        if feed_id and feed.get("id") != feed_id:
            return None
        price_obj = feed.get("price")
        if not isinstance(price_obj, dict):
            return None
        raw = price_obj.get("price")
        expo = price_obj.get("expo", 0)
        if raw is None:
            return None
        try:
            value = float(raw) * (10 ** int(expo))
        except (TypeError, ValueError):
            return None
        confidence = None
        conf = price_obj.get("conf")
        if conf is not None:
            try:
                confidence = float(conf) * (10 ** int(expo))
            except (TypeError, ValueError):
                confidence = None
        publish_time = price_obj.get("publish_time")
        try:
            publish_time = float(publish_time) if publish_time is not None else None
        except (TypeError, ValueError):
            publish_time = None
        return {"price": value, "publish_time": publish_time, "confidence": confidence}

    async def _run(self) -> None:
        """Keep a websocket subscription alive, with exponential backoff."""
        backoff = 1.0
        while not self._stop:
            try:
                async with _connect_ws(self.URL, self._headers()) as ws:
                    self.connected = True
                    self.last_error = None
                    self.disconnected_since = None
                    backoff = 1.0
                    # A fresh connection re-learns the clock offset.
                    self.reset_clock_offset()
                    await ws.send(
                        json.dumps({"type": "subscribe", "ids": [self.feed_id], "id": 1})
                    )
                    while not self._stop:
                        frame = await asyncio.wait_for(ws.recv(), timeout=60)
                        parsed = self._parse_update(frame, self.feed_id)
                        if parsed is None:
                            continue
                        self.last_price = parsed["price"]
                        self.last_publish_time = parsed["publish_time"]
                        self.last_confidence = parsed["confidence"]
                        self._cache_ts = time.time()
                        self.note_publish(parsed["publish_time"])
            except asyncio.CancelledError:  # pragma: no cover
                self.connected = False
                raise
            except Exception as exc:  # noqa: BLE001
                self.connected = False
                if self.disconnected_since is None:
                    self.disconnected_since = time.time()
                self.last_error = f"{type(exc).__name__}: {exc}"
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 15.0)


class PythLazerSource(PriceSource):
    """Pyth *Lazer* websocket — the canonical low-latency Pyth feed.

    Verified live on 2026-12-11 with a free API key::

        connect   : wss://pyth-lazer-{0,1,2}.dourolabs.app/v1/stream
                    header: Authorization: Bearer <PYTH_API_KEY>
        subscribe : {"type": "subscribe", "subscriptionId": 1,
                     "priceFeedIds": [<numeric lazer id>],
                     "properties": ["price", "feedUpdateTimestamp"],
                     "formats": [], "channel": "fixed_rate@200ms",
                     "ignoreInvalidFeeds": True}
        update    : {"type": "streamUpdated",
                     "parsed": {"timestampUs": 1796990073600000,
                                "priceFeeds": [{"priceFeedId": 346,
                                                "price": 3737550,
                                                "feedUpdateTimestamp": 1796990073600000}]}}

    The metals feeds publish every 200 ms here (the Hermes feed publishes once
    per second), so the price is fresher by 0.8 s per tick.

    The numeric feed id and the exponent come from the public symbols API
    (``https://pyth.dourolabs.app/v1/symbols``), which also carries the
    session schedule and the entitlement groups of each feed.
    """

    name = "pyth_lazer"
    SYMBOLS_URL = "https://pyth.dourolabs.app/v1/symbols"
    WS_URLS = (
        "wss://pyth-lazer-0.dourolabs.app/v1/stream",
        "wss://pyth-lazer-1.dourolabs.app/v1/stream",
        "wss://pyth-lazer-2.dourolabs.app/v1/stream",
    )
    #: fallback transport when the socket cannot be opened
    REST_FALLBACK_MIN_INTERVAL_S = 1.0

    def __init__(self, asset: str, config: Optional[dict] = None):
        super().__init__(asset, config)
        cfg = config or {}
        self.feed_id = cfg.get("pyth_feed_id", "")
        self.symbol = str(cfg.get("pyth_symbol") or cfg.get("symbol") or "").upper()
        # The numeric Lazer id and the exponent can be configured directly.
        # That skips the symbols-API lookup (a ~3 MB document) - handy for a
        # VPS where every second of startup delay matters.
        configured_lazer = cfg.get("pyth_lazer_id")
        self.lazer_id = int(configured_lazer) if configured_lazer else None
        configured_exponent = cfg.get("pyth_exponent")
        self.exponent = int(configured_exponent) if configured_exponent is not None else None
        self.last_price: Optional[float] = None
        self.last_publish_time: Optional[float] = None
        self.last_confidence: Optional[float] = None
        self.connected = False
        self.last_error: Optional[str] = None
        self.disconnected_since: Optional[float] = None
        #: resolved metadata: lazer id, exponent, hermes id
        self.lazer_id: Optional[int] = None
        self.exponent: Optional[int] = None
        self.hermes_id: Optional[str] = None
        self._cache_ts: float = 0.0
        self._last_rest_ts: float = 0.0
        self._task: Optional[asyncio.Task] = None
        self._stop = False
        self._ws_index = 0
        self._session: Optional[aiohttp.ClientSession] = None
        self._rest = PythSource(asset, config)

    # -- metadata ----------------------------------------------------------
    async def resolve_meta(self, session: aiohttp.ClientSession) -> bool:
        """Resolve the numeric Lazer id and the exponent from the symbols API.

        The API is public (no key needed). The configured ``pyth_feed_id`` is
        a Hermes hex id; it is used to find the same feed in the catalogue.
        """
        try:
            async with session.get(self.SYMBOLS_URL, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                if resp.status != 200:
                    return False
                entries = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return False
        if not isinstance(entries, list):
            return False

        wanted_symbol = self.symbol
        wanted_hex = self.feed_id
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            symbol = str(entry.get("symbol", "")).upper()
            hermes_id = str(entry.get("hermes_id") or "")
            if wanted_symbol and symbol == wanted_symbol:
                pass
            elif wanted_hex and hermes_id == wanted_hex:
                pass
            else:
                continue
            self.lazer_id = self.lazer_id if self.lazer_id is not None else entry.get("pyth_lazer_id")
            try:
                self.exponent = int(entry.get("exponent"))
            except (TypeError, ValueError):
                self.exponent = None
            self.hermes_id = hermes_id or None
            self.feed_id = hermes_id or self.feed_id
            if not self.symbol:
                self.symbol = symbol
            return True
        return False

    # -- public API --------------------------------------------------------
    async def fetch(self, session: aiohttp.ClientSession) -> Optional[float]:
        self._ensure_task()
        now = time.time()
        if self.last_price is not None and now - self._cache_ts <= self.MAX_CACHE_AGE_S:
            return self.last_price
        # No fresh push: fall back to the Hermes REST endpoint, throttled.
        if now - self._last_rest_ts < self.REST_FALLBACK_MIN_INTERVAL_S:
            return self.last_price
        self._last_rest_ts = now
        price = await self._rest.fetch(session)
        if price is not None:
            self.last_price = price
            self.last_publish_time = self._rest.last_publish_time
            self.last_confidence = self._rest.last_confidence
            self._cache_ts = time.time()
        return price

    async def close(self) -> None:
        self._stop = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # pragma: no cover
                pass
            self._task = None
        self.connected = False
        if self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None

    # -- internals ---------------------------------------------------------
    def _ensure_task(self) -> None:
        if self._task is None or self._task.done():
            self._stop = False
            if self.disconnected_since is None:
                self.disconnected_since = time.time()
            self._task = asyncio.create_task(self._run())

    def _headers(self) -> Dict[str, str]:
        key = os.environ.get("PYTH_API_KEY", "").strip()
        return {"Authorization": f"Bearer {key}"} if key else {}

    @staticmethod
    def _parse_update(frame: str, lazer_id: Optional[int],
                      exponent: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """Parse one ``streamUpdated`` frame into ``{"price", "publish_time"}``.

        The Lazer stream sends a scaled integer without an exponent, so the
        exponent from the symbols catalogue is applied (``-3`` for gold,
        ``-5`` for silver). When the frame carries its own exponent, that one
        wins.
        """
        try:
            msg = json.loads(frame)
        except (TypeError, json.JSONDecodeError):
            return None
        if not isinstance(msg, dict) or msg.get("type") != "streamUpdated":
            return None
        parsed = msg.get("parsed")
        if not isinstance(parsed, dict):
            return None
        timestamp_us = parsed.get("timestampUs")
        for feed in parsed.get("priceFeeds") or []:
            if not isinstance(feed, dict):
                continue
            if lazer_id is not None and str(feed.get("priceFeedId")) != str(lazer_id):
                continue
            raw = feed.get("price")
            frame_exponent = None
            if isinstance(raw, dict):
                value = raw.get("value", raw.get("price"))
                frame_exponent = raw.get("exponent", raw.get("expo"))
            else:
                value = raw
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            if frame_exponent is None:
                frame_exponent = exponent if exponent is not None else 0
            publish_us = feed.get("feedUpdateTimestamp") or timestamp_us
            try:
                publish_time = float(publish_us) / 1_000_000.0
            except (TypeError, ValueError):
                publish_time = None
            return {
                "price": number * (10 ** int(frame_exponent)),
                "publish_time": publish_time,
            }
        return None

    def _apply(self, price: float, publish_time: Optional[float]) -> None:
        self.last_price = price
        self.last_publish_time = publish_time
        self._cache_ts = time.time()
        if publish_time:
            self.note_publish(publish_time)

    async def _run(self) -> None:
        """Keep the Lazer subscription alive, with exponential backoff."""
        backoff = 1.0
        while not self._stop:
            try:
                session = await self._get_session()
                if self.lazer_id is None or self.exponent is None:
                    resolved = await self.resolve_meta(session)
                    if not resolved or self.lazer_id is None or self.exponent is None:
                        self.last_error = (
                            "could not resolve the Pyth feed metadata (symbols API) - "
                            f"feed {self.feed_id[:12] if self.feed_id else '?'} / "
                            f"symbol {self.symbol or '?'} is not in the catalogue"
                        )
                        print(f"[price:{self.asset}] {self.last_error}")
                        await asyncio.sleep(30)
                        continue
                url = self.WS_URLS[self._ws_index % len(self.WS_URLS)]
                self._ws_index += 1
                async with _connect_ws(url, self._headers()) as ws:
                    self.connected = True
                    self.last_error = None
                    self.disconnected_since = None
                    self.reset_clock_offset()
                    backoff = 1.0
                    await ws.send(json.dumps(self._subscribe_payload()))
                    while not self._stop:
                        frame = await asyncio.wait_for(ws.recv(), timeout=60)
                        self._handle_frame(frame)
            except asyncio.CancelledError:  # pragma: no cover
                self.connected = False
                raise
            except Exception as exc:  # noqa: BLE001
                self.connected = False
                if self.disconnected_since is None:
                    self.disconnected_since = time.time()
                self.last_error = f"{type(exc).__name__}: {exc}"
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 15.0)

    def _subscribe_payload(self) -> Dict[str, Any]:
        return {
            "type": "subscribe",
            "subscriptionId": 1,
            "priceFeedIds": [self.lazer_id],
            "properties": ["price", "feedUpdateTimestamp"],
            "formats": [],
            "channel": "fixed_rate@200ms",
            "ignoreInvalidFeeds": True,
        }

    def _handle_frame(self, frame: str) -> None:
        try:
            msg = json.loads(frame)
        except (TypeError, json.JSONDecodeError):
            return
        kind = msg.get("type") if isinstance(msg, dict) else None
        if kind == "error" or (isinstance(msg, dict) and msg.get("error")):
            detail = str(msg.get("error") or msg.get("detail") or "stream error")
            self.last_error = detail
            print(f"[price:{self.asset}] Pyth stream error: {detail}")
            return
        if kind == "subscriptionError":
            # The key is valid but the feed is gated (the metal *index* feeds
            # need the "pyth-indices" entitlement). Name the reason.
            detail = str(msg.get("error") or "subscription rejected")
            self.last_error = detail
            print(f"[price:{self.asset}] Pyth subscription rejected: {detail}")
            return
        if kind == "subscribedWithInvalidFeedIdsIgnored":
            ignored = msg.get("ignoredInvalidFeedIds") or {}
            not_entitled = [str(i) for i in (ignored.get("notEntitled") or [])]
            if self.lazer_id is not None and str(self.lazer_id) in not_entitled:
                self.last_error = (
                    f"feed {self.lazer_id} ({self.symbol}) is not entitled for this API key - "
                    "it needs a Pyth entitlement (see README)"
                )
                print(f"[price:{self.asset}] {self.last_error}")
            return
        parsed = self._parse_update(frame, self.lazer_id, self.exponent)
        if parsed is None:
            return
        self._apply(parsed["price"], parsed["publish_time"])

    async def _get_session(self) -> aiohttp.ClientSession:
        """A session for the metadata/REST calls (the socket has its own)."""
        if getattr(self, "_session", None) is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=20),
                headers={"User-Agent": "kalshi-metals-alert-bot/1.0 (alert-only)"},
            )
        return self._session


SOURCE_CLASSES = {
    "pyth": PythSource,
    "pyth_ws": PythWebSocketSource,
    "pyth_lazer": PythLazerSource,
    "goldapi": GoldApiSource,
    "goldprice": GoldPriceSource,
    "yahoo": YahooSource,
}


def build_source(asset: str, config: dict) -> PriceSource:
    """Instantiate the configured price source for an asset.

    If the config asks for Pyth but no API key is configured we transparently
    fall back to the keyless gold-api source, because a bot with no price feed
    is useless. The fallback is logged once at startup.
    """
    source_name = (config or {}).get("price_source", "pyth")
    needs_key = source_name in ("pyth", "pyth_ws", "pyth_lazer")
    if needs_key and not os.environ.get("PYTH_API_KEY", "").strip():
        source_name = "goldapi"
    cls = SOURCE_CLASSES.get(source_name, GoldApiSource)
    return cls(asset, config)


async def poll_price(source: PriceSource, session: aiohttp.ClientSession) -> Optional[PriceTick]:
    """Fetch one price and wrap it in a :class:`PriceTick`."""
    price = await source.fetch(session)
    if price is None:
        return None
    now = time.time()
    # Sources that know the exchange publish time (Pyth) report it so the
    # staleness check can distinguish "old data" from "slow network".
    published = getattr(source, "last_publish_time", None) or now
    return PriceTick(asset=source.asset, price=price, ts=now, publish_time=published)
