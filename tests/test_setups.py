"""Unit tests for the three alert setups.

The setup evaluators return ``(alert, reason)`` - the reason explains which
condition was not met, and it is what the watch summary prints.
"""

from __future__ import annotations

import unittest

from kalshi_alerts.history import OddsHistory, PriceHistory
from kalshi_alerts.models import MarketSnapshot, PriceTick
from kalshi_alerts.setups import (evaluate, evaluate_with_reasons, setup_dip,
                                  setup_fade, setup_momentum)

NOW = 1_700_000_000.0


def cfg(**overrides):
    """A minimal per-asset config with every setup enabled."""
    base = {
        "label": "GOLD 15M",
        "params": {
            "max_entry_cents": 15,
            "dip": {"min_minutes_left": 4, "max_minutes_left": 8,
                    "bounce_pct": 0.1, "bounce_lookback_s": 60},
            "momentum": {"move_pct": 0.08, "lookback_s": 45, "odds_move_max_cents": 5,
                         "min_minutes_left": 5, "max_minutes_left": 12,
                         "take_profit_cents": 12},
            "fade": {"min_minutes_left": 10, "spike_pct": 0.15,
                     "extreme_yes_cents": 85, "extreme_no_cents": 15},
        },
        "setups": {"dip": {"enabled": True}, "momentum": {"enabled": True},
                   "fade": {"enabled": True}},
    }
    base["params"].update(overrides)
    return base


def snapshot(minutes_left=6.0, yes_ask=12, no_ask=88, target=3700.0,
             ticker="KXGOLD15M-26NOV091115-15"):
    return MarketSnapshot(
        ticker=ticker,
        series_ticker="KXGOLD15M",
        target_price=target,
        yes_bid=max(0, (yes_ask or 0) - 1),
        yes_ask=yes_ask,
        no_bid=max(0, (no_ask or 0) - 1),
        no_ask=no_ask,
        open_time=NOW - (15 - minutes_left) * 60,
        close_time=NOW + minutes_left * 60,
        ts=NOW,
    )


def price_history(points, asset="gold"):
    history = PriceHistory()
    for offset, price in points:
        history.add(PriceTick(asset=asset, price=price, ts=NOW - offset))
    return history


class DipReversalTests(unittest.TestCase):
    def test_fires_when_price_below_target_and_cheap(self):
        # Price fell to 3690 and bounced 0.2% in the last 60 seconds.
        history = price_history([(120, 3695.0), (60, 3690.0), (0, 3698.0)])
        alert, reason = setup_dip("gold", cfg(), 3698.0, snapshot(), history, NOW)
        self.assertIsNotNone(alert)
        self.assertEqual(alert.direction, "YES")
        self.assertEqual(alert.ask, 12)
        self.assertEqual(alert.max_entry, 15)
        self.assertIsNone(alert.take_profit)
        self.assertIn("FIRED", reason)

    def test_no_fire_when_price_above_target(self):
        history = price_history([(60, 3700.0), (0, 3705.0)])
        alert, reason = setup_dip("gold", cfg(), 3705.0, snapshot(), history, NOW)
        self.assertIsNone(alert)
        self.assertIn("not below the target", reason)

    def test_no_fire_when_ask_too_high(self):
        history = price_history([(60, 3690.0), (0, 3698.0)])
        snap = snapshot(yes_ask=20, no_ask=80)
        alert, reason = setup_dip("gold", cfg(), 3698.0, snap, history, NOW)
        self.assertIsNone(alert)
        self.assertIn("YES ask 20c > 15c", reason)

    def test_no_fire_outside_the_time_window(self):
        history = price_history([(60, 3690.0), (0, 3698.0)])
        alert, reason = setup_dip("gold", cfg(), 3698.0, snapshot(minutes_left=2),
                                  history, NOW)
        self.assertIsNone(alert)
        self.assertIn("min left", reason)

    def test_no_fire_without_a_bounce(self):
        history = price_history([(60, 3698.0), (0, 3698.0)])
        alert, reason = setup_dip("gold", cfg(), 3698.0, snapshot(), history, NOW)
        self.assertIsNone(alert)
        self.assertIn("bounce", reason)


class MomentumTests(unittest.TestCase):
    @staticmethod
    def _case(first, last, minutes_left=8.0):
        """A snapshot whose live odds match the end of the odds history."""
        snap = snapshot(minutes_left=minutes_left)
        snap.yes_bid, snap.yes_ask = last
        snap.no_bid, snap.no_ask = 100 - last[1], 100 - last[0]
        snap.ts = NOW

        odds = OddsHistory()
        for offset, (bid, ask) in ((45, first), (0, last)):
            past = MarketSnapshot(
                ticker=snap.ticker, series_ticker=snap.series_ticker,
                target_price=snap.target_price,
                yes_bid=bid, yes_ask=ask,
                no_bid=100 - ask, no_ask=100 - bid,
                close_time=snap.close_time, ts=NOW - offset,
            )
            odds.add(past)
        return snap, odds

    def test_fires_on_a_move_the_market_has_not_priced(self):
        # Price up ~0.2% over 45s, odds only moved 1 cent.
        history = price_history([(45, 3690.0), (0, 3698.0)])
        snap, odds = self._case((49, 51), (50, 52))
        alert, reason = setup_momentum("gold", cfg(), 3698.0, snap, history, odds, NOW)
        self.assertIsNotNone(alert)
        self.assertEqual(alert.direction, "YES")
        self.assertEqual(alert.ask, 52)
        self.assertEqual(alert.take_profit, 64)
        self.assertIn("FIRED", reason)

    def test_no_fire_when_the_odds_already_moved(self):
        history = price_history([(45, 3690.0), (0, 3698.0)])
        snap, odds = self._case((40, 42), (50, 52))
        alert, reason = setup_momentum("gold", cfg(), 3698.0, snap, history, odds, NOW)
        self.assertIsNone(alert)
        self.assertIn("odds already moved", reason)

    def test_no_fire_outside_the_time_window(self):
        history = price_history([(45, 3690.0), (0, 3698.0)])
        snap, odds = self._case((49, 51), (50, 52), minutes_left=3)
        alert, reason = setup_momentum("gold", cfg(), 3698.0, snap, history, odds, NOW)
        self.assertIsNone(alert)
        self.assertIn("min left", reason)

    def test_short_direction(self):
        history = price_history([(45, 3700.0), (0, 3690.0)])
        snap, odds = self._case((49, 51), (48, 50))
        alert, reason = setup_momentum("gold", cfg(), 3690.0, snap, history, odds, NOW)
        self.assertIsNotNone(alert)
        self.assertEqual(alert.direction, "NO")
        # The NO ask mirrors the YES bid (100 - 48 = 52).
        self.assertEqual(alert.ask, 52)


class FadeTests(unittest.TestCase):
    def test_fades_an_overpriced_yes(self):
        # Price is 0.3% above the target and YES costs 90c -> buy the cheap NO.
        snap = snapshot(minutes_left=12, yes_ask=90, no_ask=12)
        alert, reason = setup_fade("gold", cfg(), 3711.0, snap, NOW)
        self.assertIsNotNone(alert)
        self.assertEqual(alert.direction, "NO")
        self.assertEqual(alert.ask, 12)
        self.assertIn("FIRED", reason)

    def test_fades_an_overpriced_no(self):
        snap = snapshot(minutes_left=12, yes_ask=10, no_ask=90)
        alert, reason = setup_fade("gold", cfg(), 3689.0, snap, NOW)
        self.assertIsNotNone(alert)
        self.assertEqual(alert.direction, "YES")

    def test_no_fire_when_the_cheap_side_is_too_expensive(self):
        snap = snapshot(minutes_left=12, yes_ask=80, no_ask=20)
        alert, reason = setup_fade("gold", cfg(), 3711.0, snap, NOW)
        self.assertIsNone(alert)
        self.assertTrue(reason)

    def test_no_fire_late_in_the_window(self):
        snap = snapshot(minutes_left=6, yes_ask=90, no_ask=12)
        alert, reason = setup_fade("gold", cfg(), 3711.0, snap, NOW)
        self.assertIsNone(alert)
        self.assertIn("min left", reason)


class EvaluateTests(unittest.TestCase):
    def test_disabled_setups_do_not_fire(self):
        config = cfg()
        config["setups"]["dip"] = {"enabled": False}
        history = price_history([(60, 3690.0), (0, 3698.0)])
        self.assertEqual(evaluate("gold", config, 3698.0, snapshot(), history,
                                  OddsHistory(), NOW), [])

    def test_reasons_are_returned_per_setup(self):
        """Every enabled setup reports why it did (or did not) fire."""
        history = price_history([(60, 3690.0), (0, 3698.0)])
        snap = snapshot(minutes_left=12, yes_ask=90, no_ask=12)
        alerts, reasons = evaluate_with_reasons("gold", cfg(), 3711.0, snap, history,
                                                OddsHistory(), NOW)
        self.assertEqual(set(reasons), {"dip", "momentum", "fade"})
        for setup, reason in reasons.items():
            self.assertIsInstance(reason, str)
            self.assertTrue(reason)
        # The fade setup fires here (price is above the spike threshold, YES 90c).
        self.assertTrue(any(a.setup == "fade" for a in alerts))
        self.assertIn("FIRED", reasons["fade"])


if __name__ == "__main__":
    unittest.main()
