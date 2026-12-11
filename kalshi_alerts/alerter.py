"""Alert delivery, cooldowns and take-profit tracking."""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

from .csvlog import AlertLog
from .models import Alert, MarketSnapshot
from .telegram import TelegramClient, format_alert, format_health, format_tp_hit


class Alerter:
    """Sends alerts, enforces cooldowns and watches take-profit targets."""

    def __init__(self, telegram: TelegramClient, log: AlertLog, global_cooldown: float = 60.0,
                 paper: bool = False, max_alerts_per_hour: int = 0):
        self.telegram = telegram
        self.log = log
        self.global_cooldown = global_cooldown
        #: In paper mode the alert text is printed instead of being sent, and
        #: the CSV log is written to ``logs/paper_alerts.csv``.
        self.paper = paper
        #: rolling cap of alerts per asset (0 = unlimited)
        self.max_alerts_per_hour = int(max_alerts_per_hour or 0)
        self._window_fired: Dict[str, float] = {}   # asset:setup:ticker -> ts
        self._last_alert: Dict[str, float] = {}     # asset:setup -> ts
        self._alert_times: Dict[str, List[float]] = {}  # asset -> timestamps
        self._active: Dict[str, Alert] = {}         # asset:setup:ticker -> alert
        self._tp_done: set = set()
        self._health_state: Dict[str, bool] = {}

    # -- cooldowns ----------------------------------------------------------
    def can_fire(self, alert: Alert, now: Optional[float] = None) -> Tuple[bool, str]:
        """Check the cooldowns and the hourly cap: one per window, one per
        asset+setup, and at most N alerts per asset and hour."""
        now = now if now is not None else time.time()
        window_key = alert.key
        if window_key in self._window_fired:
            return False, "already alerted in this window"
        last = self._last_alert.get(f"{alert.asset}:{alert.setup}")
        if last is not None and now - last < self.global_cooldown:
            remaining = int(self.global_cooldown - (now - last))
            return False, f"global cooldown, {remaining}s left"
        if self.max_alerts_per_hour:
            recent = [t for t in self._alert_times.get(alert.asset, []) if now - t <= 3600]
            if len(recent) >= self.max_alerts_per_hour:
                return False, f"hourly cap reached ({self.max_alerts_per_hour}/h)"
        return True, ""

    # -- sending ------------------------------------------------------------
    async def fire(self, alert: Alert, notes: Optional[List[str]] = None,
                   now: Optional[float] = None) -> bool:
        """Send an alert, log it and register it for take-profit tracking."""
        now = now if now is not None else time.time()
        allowed, reason = self.can_fire(alert, now)
        if not allowed:
            print(f"[alert] suppressed {alert.key}: {reason}")
            return False

        text = format_alert(alert, notes)
        if self.paper:
            print("[paper] ---- alert ----")
            print(text)
            print("[paper] ----------------")
            sent = True
        else:
            sent = await self.telegram.send(text)
        self._window_fired[alert.key] = now
        self._last_alert[f"{alert.asset}:{alert.setup}"] = now
        self._alert_times.setdefault(alert.asset, []).append(now)
        self._active[alert.key] = alert
        self.log.add(alert, notes)
        print(f"[alert] {'sent' if sent else 'NOT SENT'}: {alert.key} {alert.direction} @ {alert.ask}c")
        return sent

    # -- take profit --------------------------------------------------------
    async def check_take_profits(self, asset: str, snap: MarketSnapshot) -> List[Alert]:
        """Send the follow-up alert when a TP price is reached.

        The exit price is the *bid* — that is what you can actually sell at.
        """
        hits: List[Alert] = []
        for key, alert in list(self._active.items()):
            if alert.asset != asset or alert.ticker != snap.ticker:
                continue
            if not alert.take_profit or key in self._tp_done:
                continue
            ask = snap.ask_for(alert.direction)
            bid = snap.bid_for(alert.direction)
            exit_price = bid if bid is not None else ask
            if exit_price is None or exit_price < alert.take_profit:
                continue
            self._tp_done.add(key)
            tp_text = format_tp_hit(alert, exit_price)
            if self.paper:
                print("[paper] ---- take profit ----")
                print(tp_text)
            else:
                await self.telegram.send(tp_text)
            pnl = exit_price - (alert.ask or 0)
            self.log.update(alert, odds_at_tp=exit_price, pnl_cents=pnl)
            hits.append(alert)
            print(f"[alert] TP hit: {key} at {exit_price}c (+{pnl}c)")
        return hits

    # -- window close -------------------------------------------------------
    async def close_window(self, asset: str, snap: MarketSnapshot,
                           final_price: Optional[float]) -> None:
        """Finalise every open alert of a contract when the window ends."""
        for key, alert in list(self._active.items()):
            if alert.asset != asset or alert.ticker != snap.ticker:
                continue
            odds_at_expiry = snap.bid_for(alert.direction)
            if odds_at_expiry is None:
                odds_at_expiry = snap.ask_for(alert.direction)
            outcome = ""
            pnl: Any = ""
            if final_price is not None and alert.target_price is not None:
                settled_yes = final_price >= alert.target_price
                won = (settled_yes and alert.direction == "YES") or (
                    not settled_yes and alert.direction == "NO"
                )
                outcome = ("YES" if settled_yes else "NO") + (" (win)" if won else " (loss)")
                if odds_at_expiry is not None:
                    # A winning contract is worth its final price, a losing one
                    # expires worthless (0c).
                    pnl = (odds_at_expiry - (alert.ask or 0)) if won else (0 - (alert.ask or 0))
            self.log.update(
                alert,
                odds_at_expiry=odds_at_expiry if odds_at_expiry is not None else "",
                final_outcome=outcome or "expired",
                pnl_cents=pnl,
            )
            self._active.pop(key, None)
            self._tp_done.discard(key)

    def forget_window(self, asset: str, ticker: str) -> None:
        """Drop cooldown bookkeeping for a contract that has expired."""
        prefix = f"{asset}:"
        for key in [k for k in self._window_fired if k.startswith(prefix) and k.endswith(f":{ticker}")]:
            self._window_fired.pop(key, None)

    # -- health -------------------------------------------------------------
    async def health(self, name: str, healthy: bool, lines: List[str],
                     notify: bool = True) -> None:
        """Send a health message only when the state changes."""
        previous = self._health_state.get(name)
        self._health_state[name] = healthy
        if previous == healthy:
            return
        if not notify:
            return
        if healthy:
            text = format_health(f"{name} recovered", lines)
        else:
            text = format_health(f"{name} problem", lines)
        await self.telegram.send(text)
