"""Kalshi market data client — **read only, by construction**.

This module can only issue ``GET`` requests against a small allow-list of
market-data endpoints. Order placement, portfolio and trading endpoints are
not reachable from here: :meth:`KalshiClient._request` raises if anything
else is requested. The bot therefore *cannot* place a trade even by accident.

Endpoints used (public, no API key required):

    GET /trade-api/v2/markets?series_ticker=KXGOLD15M&status=open&limit=50
    GET /trade-api/v2/markets/<ticker>
    GET /trade-api/v2/series/<series ticker>

WebSocket (optional, used for low-latency odds):

    wss://api.electrum.kalshi.com/trade-api/ws/v2   channel: market_ticker
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, Dict, List, Optional

import aiohttp
import websockets

from .models import MarketSnapshot
from .utils import cents

BASE_URL = "https://api.electrum.kalshi.com/trade-api/v2"
WS_URL = "wss://api.electrum.kalshi.com/trade-api/ws/v2"

#: Only these read-only market-data paths may be requested.
ALLOWED_PATH_PREFIXES = (
    "/markets",
    "/series/",
    "/events/",
    "/exchange/announcements",
)

#: Anything that smells like trading is rejected outright.
FORBIDDEN_SUBSTRINGS = (
    "/orders",
    "/portfolio",
    "/trades",
    "/transactions",
    "/positions",
    "/resting",
    "/cancel",
)

#: "Target Price: $52.837" style text inside the market rules.
_TARGET_PRICE_RE = re.compile(r"target\s*price\s*[:=]?\s*\$?\s*([0-9][0-9,]*(?:\.[0-9]+)?)", re.I)
_TO_BEAT_RE = re.compile(r"to\s*beat\s*\$?\s*([0-9][0-9,]*(?:\.[0-9]+)?)", re.I)
_DOLLAR_RE = re.compile(r"\$\s*([0-9][0-9,]*(?:\.[0-9]+)?)")


class KalshiReadOnlyError(RuntimeError):
    """Raised when code tries to call a non read-only endpoint."""


def parse_target_price(market: Dict[str, Any]) -> Optional[float]:
    """Extract the "To Beat" / strike price of a Kalshi market.

    Different Kalshi series expose this under different names, so we try the
    structured fields first and fall back to parsing the rules text. Returns
    ``None`` when nothing can be found (the caller then skips the market).
    """
    for key in ("target_price", "strike_price", "expiration_value", "strike"):
        value = market.get(key)
        if value in (None, ""):
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue

    for key in ("rules_primary", "rules_secondary", "title", "subtitle"):
        text = market.get(key)
        if not text:
            continue
        for pattern in (_TARGET_PRICE_RE, _TO_BEAT_RE):
            match = pattern.search(text)
            if match:
                try:
                    return float(match.group(1).replace(",", ""))
                except ValueError:
                    continue
        match = _DOLLAR_RE.search(text)
        if match:
            try:
                return float(match.group(1).replace(",", ""))
            except ValueError:
                continue
    return None


def _to_epoch(value: Any) -> Optional[float]:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    # ISO-8601 timestamps
    try:
        from datetime import datetime

        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def parse_market(raw: Dict[str, Any], series_ticker: str = "", now: Optional[float] = None) -> MarketSnapshot:
    """Turn a raw Kalshi market object into a :class:`MarketSnapshot`."""
    now = now if now is not None else time.time()
    event_ticker = raw.get("event_ticker", "")
    return MarketSnapshot(
        ticker=raw.get("ticker", ""),
        series_ticker=raw.get("series_ticker", series_ticker),
        event_ticker=event_ticker,
        target_price=parse_target_price(raw),
        yes_bid=cents(raw.get("yes_bid")),
        yes_ask=cents(raw.get("yes_ask")),
        no_bid=cents(raw.get("no_bid")),
        no_ask=cents(raw.get("no_ask")),
        last_price=cents(raw.get("last_price")),
        open_time=_to_epoch(raw.get("open_time")),
        close_time=_to_epoch(raw.get("close_time")) or _to_epoch(raw.get("expiration_time")),
        status=raw.get("status", ""),
        ts=now,
        raw=raw,
    )


class KalshiClient:
    """Read-only Kalshi market data client."""

    def __init__(self, api_key: str = "", base_url: str = BASE_URL, session: Optional[aiohttp.ClientSession] = None,
                 timeout: float = 15.0):
        self.api_key = api_key.strip()
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._session = session
        self._owns_session = session is None

    async def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout),
                headers={"User-Agent": "kalshi-metals-alert-bot/1.0 (alert-only)"},
            )
            self._owns_session = True
        return self._session

    def _headers(self) -> Dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    async def _request(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        """GET a market-data endpoint. Refuses anything that is not read-only."""
        lowered = path.lower()
        for bad in FORBIDDEN_SUBSTRINGS:
            if bad in lowered:
                raise KalshiReadOnlyError(f"blocked non read-only endpoint: {path}")
        if not any(lowered.startswith(prefix) for prefix in ALLOWED_PATH_PREFIXES):
            raise KalshiReadOnlyError(f"blocked endpoint not in allow-list: {path}")

        session = await self.session()
        url = f"{self.base_url}{path}"
        async with session.get(url, params=params, headers=self._headers()) as resp:
            if resp.status != 200:
                body = await resp.text()
                raise RuntimeError(f"Kalshi GET {path} -> HTTP {resp.status}: {body[:200]}")
            return await resp.json()

    async def list_open_markets(self, series_ticker: str, limit: int = 50) -> List[Dict[str, Any]]:
        """All currently open markets of a series (e.g. ``KXGOLD15M``)."""
        data = await self._request(
            "/markets",
            {"series_ticker": series_ticker, "status": "open", "limit": limit},
        )
        if isinstance(data, dict):
            markets = data.get("markets") or []
        elif isinstance(data, list):
            markets = data
        else:
            markets = []
        return [m for m in markets if isinstance(m, dict)]

    async def get_market(self, ticker: str) -> Optional[Dict[str, Any]]:
        """A single market by ticker."""
        try:
            data = await self._request(f"/markets/{ticker}")
        except RuntimeError:
            return None
        return data.get("market", data) if isinstance(data, dict) else None

    async def close(self) -> None:
        if self._session and self._owns_session and not self._session.closed:
            await self._session.close()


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


class KalshiStream:
    """Low-latency ``market_ticker`` websocket stream with auto reconnect."""

    def __init__(self, client: KalshiClient, on_tick, ws_url: str = WS_URL):
        self.client = client
        self.on_tick = on_tick          # async callable(market_dict)
        self.ws_url = ws_url
        self.tickers: List[str] = []
        self.connected = False
        self.last_error: Optional[str] = None
        self._task: Optional[asyncio.Task] = None
        self._stop = False

    def set_tickers(self, tickers: List[str]) -> None:
        self.tickers = list(tickers)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop = False
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._stop = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    async def _run(self) -> None:
        backoff = 1.0
        while not self._stop:
            try:
                headers = {"User-Agent": "kalshi-metals-alert-bot/1.0 (alert-only)"}
                if self.client.api_key:
                    headers["Authorization"] = f"Bearer {self.client.api_key}"
                async with _connect_ws(self.ws_url, headers) as ws:
                    self.connected = True
                    self.last_error = None
                    backoff = 1.0
                    if self.tickers:
                        await self._subscribe(ws)
                    while not self._stop:
                        raw = await ws.recv()
                        try:
                            message = json.loads(raw)
                        except (TypeError, ValueError):
                            continue
                        await self._dispatch(message)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.connected = False
                self.last_error = str(exc)[:200]
                if self._stop:
                    break
                print(f"[ws] disconnected: {self.last_error} - retry in {backoff:.0f}s")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    async def _subscribe(self, ws) -> None:
        payload = {
            "id": 1,
            "cmd": "subscribe",
            "params": {"channels": ["market_ticker"], "market_tickers": self.tickers},
        }
        await ws.send(json.dumps(payload))

    async def _dispatch(self, message: Dict[str, Any]) -> None:
        msg_type = message.get("msg_type") or message.get("type")
        if msg_type == "market_ticker":
            payload = message.get("market_ticker") or message.get("msg")
            if isinstance(payload, dict):
                await self.on_tick(payload)
        elif msg_type == "subscribed":
            # The server may need a fresh subscribe after a reconnect.
            if self.tickers:
                pass
