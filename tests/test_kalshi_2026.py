"""Tests for the 2026 Kalshi payload, the order book and the request signer.

The market fixture below is the shape the current API returns: ISO-8601
timestamps, dollar-string prices, ``floor_strike`` as the target, ``volume_fp``
as the volume and no ``series_ticker`` in the market object.
"""

from __future__ import annotations

import unittest

from kalshi_alerts.kalshi import (KalshiReadOnlyError, OrderBook, parse_market,
                                   parse_target_price, quote_cents, to_cents,
                                   normalize_proxy)

NEW_PAYLOAD = {
    "ticker": "KXSILVER15M-26DEC110645-45",
    "event_ticker": "KXSILVER15M-26DEC110645",
    "title": "Silver 15 minute",
    "yes_sub_title": "Target Price: $44.122",
    "no_sub_title": "Target Price: $44.122",
    "floor_strike": 44.122,
    "open_time": "2026-12-11T19:30:00Z",
    "close_time": "2026-12-11T19:45:00Z",
    "yes_bid_dollars": "0.8500",
    "yes_ask_dollars": "0.8600",
    "no_bid_dollars": "0.1300",
    "no_ask_dollars": "0.1400",
    "last_price_dollars": "0.8550",
    "volume_fp": "1284.0",
    "status": "active",
}

OLD_PAYLOAD = {
    "ticker": "KXGOLD15M-26NOV091115-15",
    "series_ticker": "KXGOLD15M",
    "target_price": 3721.66,
    "open_time": 1_700_000_000,
    "close_time": 1_700_000_900,
    "yes_bid": 74,
    "yes_ask": 76,
    "no_bid": 24,
    "no_ask": 26,
    "volume": 42,
}


class QuoteNormalisationTests(unittest.TestCase):
    def test_dollar_strings_become_cents(self):
        self.assertEqual(to_cents("0.5600"), 56)
        self.assertEqual(to_cents(0.56), 56)
        self.assertEqual(to_cents("56"), 56)
        self.assertEqual(to_cents(56), 56)

    def test_zero_means_no_quote_not_free(self):
        """A 0.0000 quote means "no market here" - it must not look like 0c."""
        self.assertEqual(to_cents("0.0000"), 0)
        self.assertIsNone(quote_cents("0.0000"))
        self.assertIsNone(quote_cents(0))
        self.assertIsNone(quote_cents(None))
        self.assertEqual(quote_cents("0.0100"), 1)


class TargetPriceTests(unittest.TestCase):
    def test_floor_strike_is_used(self):
        self.assertAlmostEqual(parse_target_price(NEW_PAYLOAD), 44.122, places=6)

    def test_subtitle_is_used_as_a_fallback(self):
        payload = dict(NEW_PAYLOAD)
        payload.pop("floor_strike")
        self.assertAlmostEqual(parse_target_price(payload), 44.122, places=6)

    def test_old_payload_still_works(self):
        self.assertAlmostEqual(parse_target_price(OLD_PAYLOAD), 3721.66, places=6)

    def test_nothing_found_returns_none(self):
        self.assertIsNone(parse_target_price({"ticker": "x"}))


class MarketParsingTests(unittest.TestCase):
    def test_new_payload_is_parsed(self):
        snap = parse_market(NEW_PAYLOAD, "KXSILVER15M", now=1_700_000_000.0)
        self.assertEqual(snap.ticker, "KXSILVER15M-26DEC110645-45")
        # The series ticker is injected: the market object no longer carries it.
        self.assertEqual(snap.series_ticker, "KXSILVER15M")
        self.assertAlmostEqual(snap.target_price or 0, 44.122, places=6)
        self.assertEqual(snap.yes_bid, 85)
        self.assertEqual(snap.yes_ask, 86)
        self.assertEqual(snap.no_bid, 13)
        self.assertEqual(snap.no_ask, 14)
        self.assertEqual(snap.volume, 1284)
        # ISO-8601 timestamps
        self.assertAlmostEqual(snap.close_time or 0, 1_797_018_300.0, places=0)

    def test_old_payload_is_parsed(self):
        snap = parse_market(OLD_PAYLOAD, "KXGOLD15M", now=1_700_000_000.0)
        self.assertEqual(snap.series_ticker, "KXGOLD15M")
        self.assertAlmostEqual(snap.target_price or 0, 3721.66, places=6)
        self.assertEqual(snap.yes_ask, 76)
        self.assertEqual(snap.volume, 42)
        self.assertEqual(snap.close_time, 1_700_000_900.0)


class OrderBookTests(unittest.TestCase):
    def test_asks_are_derived_from_the_other_side_bid(self):
        """Kalshi publishes bids on both sides: yes_ask = 100 - best no bid."""
        book = OrderBook()
        book.apply_snapshot({"yes": [[0.86, 100]], "no": [[0.13, 50]]})
        self.assertEqual(book.yes_bid(), 86)
        self.assertEqual(book.no_bid(), 13)
        self.assertEqual(book.yes_ask(), 87)
        self.assertEqual(book.no_ask(), 14)

    def test_delta_updates_and_removes_levels(self):
        book = OrderBook()
        book.apply_delta(0.50, "yes", 10)
        self.assertEqual(book.yes_bid(), 50)
        book.apply_delta(0.50, "yes", 0)     # size 0 removes the level
        self.assertIsNone(book.yes_bid())


class ProxyTests(unittest.TestCase):
    def test_typo_is_corrected(self):
        self.assertEqual(normalize_proxy("sock5://127.0.0.1:1080"), "socks5://127.0.0.1:1080")

    def test_empty_values_mean_no_proxy(self):
        self.assertIsNone(normalize_proxy(""))
        self.assertIsNone(normalize_proxy(None))
        self.assertIsNone(normalize_proxy("not-a-url"))


class ReadOnlyGuardTests(unittest.TestCase):
    def test_trading_endpoints_are_blocked(self):
        import asyncio

        from kalshi_alerts.kalshi import KalshiClient

        client = KalshiClient()

        async def call(path):
            await client._request(path, {})

        with self.assertRaises(KalshiReadOnlyError):
            asyncio.run(call("/orders"))
        with self.assertRaises(KalshiReadOnlyError):
            asyncio.run(call("/portfolio/positions"))

    def test_unknown_endpoints_are_blocked(self):
        import asyncio

        from kalshi_alerts.kalshi import KalshiClient

        client = KalshiClient()

        async def call(path):
            await client._request(path, {})

        with self.assertRaises(KalshiReadOnlyError):
            asyncio.run(call("/some/new/endpoint"))


class SignerTests(unittest.TestCase):
    def test_signed_headers_have_the_expected_shape(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519

        from kalshi_alerts.kalshi import KalshiSigner

        key = ed25519.Ed25519PrivateKey.generate()
        pem = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("utf-8")
        signer = KalshiSigner("key-id", pem)
        headers = signer.headers("GET", "/trade-api/ws/v2")
        self.assertEqual(headers["KALSHI-ACCESS-KEY"], "key-id")
        self.assertTrue(headers["KALSHI-ACCESS-SIGNATURE"])
        self.assertTrue(headers["KALSHI-ACCESS-TIMESTAMP"].isdigit())

    def test_the_signature_covers_the_requested_path(self):
        """Every REST call must be signed with its own path."""
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519

        from kalshi_alerts.kalshi import KalshiClient

        key = ed25519.Ed25519PrivateKey.generate()
        pem = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("utf-8")
        client = KalshiClient()
        client.signer = type("S", (), {"headers": lambda self, m, p: {"path": p}})()

        headers = client._headers("/trade-api/v2/markets/KXGOLD15M-1")
        self.assertEqual(headers["path"], "/trade-api/v2/markets/KXGOLD15M-1")


class StreamFallbackTests(unittest.TestCase):
    """The websocket needs signed headers; without them the bot stays on REST.

    The 2026 Kalshi websocket rejects an unsigned handshake with HTTP 401.
    Retrying that every few seconds floods the log and hides real problems,
    so the stream must disable itself once and say why.
    """

    def _client(self, **kwargs):
        from kalshi_alerts.kalshi import KalshiClient

        client = KalshiClient(api_key=kwargs.pop("api_key", ""), **kwargs)
        client.signer = kwargs.pop("signer", None)
        client.bearer = kwargs.pop("bearer", None)
        return client

    def test_without_credentials_the_stream_is_not_started(self):
        import asyncio

        from kalshi_alerts.kalshi import KalshiStream

        client = self._client()
        stream = KalshiStream(client, on_tick=None)
        asyncio.run(stream._run())
        self.assertTrue(stream.disabled)
        self.assertIn("REST polling", stream.disabled_reason or "")

    def test_with_credentials_the_stream_stays_enabled(self):
        import asyncio

        from kalshi_alerts.kalshi import KalshiStream

        client = self._client(api_key="token")
        stream = KalshiStream(client, on_tick=None)
        self.assertTrue(stream.has_credentials())
        self.assertFalse(stream.disabled)

    def test_an_auth_rejection_disables_the_stream(self):
        import asyncio

        from kalshi_alerts.kalshi import KalshiStream, _is_auth_error

        class Rejected(Exception):
            pass

        rejected = Rejected("server rejected WebSocket connection: HTTP 401 - Unauthorized")
        self.assertTrue(_is_auth_error(rejected))
        self.assertFalse(_is_auth_error(TimeoutError("timed out during opening handshake")))

        class FailingContext:
            """Stands in for the websockets connect context manager."""

            async def __aenter__(self):
                raise rejected

            async def __aexit__(self, *exc_info):
                return False

        client = self._client(api_key="token")
        stream = KalshiStream(client, on_tick=None)
        stream.force_connect = True

        import kalshi_alerts.kalshi as kalshi_mod

        original = kalshi_mod._connect_ws
        kalshi_mod._connect_ws = lambda *args, **kwargs: FailingContext()
        try:
            asyncio.run(stream._run())
        finally:
            kalshi_mod._connect_ws = original
        self.assertTrue(stream.disabled)
        self.assertIn("REST polling", stream.disabled_reason or "")


class LogTeeTests(unittest.TestCase):
    def test_the_tee_resolves_the_stream_at_write_time(self):
        """A rotating handler swaps its stream - the tee must follow it."""
        import io

        from kalshi_alerts.app import _Tee

        class FakeHandler:
            def __init__(self):
                self.stream = io.StringIO()

        handler = FakeHandler()
        tee = _Tee(io.StringIO(), handler)
        tee.write("first\n")
        rotated = io.StringIO()
        handler.stream = rotated          # the handler rolled over
        tee.write("second\n")
        self.assertEqual(rotated.getvalue(), "second\n")


if __name__ == "__main__":
    unittest.main()
