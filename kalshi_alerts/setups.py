"""The three alert setups.

Every threshold comes from the per-asset config, so the same code serves gold
and silver (and any future series) with different numbers.

Setup A — Dip Reversal
    price < target price, YES ask <= max entry, 4-8 min left, and the price
    has bounced >= bounce_pct within the lookback window  -> Buy YES

Setup B — Momentum Scalp
    the underlying moved >= move_pct while the contract odds moved less than
    odds_move_max_cents, 5-12 min left, direction of the move
    -> Buy YES / Buy NO with a take-profit target

Setup C — Overreaction Fade
    early in the window (>= fade.min_minutes_left), the price is far from the
    target and the contract is extremely one-sided (YES >= 85c or <= 15c)
    -> buy the cheap side, but only if it costs <= max entry
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from .history import OddsHistory, PriceHistory
from .models import Alert, MarketSnapshot

SETUP_DISPLAY = {
    "dip": "Setup A - Dip Reversal",
    "momentum": "Setup B - Momentum Scalp",
    "fade": "Setup C - Overreaction Fade",
}


def _min_in_window(history: PriceHistory, asset: str, seconds: float, now: float) -> Optional[float]:
    """Lowest price seen in the last ``seconds`` (used for "bounced")."""
    return history.min_in_window(asset, seconds, now)


def setup_dip(asset: str, cfg: Dict[str, Any], price: float, snap: MarketSnapshot,
              history: PriceHistory, now: float) -> Optional[Alert]:
    """Setup A: buy the dip after a small bounce."""
    params = cfg.get("params", {})
    dip = params.get("dip", {})
    max_entry = int(params.get("max_entry_cents", 15))

    if snap.target_price is None or price >= snap.target_price:
        return None
    if snap.yes_ask is None or snap.yes_ask > max_entry:
        return None

    minutes_left = snap.minutes_left
    if minutes_left is None:
        return None
    if not (float(dip.get("min_minutes_left", 4)) <= minutes_left <= float(dip.get("max_minutes_left", 8))):
        return None

    lookback = float(dip.get("bounce_lookback_s", 60))
    low = _min_in_window(history, asset, lookback, now)
    if low is None or low <= 0:
        return None
    bounce = (price - low) / low * 100.0
    if bounce < float(dip.get("bounce_pct", 0.1)):
        return None

    return Alert(
        asset=asset,
        label=cfg.get("label", asset.upper()),
        setup="dip",
        setup_display=SETUP_DISPLAY["dip"],
        ticker=snap.ticker,
        direction="YES",
        target_price=snap.target_price,
        ask=snap.yes_ask,
        max_entry=max_entry,
        take_profit=None,
        minutes_left=minutes_left,
        window_close_time=snap.close_time,
        details={
            "price": price,
            "distance_to_target_pct": (price - snap.target_price) / snap.target_price * 100.0,
            "bounce_pct": bounce,
            "bounce_lookback_s": lookback,
        },
    )


def setup_momentum(asset: str, cfg: Dict[str, Any], price: float, snap: MarketSnapshot,
                   history: PriceHistory, odds_history: OddsHistory, now: float) -> Optional[Alert]:
    """Setup B: trade a move that the contract has not priced in yet."""
    params = cfg.get("params", {})
    mom = params.get("momentum", {})

    minutes_left = snap.minutes_left
    if minutes_left is None:
        return None
    if not (float(mom.get("min_minutes_left", 5)) <= minutes_left <= float(mom.get("max_minutes_left", 12))):
        return None

    lookback = float(mom.get("lookback_s", 45))
    move = history.change_pct(asset, lookback, now)
    if move is None:
        return None
    threshold = float(mom.get("move_pct", 0.08))
    if abs(move) < threshold:
        return None

    odds_move = odds_history.odds_move_cents(snap, lookback)
    if odds_move is None:
        # No odds history yet (first tick of a new contract) -> do not alert.
        return None
    if abs(odds_move) >= float(mom.get("odds_move_max_cents", 5)):
        return None

    direction = "YES" if move > 0 else "NO"
    entry = snap.ask_for(direction)
    if entry is None:
        return None

    tp_cents = int(mom.get("take_profit_cents", 12))
    take_profit = min(entry + tp_cents, 99)

    return Alert(
        asset=asset,
        label=cfg.get("label", asset.upper()),
        setup="momentum",
        setup_display=SETUP_DISPLAY["momentum"],
        ticker=snap.ticker,
        direction=direction,
        target_price=snap.target_price,
        ask=entry,
        max_entry=entry,
        take_profit=take_profit,
        minutes_left=minutes_left,
        window_close_time=snap.close_time,
        details={
            "price": price,
            "move_pct": move,
            "move_lookback_s": lookback,
            "odds_move_cents": odds_move,
        },
    )


def setup_fade(asset: str, cfg: Dict[str, Any], price: float, snap: MarketSnapshot,
               now: float) -> Optional[Alert]:
    """Setup C: fade an overreaction, buy the cheap side."""
    params = cfg.get("params", {})
    fade = params.get("fade", {})
    max_entry = int(params.get("max_entry_cents", 15))

    if snap.target_price is None or snap.target_price <= 0:
        return None
    minutes_left = snap.minutes_left
    if minutes_left is None or minutes_left < float(fade.get("min_minutes_left", 10)):
        return None
    if snap.yes_ask is None:
        return None

    distance_pct = (price - snap.target_price) / snap.target_price * 100.0
    if abs(distance_pct) < float(fade.get("spike_pct", 0.15)):
        return None

    extreme_yes = float(fade.get("extreme_yes_cents", 85))
    extreme_no = float(fade.get("extreme_no_cents", 15))

    direction = None
    if snap.yes_ask >= extreme_yes:
        direction = "NO"          # market says YES is certain -> buy the cheap NO
    elif snap.yes_ask <= extreme_no:
        direction = "YES"         # market says NO is certain -> buy the cheap YES
    if direction is None:
        return None

    entry = snap.ask_for(direction)
    if entry is None or entry > max_entry:
        return None

    return Alert(
        asset=asset,
        label=cfg.get("label", asset.upper()),
        setup="fade",
        setup_display=SETUP_DISPLAY["fade"],
        ticker=snap.ticker,
        direction=direction,
        target_price=snap.target_price,
        ask=entry,
        max_entry=max_entry,
        take_profit=None,
        minutes_left=minutes_left,
        window_close_time=snap.close_time,
        details={
            "price": price,
            "distance_to_target_pct": distance_pct,
            "yes_ask": snap.yes_ask,
        },
    )


def evaluate(asset: str, cfg: Dict[str, Any], price: float, snap: MarketSnapshot,
             history: PriceHistory, odds_history: OddsHistory, now: float) -> List[Alert]:
    """Run every enabled setup for one asset and return the alerts that fired."""
    alerts: List[Alert] = []
    setups_cfg = cfg.get("setups", {})

    if setups_cfg.get("dip", {}).get("enabled", False):
        alert = setup_dip(asset, cfg, price, snap, history, now)
        if alert:
            alerts.append(alert)

    if setups_cfg.get("momentum", {}).get("enabled", False):
        alert = setup_momentum(asset, cfg, price, snap, history, odds_history, now)
        if alert:
            alerts.append(alert)

    if setups_cfg.get("fade", {}).get("enabled", False):
        alert = setup_fade(asset, cfg, price, snap, now)
        if alert:
            alerts.append(alert)

    return alerts
