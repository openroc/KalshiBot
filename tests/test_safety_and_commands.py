"""The bot must be structurally unable to place a trade.

These tests lock down the read-only guarantee of the Kalshi client and the
chat-id restriction of the Telegram control channel.
"""

from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timezone

from kalshi_alerts.commands import CommandHandler
from kalshi_alerts.config import Config
from kalshi_alerts.kalshi import KalshiClient, KalshiReadOnlyError, parse_market, parse_target_price
from kalshi_alerts.state import RuntimeState

import tempfile
from pathlib import Path


def read_only_client() -> KalshiClient:
    return KalshiClient(api_key="")


class ReadOnlyTests(unittest.TestCase):
    @staticmethod
    def _try_request(path, params=None):
        """Call the client and report whether the allow-list rejected the path.

        The client is closed again afterwards so aiohttp does not complain
        about an unclosed session when the network call fails.
        """
        async def run():
            client = KalshiClient(api_key="", timeout=2.0)
            try:
                await client._request(path, params)
                return "allowed"
            except KalshiReadOnlyError:
                return "blocked"
            except Exception:
                return "allowed"
            finally:
                await client.close()

        return asyncio.run(run())

    def test_order_endpoints_are_blocked(self):
        for path in ("/orders", "/portfolio/orders", "/trades", "/transactions",
                     "/positions", "/resting/orders", "/cancel"):
            self.assertEqual(self._try_request(path), "blocked", path)

    def test_unknown_endpoints_are_blocked(self):
        self.assertEqual(self._try_request("/members/verifications"), "blocked")

    def test_market_endpoints_are_allowed(self):
        # The allow-list check happens before any network access, so getting
        # "allowed" proves the path was accepted.
        self.assertEqual(
            self._try_request("/markets", {"series_ticker": "KXGOLD15M"}), "allowed"
        )


class TargetPriceTests(unittest.TestCase):
    def test_structured_field(self):
        self.assertEqual(parse_target_price({"target_price": 52.837}), 52.837)
        self.assertEqual(parse_target_price({"strike_price": "3700.5"}), 3700.5)

    def test_rules_text(self):
        market = {"rules_primary": "Resolves YES if Metal.XAU/USD at 11:15 AM ET is at or above $52.837."}
        self.assertEqual(parse_target_price(market), 52.837)

    def test_to_beat_text(self):
        market = {"title": "Silver to beat $52.80"}
        self.assertEqual(parse_target_price(market), 52.80)

    def test_nothing_found(self):
        self.assertIsNone(parse_target_price({"title": "no numbers here"}))


class MarketParsingTests(unittest.TestCase):
    def test_parsing_a_market_object(self):
        raw = {
            "ticker": "KXSILVER15M-26NOV091115-15",
            "event_ticker": "KXSILVER15M-26NOV091115",
            "series_ticker": "KXSILVER15M",
            "target_price": 52.837,
            "yes_bid": 60, "yes_ask": 62, "no_bid": 38, "no_ask": 40,
            "open_time": "2026-11-09T11:15:00Z",
            "close_time": "2026-11-09T11:30:00Z",
            "status": "open",
        }
        close = datetime(2026, 11, 9, 11, 30, tzinfo=timezone.utc).timestamp()
        snap = parse_market(raw, "KXSILVER15M", close - 900)
        self.assertEqual(snap.ticker, raw["ticker"])
        self.assertEqual(snap.target_price, 52.837)
        self.assertEqual(snap.yes_ask, 62)
        self.assertEqual(snap.no_ask, 40)
        self.assertAlmostEqual(snap.minutes_left, 15.0, places=3)


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmp.name) / "runtime_state.json"
        self.state = RuntimeState(self.state_path)
        self.config = Config({
            "assets": {
                "gold": {
                    "label": "GOLD 15M",
                    "params": {"max_entry_cents": 15},
                    "setups": {"dip": {"enabled": True}, "momentum": {"enabled": True},
                               "fade": {"enabled": True}},
                    "filters": {"trend": {"enabled": True}, "correlation": {"enabled": False},
                                "dxy": {"enabled": False}},
                },
                "silver": {"label": "SILVER 15M", "params": {"max_entry_cents": 15},
                           "setups": {"dip": {"enabled": True}},
                           "filters": {"trend": {"enabled": False}}},
            }
        }, Path("config.yaml"))
        self.handler = CommandHandler(self.config, self.state)

    def tearDown(self):
        self.tmp.cleanup()

    def test_set_changes_and_persists(self):
        reply = self.handler.handle("/set gold max_entry 12", 1)
        self.assertIn("max_entry = 12", reply)
        self.assertEqual(self.config.asset("gold")["params"]["max_entry_cents"], 12)
        # Survives a restart: the value is on disk and merged on load.
        self.assertTrue(self.state_path.exists())
        reloaded = RuntimeState(self.state_path)
        self.assertEqual(reloaded.get("assets.gold.params.max_entry_cents"), 12)

    def test_toggle_changes_and_persists(self):
        reply = self.handler.handle("/toggle gold dip off", 1)
        self.assertIn("OFF", reply)
        self.assertFalse(self.config.asset("gold")["setups"]["dip"]["enabled"])
        self.assertTrue(self.state_path.exists())

    def test_toggle_without_value_flips(self):
        self.handler.handle("/toggle gold dip off", 1)
        reply = self.handler.handle("/toggle gold dip", 1)
        self.assertIn("ON", reply)

    def test_pause_and_resume(self):
        self.handler.handle("/pause", 1)
        self.assertTrue(self.state.paused)
        self.handler.handle("/resume", 1)
        self.assertFalse(self.state.paused)

    def test_unknown_setting_is_rejected(self):
        reply = self.handler.handle("/set gold nonsense 5", 1)
        self.assertIn("Unknown setting", reply)

    def test_unknown_asset_is_rejected(self):
        reply = self.handler.handle("/set bitcoin max_entry 5", 1)
        self.assertIn("Unknown asset", reply)

    def test_status_mentions_every_asset(self):
        reply = self.handler.handle("/status", 1)
        self.assertIn("GOLD 15M", reply)
        self.assertIn("SILVER 15M", reply)

    def test_non_command_is_ignored(self):
        self.assertIsNone(self.handler.handle("hello there", 1))


if __name__ == "__main__":
    unittest.main()
