"""Telegram Bot API client and message formatting.

Only the Bot API is used (no third-party SDK), which keeps the dependency
list short. Every outgoing message is restricted to the configured chat id.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Optional

import aiohttp

from .models import Alert
from .utils import fmt_cents, fmt_duration, fmt_price

API_BASE = "https://api.telegram.org"


class TelegramClient:
    """Minimal async Telegram Bot API client."""

    def __init__(self, token: str, chat_id: Optional[int] = None,
                 session: Optional[aiohttp.ClientSession] = None):
        self.token = token
        self.chat_id = chat_id
        self._session = session
        self._owns_session = session is None
        self._last_send = 0.0
        self._sent_timestamps: List[float] = []

    async def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=20),
                headers={"User-Agent": "kalshi-metals-alert-bot/1.0"},
            )
            self._owns_session = True
        return self._session

    async def call(self, method: str, payload: Optional[Dict[str, Any]] = None) -> Any:
        url = f"{API_BASE}/bot{self.token}/{method}"
        session = await self.session()
        async with session.post(url, json=payload or {}) as resp:
            body = await resp.json()
        if not body.get("ok"):
            raise RuntimeError(f"Telegram {method} failed: {body.get('description')}")
        return body.get("result")

    async def send(self, text: str, chat_id: Optional[int] = None) -> bool:
        """Send a message. Returns False when rate limited or misconfigured."""
        target = chat_id or self.chat_id
        if not target:
            print("[telegram] no chat id configured, message dropped")
            return False
        now = time.time()
        # Keep at most 20 messages per minute.
        self._sent_timestamps = [t for t in self._sent_timestamps if now - t < 60]
        if len(self._sent_timestamps) >= 20:
            await asyncio.sleep(1.0)
            self._sent_timestamps = [t for t in self._sent_timestamps if time.time() - t < 60]
        self._sent_timestamps.append(now)
        try:
            await self.call(
                "sendMessage",
                {
                    "chat_id": target,
                    "text": text,
                    "disable_web_page_preview": True,
                },
            )
            return True
        except Exception as exc:  # pragma: no cover - network issues
            print(f"[telegram] send failed: {exc}")
            return False

    async def get_updates(self, offset: Optional[int] = None, timeout: int = 25) -> List[Dict[str, Any]]:
        """Long-poll for new messages."""
        payload: Dict[str, Any] = {"timeout": timeout, "allowed_updates": ["message"]}
        if offset is not None:
            payload["offset"] = offset
        try:
            result = await self.call("getUpdates", payload)
        except Exception as exc:  # pragma: no cover
            print(f"[telegram] getUpdates failed: {exc}")
            return []
        return result or []

    async def close(self) -> None:
        if self._session and self._owns_session and not self._session.closed:
            await self._session.close()


# ---------------------------------------------------------------------------
# Message formatting
# ---------------------------------------------------------------------------

def format_alert(alert: Alert, notes: Optional[List[str]] = None) -> str:
    """The main alert message."""
    lines = [
        f"[{alert.label}] {alert.setup_display}",
        f"Ticker: {alert.ticker}",
        f"Target price: {fmt_price(alert.target_price)}",
        f"Direction: Buy {alert.direction}",
        f"Current ask: {fmt_cents(alert.ask)}  (max entry {fmt_cents(alert.max_entry)})",
    ]
    if alert.take_profit:
        lines.append(f"Take profit: {fmt_cents(alert.take_profit)}  (+{alert.take_profit - (alert.ask or 0)}c)")
        lines.append("TP price hit -> you will get a follow-up alert")
    else:
        lines.append("Take profit: hold to expiry")
    lines.append(f"Time left: {fmt_duration((alert.minutes_left or 0) * 60)}")

    price = alert.details.get("price")
    if price is not None:
        lines.append(f"Price now: {fmt_price(price)}")
    distance = alert.details.get("distance_to_target_pct")
    if distance is not None:
        lines.append(f"Distance to target: {distance:+.3f}%")
    bounce = alert.details.get("bounce_pct")
    if bounce is not None:
        lines.append(f"Bounce: {bounce:.3f}% over {alert.details.get('bounce_lookback_s')}s")
    move = alert.details.get("move_pct")
    if move is not None:
        lines.append(
            f"Move: {move:+.3f}% over {alert.details.get('move_lookback_s')}s, "
            f"odds moved {alert.details.get('odds_move_cents', 0):+.1f}c"
        )
    for note in notes or []:
        lines.append(f"Note: {note}")
    lines.append("Alert only - no order was placed.")
    return "\n".join(lines)


def format_tp_hit(alert: Alert, hit_price: Optional[int]) -> str:
    """Follow-up message when the take-profit price is reached."""
    return "\n".join(
        [
            f"[{alert.label}] Take profit hit - {alert.setup_display}",
            f"Ticker: {alert.ticker}",
            f"Direction: Buy {alert.direction}",
            f"TP target: {fmt_cents(alert.take_profit)}  reached at {fmt_cents(hit_price or alert.take_profit)}",
            f"Entry was: {fmt_cents(alert.ask)}  ->  gross move {fmt_cents((hit_price or alert.take_profit) - (alert.ask or 0))}",
            "Consider taking profit now. Alert only - no order was placed.",
        ]
    )


def format_health(title: str, lines: List[str]) -> str:
    return "\n".join([f"HEALTH: {title}"] + [f"- {line}" for line in lines])


def format_rollover(label: str, ticker: str, target_price: Optional[float],
                    minutes_left: Optional[float]) -> str:
    left = fmt_duration((minutes_left or 0) * 60) if minutes_left is not None else "?"
    return "\n".join(
        [
            f"[{label}] New contract",
            f"Ticker: {ticker}",
            f"Target price: {fmt_price(target_price)}",
            f"Time left: {left}",
        ]
    )
