"""Unit tests for the trading-hours parser (uses the real Pyth schedule)."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from kalshi_alerts.schedule import (is_market_open, next_close_time, next_open_time,
                                     parse_schedule, parse_windows)

#: Verbatim from https://hermes.pyth.network/v2/price_feeds/<gold feed id>
REAL_SCHEDULE = (
    "America/New_York;0000-1700&1800-2400,0000-1700&1800-2400,0000-1700&1800-2400,"
    "0000-1700&1800-2400,0000-1700,C,1800-2400;0907/0000-1430&1800-2400,"
    "1126/0000-1430&1800-2400,1127/0000-1445,1224/0000-1345,1225/C,1231/0000-1700,"
    "0101/C,0118/0000-1430&1800-2400,0215/0000-1430&1800-2400,0325/0000-1700,"
    "0326/C,0531/0000-1430&1800-2400,0618/0000-1300,0705/0000-1430&1800-2400"
)


def at(text: str) -> datetime:
    """UTC datetime from a 'YYYY-MM-DD HH:MM' string."""
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)


class ScheduleParsingTests(unittest.TestCase):
    def test_parses_timezone_and_seven_days(self):
        parsed = parse_schedule(REAL_SCHEDULE)
        self.assertEqual(parsed.tz, "America/New_York")
        self.assertTrue(parsed.valid)
        self.assertEqual(len(parsed.weekly), 7)

    def test_weekday_mapping(self):
        parsed = parse_schedule(REAL_SCHEDULE)
        self.assertIsNone(parsed.weekly[5])              # Saturday closed
        self.assertEqual(parsed.weekly[4], [(0, 1020)])   # Friday until 17:00
        self.assertEqual(parsed.weekly[6], [(1080, 1440)])  # Sunday 18:00-24:00

    def test_window_parsing(self):
        self.assertEqual(parse_windows("0000-1700&1800-2400"), [(0, 1020), (1080, 1440)])
        self.assertIsNone(parse_windows("C"))
        self.assertIsNone(parse_windows("garbage"))

    def test_exceptions(self):
        parsed = parse_schedule(REAL_SCHEDULE)
        self.assertIsNone(parsed.exceptions["1225"])   # Christmas closed
        self.assertEqual(parsed.exceptions["0907"], [(0, 870), (1080, 1440)])


class MarketOpenTests(unittest.TestCase):
    def test_monday_morning_open(self):
        # Monday 2026-01-05 14:00 UTC = 09:00 New York
        self.assertTrue(is_market_open(REAL_SCHEDULE, "America/New_York", at("2026-01-05 14:00")))

    def test_daily_break_closed(self):
        # 22:00 UTC = 17:00 New York -> the daily 17:00-18:00 break
        self.assertFalse(is_market_open(REAL_SCHEDULE, "America/New_York", at("2026-01-05 22:00")))

    def test_saturday_closed(self):
        self.assertFalse(is_market_open(REAL_SCHEDULE, "America/New_York", at("2026-01-10 15:00")))

    def test_sunday_evening_open(self):
        # 2026-01-11 23:30 UTC = 18:30 New York (Sunday)
        self.assertTrue(is_market_open(REAL_SCHEDULE, "America/New_York", at("2026-01-11 23:30")))

    def test_christmas_closed(self):
        self.assertFalse(is_market_open(REAL_SCHEDULE, "America/New_York", at("2025-12-25 15:00")))

    def test_labor_day_early_close(self):
        # 2025-09-07 is a Sunday, 2026-09-07 a Monday; the 14:30 close applies.
        self.assertTrue(is_market_open(REAL_SCHEDULE, "America/New_York", at("2026-09-07 15:00")))
        self.assertFalse(is_market_open(REAL_SCHEDULE, "America/New_York", at("2026-09-07 19:30")))

    def test_unknown_schedule_fails_open(self):
        self.assertTrue(is_market_open("", "America/New_York"))
        self.assertTrue(is_market_open("nonsense", "America/New_York"))

    def test_next_open_and_close(self):
        following = next_open_time(REAL_SCHEDULE, "America/New_York", at("2026-01-10 12:00"))
        self.assertIsNotNone(following)
        self.assertEqual(following.astimezone(timezone.utc).isoformat(), "2026-01-11T23:00:00+00:00")
        closing = next_close_time(REAL_SCHEDULE, "America/New_York", at("2026-01-05 15:00"))
        self.assertIsNotNone(closing)


class MissingTimezoneDatabaseTests(unittest.TestCase):
    """Without the IANA database the bot must not gate on UTC hours.

    On Windows (and slim containers) ``zoneinfo`` raises when the IANA
    database and the ``tzdata`` package are both missing. Silently treating
    the New York session hours as UTC shifts every window by five hours, so
    the bot fails open instead - it keeps alerting rather than going silent
    on the wrong hours.
    """

    def test_market_open_fails_open_without_a_timezone_database(self):
        import contextlib
        import io

        import kalshi_alerts.schedule as schedule_module

        original = schedule_module.ZoneInfo
        schedule_module.ZoneInfo = None
        try:
            # 22:00 UTC would be inside the 17:00-18:00 New York break; with
            # no timezone data we cannot know that, so we stay alert-active.
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertTrue(
                    is_market_open(REAL_SCHEDULE, "America/New_York", at("2026-01-05 22:00"))
                )
                self.assertIsNone(
                    next_open_time(REAL_SCHEDULE, "America/New_York", at("2026-01-10 12:00"))
                )
                self.assertIsNone(
                    next_close_time(REAL_SCHEDULE, "America/New_York", at("2026-01-05 15:00"))
                )
        finally:
            schedule_module.ZoneInfo = original


if __name__ == "__main__":
    unittest.main()
