"""Offline regression tests for the price sources.

The Hermes payload fixture below is a verbatim (shape-preserving) copy of a
real ``GET /v2/updates/price/latest`` response captured against the Pyth
Hermes API with a valid key, so the parser cannot silently drift again.
"""

import os
import unittest

from kalshi_alerts.prices import PythSource, PythWebSocketSource, build_source

GOLD_FEED = "765d2ba906dbc32ca17cc11f5310a89e9ee1f6420508c63861f2f8ba4ee34bb2"
SILVER_FEED = "f2fb02c32b055c805e7238d628e5e9dadef274376114eb1f012337cabe93871e"

HERMES_PAYLOAD = {
    "binary": {"encoding": "Base58", "data": "..."},
    "parsed": [
        {
            "id": GOLD_FEED,
            "price": {
                "price": "3715912",
                "expo": -3,
                "conf": "534",
                "publish_time": 1796979214,
            },
            "metadata": {"slot": 123456, "proof_available_time": 1796979215},
            "ema_price": {"price": "3716000", "expo": -3},
        },
        {
            "id": SILVER_FEED,
            "price": {
                "price": "4357237",
                "expo": -5,
                "conf": "881",
                "publish_time": 1796979214,
            },
            "metadata": {"slot": 123456, "proof_available_time": 1796979215},
            "ema_price": {"price": "4357000", "expo": -5},
        },
    ],
}


class TestPythParsing(unittest.TestCase):
    def test_parses_gold_entry_by_feed_id(self):
        source = PythSource("gold", {"pyth_feed_id": GOLD_FEED})
        self.assertAlmostEqual(source._parse(HERMES_PAYLOAD), 3715.912, places=6)

    def test_parses_silver_entry_by_feed_id(self):
        source = PythSource("silver", {"pyth_feed_id": SILVER_FEED})
        self.assertAlmostEqual(source._parse(HERMES_PAYLOAD), 43.57237, places=6)

    def test_picks_the_right_entry_from_a_multi_feed_response(self):
        """Silver must not read the gold entry even though gold comes first."""
        source = PythSource("silver", {"pyth_feed_id": SILVER_FEED})
        value = source._parse(HERMES_PAYLOAD)
        self.assertLess(value, 100.0)  # not the gold price
        self.assertAlmostEqual(value, 43.57237, places=6)

    def test_records_publish_time_and_confidence(self):
        source = PythSource("gold", {"pyth_feed_id": GOLD_FEED})
        source._parse(HERMES_PAYLOAD)
        self.assertEqual(source.last_publish_time, 1796979214)
        self.assertIsNotNone(source.last_confidence)
        self.assertLess(source.last_confidence, 0.001)

    def test_unusable_payloads_return_none(self):
        source = PythSource("gold", {"pyth_feed_id": GOLD_FEED})
        self.assertIsNone(source._parse({}))
        self.assertIsNone(source._parse(None))
        self.assertIsNone(source._parse({"parsed": []}))
        self.assertIsNone(source._parse({"parsed": [{"id": "x", "price": {}}]}))


class TestWebSocketUpdates(unittest.TestCase):
    """The fixture below is a verbatim ``price_update`` frame captured live."""

    FRAME = (
        '{"type":"price_update","price_feed":{'
        '"id":"765d2ba906dbc32ca17cc11f5310a89e9ee1f6420508c63861f2f8ba4ee34bb2",'
        '"price":{"conf":"251","expo":-3,"price":"3730951","publish_time":1796983802},'
        '"ema_price":{"conf":"191","expo":-3,"price":"3719649","publish_time":1796983802}}}'
    )

    def test_parses_a_price_update_frame(self):
        parsed = PythWebSocketSource._parse_update(self.FRAME, GOLD_FEED)
        self.assertIsNotNone(parsed)
        self.assertAlmostEqual(parsed["price"], 3730.951, places=6)
        self.assertEqual(parsed["publish_time"], 1796983802)
        self.assertAlmostEqual(parsed["confidence"], 0.251, places=6)

    def test_ignores_frames_for_another_feed(self):
        self.assertIsNone(PythWebSocketSource._parse_update(self.FRAME, SILVER_FEED))

    def test_ignores_non_update_frames(self):
        self.assertIsNone(
            PythWebSocketSource._parse_update('{"type":"response","status":"success"}', GOLD_FEED)
        )
        self.assertIsNone(PythWebSocketSource._parse_update("not json", GOLD_FEED))


class TestClockSkewCompensation(unittest.TestCase):
    """A fast local clock must not look like a permanently stale feed."""

    def test_offset_is_learned_from_the_smallest_observation(self):
        source = PythSource("gold", {"pyth_feed_id": GOLD_FEED})
        now = 1000.0
        # Local clock runs 3.86 s ahead of the publisher.
        source.note_publish(now - 3.86, now=now)
        source.note_publish(now - 4.50, now=now + 1)
        source.note_publish(now - 3.90, now=now + 2)
        self.assertAlmostEqual(source._clock_offset, 3.86, places=6)

    def test_offset_uses_a_sliding_window(self):
        """A stale first sample must not inflate the estimate forever."""
        source = PythSource("gold", {"pyth_feed_id": GOLD_FEED})
        now = 1000.0
        source.note_publish(now - 30.0, now=now)       # stale sample
        source.note_publish(now - 3.86, now=now)       # fresh sample
        self.assertAlmostEqual(source._clock_offset, 3.86, places=6)

    def test_absurd_offsets_are_ignored(self):
        source = PythSource("gold", {"pyth_feed_id": GOLD_FEED})
        now = 1000.0
        source.note_publish(now - 3600.0, now=now)
        self.assertIsNone(source._clock_offset)

    def test_reset_forgets_the_estimate(self):
        source = PythSource("gold", {"pyth_feed_id": GOLD_FEED})
        now = 1000.0
        source.note_publish(now - 3.86, now=now)
        source.reset_clock_offset()
        self.assertIsNone(source._clock_offset)

    def test_age_ignores_the_clock_offset(self):
        source = PythSource("gold", {"pyth_feed_id": GOLD_FEED})
        now = 1000.0
        source.note_publish(now - 3.86, now=now)
        # 10 s later the same price is still only 10 s old, not 13.9 s.
        age = source.price_age(now - 3.86, now=now + 10)
        self.assertAlmostEqual(age, 10.0, places=6)

    def test_a_stopped_feed_still_looks_stale(self):
        source = PythSource("gold", {"pyth_feed_id": GOLD_FEED})
        now = 1000.0
        source.note_publish(now - 3.86, now=now)
        age = source.price_age(now - 3.86, now=now + 120)
        self.assertGreater(age, 45)

    def test_age_is_none_without_a_publish_time(self):
        source = PythSource("gold", {"pyth_feed_id": GOLD_FEED})
        self.assertIsNone(source.price_age(None))
        self.assertIsNone(source.price_age(0))


class TestSourceSelection(unittest.TestCase):
    def setUp(self):
        self._saved = os.environ.pop("PYTH_API_KEY", None)

    def tearDown(self):
        os.environ.pop("PYTH_API_KEY", None)
        if self._saved is not None:
            os.environ["PYTH_API_KEY"] = self._saved

    def test_falls_back_to_keyless_source_without_a_key(self):
        source = build_source("gold", {"price_source": "pyth", "pyth_feed_id": GOLD_FEED})
        self.assertEqual(source.name, "goldapi")

    def test_websocket_source_also_falls_back_without_a_key(self):
        source = build_source("gold", {"price_source": "pyth_ws", "pyth_feed_id": GOLD_FEED})
        self.assertEqual(source.name, "goldapi")

    def test_uses_pyth_when_a_key_is_configured(self):
        os.environ["PYTH_API_KEY"] = "pyth_example_key"
        source = build_source("gold", {"price_source": "pyth", "pyth_feed_id": GOLD_FEED})
        self.assertEqual(source.name, "pyth")
        self.assertEqual(source.feed_id, GOLD_FEED)

    def test_uses_pyth_websocket_when_a_key_is_configured(self):
        os.environ["PYTH_API_KEY"] = "pyth_example_key"
        source = build_source("gold", {"price_source": "pyth_ws", "pyth_feed_id": GOLD_FEED})
        self.assertEqual(source.name, "pyth_ws")
        self.assertEqual(source.feed_id, GOLD_FEED)


if __name__ == "__main__":
    unittest.main()
