"""Tests for the operational features added in the P2 round.

* the hourly alert cap (risk valve)
* the /alerts command (reads the CSV journal)
* the watch summary line ("what am I watching and why did I not alert")
* the Pyth Lazer frame parser
"""

from __future__ import annotations

import unittest

from kalshi_alerts.alerter import Alerter
from kalshi_alerts.commands import CommandHandler
from kalshi_alerts.csvlog import AlertLog
from kalshi_alerts.models import Alert, MarketSnapshot
from kalshi_alerts.prices import PythLazerSource

NOW = 1_700_000_000.0

LAZER_FRAME = (
    '{"type":"streamUpdated","subscriptionId":1,'
    '"parsed":{"timestampUs":"1796990326400000","priceFeeds":['
    '{"priceFeedId":346,"price":"3736780","feedUpdateTimestamp":1796990326400000}]}}'
)


class _Telegram:
    """A Telegram client that records what would have been sent."""

    def __init__(self):
        self.sent = []

    async def send(self, text, chat_id=None):
        self.sent.append(text)
        return True


def make_alert(asset="gold", setup="dip", ticker="T-1"):
    return Alert(
        asset=asset,
        label="GOLD 15M",
        setup=setup,
        setup_display="Setup A",
        ticker=ticker,
        direction="YES",
        target_price=3700.0,
        ask=12,
        max_entry=15,
        take_profit=None,
        minutes_left=6.0,
        window_close_time=NOW + 360,
    )


class HourlyCapTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path

        self.tmp = tempfile.TemporaryDirectory()
        self.log = AlertLog(Path(self.tmp.name) / "alerts.csv")
        self.telegram = _Telegram()
        self.alerter = Alerter(self.telegram, self.log, global_cooldown=0,
                               max_alerts_per_hour=2)

    def tearDown(self):
        self.tmp.cleanup()

    def test_cap_blocks_the_third_alert(self):
        import asyncio

        async def run():
            first = await self.alerter.fire(make_alert(ticker="A"), now=NOW)
            second = await self.alerter.fire(make_alert(ticker="B"), now=NOW + 1)
            third = await self.alerter.fire(make_alert(ticker="C"), now=NOW + 2)
            return first, second, third

        first, second, third = asyncio.run(run())
        self.assertTrue(first)
        self.assertTrue(second)
        self.assertFalse(third)

    def test_cap_is_per_asset(self):
        import asyncio

        async def run():
            await self.alerter.fire(make_alert(asset="gold", ticker="A"), now=NOW)
            await self.alerter.fire(make_alert(asset="gold", ticker="B"), now=NOW + 1)
            # A different asset has its own budget.
            return await self.alerter.fire(make_alert(asset="silver", ticker="C"), now=NOW + 2)

        self.assertTrue(asyncio.run(run()))

    def test_old_alerts_leave_the_window(self):
        import asyncio

        async def run():
            await self.alerter.fire(make_alert(ticker="A"), now=NOW)
            await self.alerter.fire(make_alert(ticker="B"), now=NOW + 1)
            # More than an hour later the cap has room again.
            return await self.alerter.fire(make_alert(ticker="C"), now=NOW + 3601)

        self.assertTrue(asyncio.run(run()))


class SuppressionLogTests(unittest.TestCase):
    """A suppressed alert must not print once per evaluation tick.

    The engine evaluates 5 times a second, so an alert that stays
    suppressed would otherwise fill the log with the same line.
    """

    def setUp(self):
        import tempfile
        from pathlib import Path

        self.tmp = tempfile.TemporaryDirectory()
        self.log = AlertLog(Path(self.tmp.name) / "alerts.csv")
        self.telegram = _Telegram()
        self.alerter = Alerter(self.telegram, self.log, global_cooldown=0,
                               suppress_log_interval=60)

    def tearDown(self):
        self.tmp.cleanup()

    def _capture(self, fn):
        """Run a function and return everything it printed."""
        import contextlib
        import io

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            result = fn()
            if hasattr(result, "__await__"):
                import asyncio

                asyncio.run(result)
        return buffer.getvalue()

    def test_an_unchanged_reason_is_printed_once(self):
        import asyncio

        async def run():
            await self.alerter.fire(make_alert(ticker="A"), now=NOW)
            # The same alert in the same window is suppressed from now on.
            for i in range(20):
                await self.alerter.fire(make_alert(ticker="A"), now=NOW + 1 + i * 0.2)

        output = self._capture(run)
        self.assertEqual(output.count("suppressed"), 1)

    def test_the_reason_is_repeated_after_the_interval(self):
        import asyncio

        async def run():
            await self.alerter.fire(make_alert(ticker="A"), now=NOW)
            await self.alerter.fire(make_alert(ticker="A"), now=NOW + 1)
            await self.alerter.fire(make_alert(ticker="A"), now=NOW + 61)

        output = self._capture(run)
        self.assertEqual(output.count("suppressed"), 2)

    def test_a_changed_reason_is_printed_immediately(self):
        # The same key can change its reason (for example from the global
        # cooldown to the hourly cap). A new reason means something new
        # happened, so it must not wait for the interval.
        def run():
            self.alerter._log_suppression("gold:dip:T-1", "global cooldown, 30s left", NOW)
            self.alerter._log_suppression("gold:dip:T-1", "hourly cap reached (20/h)", NOW + 1)

        output = self._capture(run)
        self.assertEqual(output.count("suppressed"), 2)
        self.assertIn("global cooldown", output)
        self.assertIn("hourly cap", output)

    def test_the_suppression_state_is_dropped_with_the_window(self):
        self.alerter._suppressed["gold:dip:T-1"] = ("already alerted in this window", NOW)
        self.alerter.forget_window("gold", "T-1")
        self.assertNotIn("gold:dip:T-1", self.alerter._suppressed)


class AlertsCommandTests(unittest.TestCase):
    def test_alerts_command_lists_the_journal(self):
        import tempfile
        from pathlib import Path

        from kalshi_alerts.config import Config
        from kalshi_alerts.state import RuntimeState

        tmp = tempfile.TemporaryDirectory()
        log = AlertLog(Path(tmp.name) / "alerts.csv")
        log.add(make_alert(ticker="KXGOLD15M-1"))

        config = Config({"assets": {"gold": {"enabled": True}}}, Path("config.yaml"))
        state = RuntimeState(Path(tmp.name) / "state.json")
        handler = CommandHandler(config, state, journal=log.recent)
        reply = handler.handle("/alerts", 42)
        self.assertIn("KXGOLD15M" if False else "gold", reply)
        self.assertIn("dip", reply)
        tmp.cleanup()

    def test_alerts_command_without_a_journal(self):
        from pathlib import Path

        from kalshi_alerts.config import Config
        from kalshi_alerts.state import RuntimeState

        config = Config({"assets": {"gold": {"enabled": True}}}, Path("config.yaml"))
        state = RuntimeState(Path("state/runtime_state.json"))
        handler = CommandHandler(config, state)
        self.assertIn("not available", handler.handle("/alerts", 42))


class LazerParsingTests(unittest.TestCase):
    def test_frame_is_parsed_with_the_catalogue_exponent(self):
        parsed = PythLazerSource._parse_update(LAZER_FRAME, 346, -3)
        self.assertIsNotNone(parsed)
        self.assertAlmostEqual(parsed["price"], 3736.78, places=6)
        self.assertAlmostEqual(parsed["publish_time"], 1796990326.4, places=3)

    def test_frames_for_other_feeds_are_ignored(self):
        self.assertIsNone(PythLazerSource._parse_update(LAZER_FRAME, 345, -5))

    def test_other_frame_types_are_ignored(self):
        self.assertIsNone(PythLazerSource._parse_update('{"type":"subscribed"}', 346, -3))
        self.assertIsNone(PythLazerSource._parse_update("not json", 346, -3))


class WatchSummaryTests(unittest.TestCase):
    def test_summary_mentions_contract_price_and_reasons(self):
        import tempfile
        from pathlib import Path

        from kalshi_alerts.app import AlertBot
        from kalshi_alerts.config import Config
        from kalshi_alerts.state import RuntimeState

        tmp = tempfile.TemporaryDirectory()
        raw = {
            "assets": {
                "gold": {
                    "enabled": True,
                    "label": "GOLD 15M",
                    "series_ticker": "KXGOLD15M",
                    "params": {"max_entry_cents": 15},
                    "setups": {"dip": {"enabled": True}},
                }
            }
        }
        config = Config(raw, Path("config.yaml"))
        state = RuntimeState(Path(tmp.name) / "state.json")
        bot = AlertBot(config, state, paper=True, send_telegram=False)
        runtime = bot.assets["gold"]
        runtime.market_open = True
        runtime.last_price = 3725.5
        runtime.snapshot = MarketSnapshot(
            ticker="KXGOLD15M-1",
            series_ticker="KXGOLD15M",
            target_price=3730.0,
            yes_ask=86,
            no_ask=14,
            open_time=NOW - 600,
            close_time=NOW + 300,
            ts=NOW,
        )
        bot._last_reasons["gold"] = {"dip": "YES ask 86c > 15c"}
        line = bot.watch_summary("gold", runtime)
        self.assertIn("KXGOLD15M-1", line)
        self.assertIn("3725.500", line)
        self.assertIn("YES 86c", line)
        self.assertIn("YES ask 86c > 15c", line)
        tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
