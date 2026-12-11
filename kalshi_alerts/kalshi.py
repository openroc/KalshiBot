"""Kalshi market-data client — READ ONLY, by construction.

Safety model
------------
The bot only ever *reads*. Two independent guards enforce that:

1. Every REST path must start with one of :data:`ALLOWED_PATH_PREFIXES`.
   Anything else raises :class:`KalshiReadOnlyError` - a whitelist, so a new
   trading endpoint is blocked by default rather than allowed by accident.
2. Every path that looks like trading (``/orders``, ``/portfolio`` …) is
   rejected outright, even if it were added to the whitelist by mistake.

The websocket only subscribes to the public read channels (``ticker``,
``market_ticker``, ``orderbook_delta``). There is no order channel anywhere in
this module.

API notes (current 2026 contract)
----------------------------------
* REST base : ``https://external-api.kalshi.com/trade-api/v2``
* WebSocket : ``wss://external-api-ws.kalshi.com/trade-api/ws/v2``
* The websocket handshake requires signed API-key headers even for the public
  channels: ``KALSHI-ACCESS-KEY`` / ``KALSHI-ACCESS-SIGNATURE`` /
  ``KALSHI-ACCESS-TIMESTAMP``, where the signature covers
  ``"{timestamp_ms}GET/trade-api/ws/v2"``. REST market data is public and works
  without a key.
* Market payloads changed in 2026: timestamps are ISO-8601, prices are dollar
  strings in ``*_dollars`` fields, volumes live in ``volume_fp``, the strike is
  ``floor_strike`` / ``cap_strike`` (and repeats in the subtitle), and
  ``series_ticker`` is no longer part of the market object. The old shape is
  still accepted here.
* Order books are published as BIDS on both sides, so
  ``yes_ask = 100 - best_no_bid`` and ``no_ask = 100 - best_yes_bid``.
* A quote of exactly ``0`` means "no market here", not "free" — it is reported
  as a missing quote so a dead market cannot look like a 0c ask.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import aiohttp
import websockets

from .models import MarketSnapshot

BASE_URL = "https://external-api.kalshi.com/trade-api/v2"
WS_URL = "wss://external-api-ws.kalshi.com/trade-api/ws/v2"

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

#: Proxy schemes we accept. ``sock5://`` is a common typo and gets fixed.
_PROXY_SCHEMES = ("http://", "https://", "socks5://", "socks5h://", "socks4://")


class KalshiReadOnlyError(RuntimeError):
    """Raised when code tries to call a non read-only endpoint."""


def _is_auth_error(exc: BaseException) -> bool:
    """True when a websocket handshake was rejected because of the credentials.

    ``websockets`` reports this as ``InvalidStatus`` with the HTTP status in
    the message, so the check works on the text, not on a specific class.
    """
    text = f"{type(exc).__name__}: {exc}".lower()
    return "401" in text or "403" in text or "unauthorized" in text or "forbidden" in text


def normalize_proxy(raw: Optional[str]) -> Optional[str]:
    """Clean up a proxy URL and check that it is usable.

    ``sock5://`` is a common typo for ``socks5://`` - fix it. An empty or
    unusable value becomes ``None`` (no proxy).
    """
    if not raw:
        return None
    value = str(raw).strip()
    if not value:
        return None
    if value.lower().startswith("sock5://"):
        value = "socks5://" + value[len("sock5://"):]
    if not value.lower().startswith(_PROXY_SCHEMES):
        return None
    return value


# ---------------------------------------------------------------------------
# price / time normalisation
# ---------------------------------------------------------------------------
def to_cents(value: Any) -> Optional[int]:
    """Normalise a Kalshi price to integer cents.

    Newer endpoints quote dollars (``"0.5600"``), older ones cents (``56``).
    Anything strictly below 1 is treated as a dollar quote.
    """
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip().replace("$", "")
        if value in ("", "None", "null"):
            return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return 0
    if number < 1.0:
        return int(round(number * 100))
    return int(round(number))


def quote_cents(value: Any) -> Optional[int]:
    """A price quote in cents, or ``None`` when there is no quote.

    A quote of exactly 0 means "no market here", not "free". Reporting it as a
    missing quote stops a dead market from looking like a 0c ask and firing
    bogus alerts.
    """
    cents = to_cents(value)
    if cents is None or cents <= 0:
        return None
    return cents


def _price_cents(market: Dict[str, Any], *names: str) -> Optional[int]:
    """Read the first usable price from a set of candidate field names."""
    for name in names:
        if name not in market:
            continue
        cents = quote_cents(market.get(name))
        if cents is not None:
            return cents
    return None


def _to_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).replace("$", "").replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def parse_timestamp(value: Any) -> Optional[float]:
    """Parse a Kalshi timestamp (ISO-8601 in 2026, epoch seconds before)."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def parse_target_price(market: Dict[str, Any]) -> Optional[float]:
    """Extract the strike ("Target Price") of a Kalshi market.

    The 2026 payload carries it as a number (``floor_strike`` /
    ``cap_strike``) and repeats it in the subtitle ("Target Price: $3,725.50").
    Older payloads used ``target_price`` / ``strike_price`` and a rules text.
    All of them are accepted; ``None`` means "not found".
    """
    for key in ("target_price", "strike_price", "expiration_value", "strike",
                "floor_strike", "cap_strike"):
        value = market.get(key)
        if value in (None, "") or isinstance(value, bool):
            continue
        number = _to_float(value)
        if number and number > 0:
            return number

    for key in ("yes_sub_title", "no_sub_title", "rules_primary", "rules_secondary",
                "rules", "title", "subtitle"):
        text = market.get(key)
        if not text or not isinstance(text, str):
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


def parse_market(raw: Dict[str, Any], series_ticker: str = "", now: Optional[float] = None) -> MarketSnapshot:
    """Turn a raw Kalshi market object into a :class:`MarketSnapshot`.

    ``series_ticker`` is injected by the caller: the 2026 market payload no
    longer carries it (only ``/events`` does).
    """
    now = now if now is not None else time.time()
    volume = _to_float(raw.get("volume_fp"))
    if volume is None:
        volume = _to_float(raw.get("volume"))
    return MarketSnapshot(
        ticker=str(raw.get("ticker") or ""),
        series_ticker=str(raw.get("series_ticker") or series_ticker or ""),
        event_ticker=str(raw.get("event_ticker") or ""),
        target_price=parse_target_price(raw),
        yes_bid=_price_cents(raw, "yes_bid_dollars", "yes_bid"),
        yes_ask=_price_cents(raw, "yes_ask_dollars", "yes_ask"),
        no_bid=_price_cents(raw, "no_bid_dollars", "no_bid"),
        no_ask=_price_cents(raw, "no_ask_dollars", "no_ask"),
        last_price=_price_cents(raw, "last_price_dollars", "last_price", "price"),
        open_time=parse_timestamp(raw.get("open_time")),
        close_time=parse_timestamp(raw.get("close_time")) or parse_timestamp(raw.get("expiration_time")),
        volume=int(volume) if volume is not None else 0,
        status=str(raw.get("status") or ""),
        ts=now,
        raw=raw,
    )


# ---------------------------------------------------------------------------
# authentication
# ---------------------------------------------------------------------------
class KalshiSigner:
    """Signs Kalshi requests with an API key.

    Supports the RSA (RSA-PSS / SHA-256) and Ed25519 keys Kalshi issues
    today - Ed25519 is the default for new keys.
    """

    def __init__(self, key_id: str, pem: str) -> None:
        from cryptography.hazmat.primitives import serialization

        self.key_id = key_id
        pem_bytes = pem.encode("utf-8") if isinstance(pem, str) else pem
        self.key = serialization.load_pem_private_key(pem_bytes, password=None)

    def sign(self, message: str) -> str:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

        raw = message.encode("utf-8")
        if isinstance(self.key, ed25519.Ed25519PrivateKey):
            signature = self.key.sign(raw)
        else:
            signature = self.key.sign(
                raw,
                padding.PSS(
                    mgf=padding.MGF1(hashes.SHA256()),
                    salt_length=padding.PSS.DIGEST_LENGTH,
                ),
                hashes.SHA256(),
            )
        return base64.b64encode(signature).decode("utf-8")

    def headers(self, method: str, path: str) -> Dict[str, str]:
        """Signed headers for one request (``path`` must not include the host)."""
        timestamp = str(int(time.time() * 1000))
        signature = self.sign(f"{timestamp}{method.upper()}{path}")
        return {
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-SIGNATURE": signature,
            "KALSHI-ACCESS-TIMESTAMP": timestamp,
        }


def load_signer_from_env() -> Optional[KalshiSigner]:
    """Build a signer from ``KALSHI_API_KEY_ID`` / ``KALSHI_PRIVATE_KEY``.

    The private key is one PEM string; keep the ``\\n`` escapes in ``.env``.
    """
    key_id = os.getenv("KALSHI_API_KEY_ID", "").strip()
    pem = os.getenv("KALSHI_PRIVATE_KEY", "")
    if not key_id or not pem:
        return None
    try:
        return KalshiSigner(key_id, pem.replace("\\n", "\n"))
    except Exception as exc:  # noqa: BLE001
        print(f"[kalshi] could not load the Kalshi private key: {type(exc).__name__}: {exc}")
        return None


# ---------------------------------------------------------------------------
# client
# ---------------------------------------------------------------------------
class KalshiClient:
    """Read-only Kalshi market data client."""

    def __init__(self, api_key: str = "", base_url: str = BASE_URL, session: Optional[aiohttp.ClientSession] = None,
                 timeout: float = 15.0, proxy: Optional[str] = None):
        self.api_key = api_key.strip()
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._session = session
        self._owns_session = session is None
        self.proxy = normalize_proxy(
            proxy or os.getenv("KALSHI_PROXY") or os.getenv("HTTPS_PROXY")
        )
        self.signer = load_signer_from_env()
        self.bearer = os.getenv("KALSHI_BEARER_TOKEN", "").strip() or None
        #: Last transport error, so the health check can say *why* there is no data.
        self.last_error: Optional[str] = None

    async def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout),
                headers={"User-Agent": "kalshi-metals-alert-bot/1.0 (alert-only)"},
            )
            self._owns_session = True
        return self._session

    def _headers(self, api_path: str = "") -> Dict[str, str]:
        """Headers for one REST request.

        ``api_path`` is the full path of the request (e.g.
        ``/trade-api/v2/markets``) - the signature covers exactly that path,
        so it has to be the one that is actually requested.
        """
        headers = {"Accept": "application/json"}
        if self.signer is not None:
            headers.update(self.signer.headers("GET", api_path or "/trade-api/v2/markets"))
        elif self.bearer:
            headers["Authorization"] = f"Bearer {self.bearer}"
        elif self.api_key:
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
        # The signature must cover the path that is actually requested.
        api_path = urlparse(url).path or path
        try:
            async with session.get(
                url,
                params=params,
                headers=self._headers(api_path),
                proxy=self.proxy,
            ) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    raise RuntimeError(f"Kalshi GET {path} -> HTTP {resp.status}: {body[:200]}")
                self.last_error = None
                return await resp.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            raise RuntimeError(self.last_error) from exc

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


def _connect_ws(url: str, headers: Dict[str, str], proxy: Optional[str] = None):
    """Build a websocket connection, tolerating both websockets header APIs.

    ``websockets`` renamed ``extra_headers`` to ``additional_headers`` in
    14.0; we try the new name first and fall back to the old one. The
    returned object is the ``connect`` context manager, not a coroutine.
    ``proxy`` support (and therefore ``python-socks`` for socks5://) only
    exists on newer versions, so it is added only when a proxy is set.
    """
    kwargs: Dict[str, Any] = {"additional_headers": headers}
    if proxy:
        kwargs["proxy"] = proxy
    try:
        return websockets.connect(url, **kwargs)
    except TypeError:
        kwargs.pop("proxy", None)
        try:
            return websockets.connect(url, additional_headers=headers)
        except TypeError:
            return websockets.connect(url, extra_headers=headers)


class OrderBook:
    """Local mirror of one market's order book (bids on both sides)."""

    def __init__(self) -> None:
        self.yes: Dict[float, float] = {}
        self.no: Dict[float, float] = {}
        self.seq: Optional[int] = None
        self.updated_ts: float = 0.0

    def apply_snapshot(self, book: Dict[str, Any]) -> None:
        self.yes = self._levels(book.get("yes"))
        self.no = self._levels(book.get("no"))

    @staticmethod
    def _levels(raw: Any) -> Dict[float, float]:
        out: Dict[float, float] = {}
        if not isinstance(raw, list):
            return out
        for level in raw:
            if isinstance(level, (list, tuple)) and len(level) >= 2:
                price = _to_float(level[0])
                size = _to_float(level[1])
                if price is None or size is None or size <= 0:
                    continue
                out[price] = size
        return out

    def apply_delta(self, price: Any, side: Any, count: Any) -> None:
        p = _to_float(price)
        c = _to_float(count)
        if p is None or c is None:
            return
        book = self.yes if str(side).lower() == "yes" else self.no
        if c <= 0:
            book.pop(p, None)
        else:
            book[p] = c

    def best_bid(self, side: str) -> Optional[float]:
        book = self.yes if side == "yes" else self.no
        return max(book) if book else None

    def yes_bid(self) -> Optional[int]:
        value = self.best_bid("yes")
        return None if value is None else to_cents(value)

    def no_bid(self) -> Optional[int]:
        value = self.best_bid("no")
        return None if value is None else to_cents(value)

    def yes_ask(self) -> Optional[int]:
        """The ask for YES is 100c minus the best NO bid (both sides are bids)."""
        no_bid = self.no_bid()
        return None if no_bid is None else max(0, 100 - no_bid)

    def no_ask(self) -> Optional[int]:
        yes_bid = self.yes_bid()
        return None if yes_bid is None else max(0, 100 - yes_bid)


class KalshiStream:
    """Low-latency websocket stream with auto reconnect.

    Subscribes to the public read channels only. The 2026 Kalshi websocket
    requires *signed* handshake headers, so it only works when
    ``KALSHI_API_KEY_ID`` + ``KALSHI_PRIVATE_KEY`` are configured. Without
    them the stream is simply not started: the bot says so once and keeps
    working on the REST polling path (which also carries the YES/NO
    quotes), instead of spamming a 401 every few seconds.
    """

    def __init__(self, client: KalshiClient, on_tick, ws_url: str = WS_URL):
        self.client = client
        self.on_tick = on_tick          # async callable(market_dict)
        self.ws_url = ws_url
        self.tickers: List[str] = []
        self.connected = False
        self.last_error: Optional[str] = None
        self.books: Dict[str, OrderBook] = {}
        self._task: Optional[asyncio.Task] = None
        self._stop = False
        self._req_id = 0
        #: True when the stream gave up (no credentials / rejected handshake).
        self.disabled = False
        self.disabled_reason: Optional[str] = None
        #: Probe mode connects even without credentials.
        self.force_connect = False

    def set_tickers(self, tickers: List[str]) -> None:
        self.tickers = list(tickers)

    def start(self, force: bool = False) -> None:
        """Start the stream.

        ``force=True`` connects even without credentials - the probe uses it
        to show the real handshake error instead of skipping the check.
        """
        if self.disabled:
            return
        self.force_connect = force
        if self._task is None or self._task.done():
            self._stop = False
            self._task = asyncio.create_task(self._run())

    def disable(self, reason: str) -> None:
        """Stop trying to connect and remember why (shown in the log)."""
        if self.disabled:
            return
        self.disabled = True
        self.disabled_reason = reason
        self.connected = False
        self.last_error = reason
        print(f"[kalshi] {reason}")

    async def stop(self) -> None:
        self._stop = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    def _headers(self) -> Dict[str, str]:
        headers = {"User-Agent": "kalshi-metals-alert-bot/1.0 (alert-only)"}
        signer = getattr(self.client, "signer", None)
        if signer is not None:
            # The signature covers the path only (no host, no query).
            headers.update(signer.headers("GET", "/trade-api/ws/v2"))
        elif getattr(self.client, "bearer", None):
            headers["Authorization"] = f"Bearer {self.client.bearer}"
        elif getattr(self.client, "api_key", ""):
            headers["Authorization"] = f"Bearer {self.client.api_key}"
        return headers

    def has_credentials(self) -> bool:
        """True when the handshake can be signed or authorised."""
        return bool(
            getattr(self.client, "signer", None)
            or getattr(self.client, "bearer", None)
            or getattr(self.client, "api_key", "")
        )

    async def _run(self) -> None:
        if not self.has_credentials() and not self.force_connect:
            self.disable(
                "websocket needs signed headers (KALSHI_API_KEY_ID + "
                "KALSHI_PRIVATE_KEY); continuing with REST polling. "
                "The key only buys faster updates."
            )
            return
        backoff = 1.0
        while not self._stop:
            try:
                async with _connect_ws(self.ws_url, self._headers(), self.client.proxy) as ws:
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
                self.last_error = f"{type(exc).__name__}: {exc}"[:200]
                if self._stop:
                    break
                # A rejected handshake (401/403) will not fix itself by
                # retrying - stop and let the REST path carry the bot.
                if _is_auth_error(exc):
                    self.disable(
                        "websocket handshake rejected ("
                        f"{self.last_error}) - the key is missing or wrong; "
                        "continuing with REST polling"
                    )
                    return
                print(f"[ws] disconnected: {self.last_error} - retry in {backoff:.0f}s")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    async def _subscribe(self, ws) -> None:
        self._req_id += 1
        payload = {
            "id": self._req_id,
            "cmd": "subscribe",
            "params": {
                "channels": ["ticker", "market_ticker", "orderbook_delta"],
                "market_tickers": list(self.tickers),
            },
        }
        await ws.send(json.dumps(payload))

    def book(self, ticker: str) -> OrderBook:
        if ticker not in self.books:
            self.books[ticker] = OrderBook()
        return self.books[ticker]

    async def _dispatch(self, message: Dict[str, Any]) -> None:
        msg_type = message.get("msg_type") or message.get("type")
        if msg_type in ("ticker", "market_ticker"):
            payload = message.get("market_ticker") or message.get("msg") or message
            if isinstance(payload, dict):
                await self.on_tick(payload)
        elif msg_type == "orderbook_snapshot":
            self._apply_book(message, snapshot=True)
        elif msg_type == "orderbook_delta":
            self._apply_book(message, snapshot=False)

    def _apply_book(self, message: Dict[str, Any], snapshot: bool) -> None:
        """Fold an order-book message into the local book."""
        ticker = str(message.get("market_ticker") or "")
        if not ticker:
            return
        book = self.book(ticker)
        if snapshot:
            book.apply_snapshot(message.get("orderbook") or {})
        else:
            book.apply_delta(message.get("price"), message.get("side"), message.get("count"))
        book.seq = message.get("seq")
        book.updated_ts = time.time()
