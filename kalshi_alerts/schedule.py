"""Metals trading-hours gating.

The source of truth is Pyth's own session schedule, published on every price
feed under ``attributes.schedule``. The real format (verified on
``Metal.XAU/USD`` and ``Metal.XAG/USD``) is::

    America/New_York;0000-1700&1800-2400,0000-1700&1800-2400,0000-1700&1800-2400,0000-1700&1800-2400,0000-1700,C,1800-2400;0907/0000-1430&1800-2400,1225/C,0101/C

i.e. three ``;`` separated parts:

1. the IANA timezone the times are expressed in (``America/New_York``),
2. the **weekly** rule: exactly 7 comma separated entries, Monday first,
   each either ``C`` (closed all day) or one or more ``HHMM-HHMM`` windows
   joined with ``&`` (a metals session has a lunch break in New York, hence
   ``0000-1700&1800-2400``),
3. the **exception** rules: comma separated ``MMDD/windows`` entries for
   holidays and early closes (``1225/C`` = closed on Christmas day).

If the schedule cannot be parsed we fail *open* (we keep alerting) rather than
silently muting the bot, but Kalshi itself gates us: if there is no open
contract for the series there is nothing to alert on anyway.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Tuple

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore

#: Names of the timezones we already complained about (one warning each).
_TZ_WARNED: set = set()


def _warn_missing_tz(tz_name: str) -> None:
    """Warn once per timezone that the IANA database is unavailable."""
    if tz_name in _TZ_WARNED:
        return
    _TZ_WARNED.add(tz_name)
    print(
        f"[schedule] timezone {tz_name!r} is unavailable (no IANA database and "
        "the 'tzdata' package is not installed) - the session hours cannot be "
        "applied, so the bot stays alert-active instead of gating on wrong "
        "hours. Fix: pip install tzdata"
    )

#: ``HHMM`` where ``2400`` is a legal value meaning "end of day".
_HHMM_RE = re.compile(r"^(\d{2})(\d{2})$")

#: A window is a pair of minutes-from-midnight, e.g. ``(1080, 1440)``.
Window = Tuple[int, int]


@dataclass
class Schedule:
    """A parsed Pyth session schedule."""

    tz: str = "America/New_York"
    #: index 0 = Monday ... index 6 = Sunday. ``None`` means "closed".
    weekly: List[Optional[List[Window]]] = field(default_factory=list)
    #: ``"MMDD" -> windows`` (or ``None`` for a closed holiday).
    exceptions: Dict[str, Optional[List[Window]]] = field(default_factory=dict)

    @property
    def valid(self) -> bool:
        """True when the weekly section had all 7 days."""
        return len(self.weekly) == 7


def _hhmm_to_minutes(value: str) -> Optional[int]:
    """``"1700"`` -> ``1020``. ``"2400"`` -> ``1440`` (end of day)."""
    value = value.strip()
    match = _HHMM_RE.match(value)
    if not match:
        return None
    hours, minutes = int(match.group(1)), int(match.group(2))
    if hours > 24 or minutes > 59:
        return None
    if hours == 24 and minutes != 0:
        return None
    return hours * 60 + minutes


def parse_windows(text: str) -> Optional[List[Window]]:
    """Parse ``"0000-1700&1800-2400"`` into ``[(0, 1020), (1080, 1440)]``.

    ``None`` is returned when the text is ``"C"`` (closed) or unparsable.
    """
    text = (text or "").strip()
    if not text or text.upper() == "C":
        return None
    windows: List[Window] = []
    for chunk in text.split("&"):
        chunk = chunk.strip()
        if "-" not in chunk:
            return None
        start_s, end_s = chunk.split("-", 1)
        start = _hhmm_to_minutes(start_s)
        end = _hhmm_to_minutes(end_s)
        if start is None or end is None:
            return None
        if end <= start:
            # Window wraps past midnight (e.g. "2300-0100").
            end += 24 * 60
        windows.append((start, end))
    return windows or None


def parse_schedule(schedule: str) -> Schedule:
    """Parse the raw Pyth schedule string into a :class:`Schedule`."""
    result = Schedule()
    text = (schedule or "").strip()
    if not text:
        return result

    parts = text.split(";")
    # The first part is the timezone unless it looks like a rule itself.
    if parts and "/" in parts[0] and ":" not in parts[0]:
        result.tz = parts[0].strip()
        parts = parts[1:]
    else:
        parts = parts[-2:] if len(parts) >= 2 else parts

    if parts:
        weekly_entries = [entry.strip() for entry in parts[0].split(",") if entry.strip() != ""]
        weekly: List[Optional[List[Window]]] = []
        for entry in weekly_entries:
            weekly.append(parse_windows(entry))
        result.weekly = weekly[:7]

    if len(parts) > 1:
        for entry in parts[1].split(","):
            entry = entry.strip()
            if not entry or "/" not in entry:
                continue
            day, windows = entry.split("/", 1)
            day = day.strip()
            if not re.fullmatch(r"\d{4}", day):
                continue
            result.exceptions[day] = parse_windows(windows)

    return result


def _local_time(dt_utc: datetime, tz_name: str) -> Optional[datetime]:
    """Convert UTC to the schedule's timezone.

    Returns ``None`` when the timezone cannot be resolved. That happens on
    Windows (and on slim containers) when the IANA database is missing and the
    ``tzdata`` package is not installed. Silently falling back to UTC would
    shift every session window by the timezone offset - five hours for
    America/New_York - and would gate the bot on the wrong hours, so the
    caller fails open instead (see :func:`is_market_open`).
    """
    if ZoneInfo is None:
        return None
    try:
        return dt_utc.astimezone(ZoneInfo(tz_name))
    except Exception:
        return None


def _in_windows(local: datetime, windows: Optional[Sequence[Window]]) -> bool:
    if not windows:
        return False
    minute_of_day = local.hour * 60 + local.minute
    for start, end in windows:
        if start <= minute_of_day < end:
            return True
        if end > 24 * 60 and minute_of_day < end - 24 * 60:
            # The window wraps midnight, so it also covers the early hours.
            return True
    return False


def is_market_open(
    schedule: str,
    tz_name: str = "America/New_York",
    now: Optional[datetime] = None,
) -> bool:
    """Return True when the Pyth session schedule says the market is open."""
    parsed = parse_schedule(schedule)
    if not parsed.valid:
        return True  # unknown schedule -> fail open
    now = now or datetime.now(timezone.utc)
    local = _local_time(now, parsed.tz or tz_name)
    if local is None:
        # The timezone database is missing: we cannot know the session hours.
        # Fail open (alert rather than stay silent) and say so once.
        _warn_missing_tz(parsed.tz or tz_name)
        return True

    key = local.strftime("%m%d")
    if key in parsed.exceptions:
        # A holiday/early-close rule always wins over the weekly rule.
        return _in_windows(local, parsed.exceptions[key])

    index = local.isoweekday() - 1
    if index < 0 or index >= len(parsed.weekly):
        return True
    return _in_windows(local, parsed.weekly[index])


def next_open_time(
    schedule: str,
    tz_name: str = "America/New_York",
    now: Optional[datetime] = None,
    horizon_hours: int = 72,
) -> Optional[datetime]:
    """Approximate the next moment the session opens (for status messages)."""
    parsed = parse_schedule(schedule)
    if not parsed.valid:
        return None
    now = now or datetime.now(timezone.utc)
    local = _local_time(now, parsed.tz or tz_name)
    if local is None:
        return None
    for minutes_ahead in range(0, horizon_hours * 60, 5):
        candidate = local + timedelta(minutes=minutes_ahead)
        if is_market_open(schedule, tz_name, candidate.astimezone(timezone.utc)):
            return candidate.astimezone(timezone.utc)
    return None


def next_close_time(
    schedule: str,
    tz_name: str = "America/New_York",
    now: Optional[datetime] = None,
    horizon_hours: int = 48,
) -> Optional[datetime]:
    """Approximate the next moment the current session closes."""
    parsed = parse_schedule(schedule)
    if not parsed.valid:
        return None
    now = now or datetime.now(timezone.utc)
    local = _local_time(now, parsed.tz or tz_name)
    if local is None:
        return None
    for minutes_ahead in range(0, horizon_hours * 60, 5):
        candidate = local + timedelta(minutes=minutes_ahead)
        if not is_market_open(schedule, tz_name, candidate.astimezone(timezone.utc)):
            return candidate.astimezone(timezone.utc)
    return None


class ScheduleCache:
    """Keeps the schedule string per feed id, learned from the Pyth catalogue."""

    def __init__(self) -> None:
        self._schedules: Dict[str, str] = {}
        self._timezones: Dict[str, str] = {}
        #: Fallback "is the market open" flag straight from the Pyth metadata
        #: (``attributes.market_hours.is_open``), used only when the schedule
        #: string cannot be parsed.
        self._fallback: Dict[str, bool] = {}

    def set(self, feed_id: str, schedule: str, tz_name: str = "America/New_York",
            is_open: Optional[bool] = None) -> None:
        if schedule:
            self._schedules[feed_id] = schedule
        if tz_name:
            self._timezones[feed_id] = tz_name
        if is_open is not None:
            self._fallback[feed_id] = bool(is_open)

    def get(self, feed_id: str) -> Optional[str]:
        return self._schedules.get(feed_id)

    def timezone(self, feed_id: str) -> str:
        return self._timezones.get(feed_id, "America/New_York")

    def is_open(self, feed_id: str, now: Optional[datetime] = None) -> bool:
        schedule = self._schedules.get(feed_id)
        if not schedule:
            fallback = self._fallback.get(feed_id)
            return True if fallback is None else fallback
        parsed = parse_schedule(schedule)
        if not parsed.valid:
            fallback = self._fallback.get(feed_id)
            return True if fallback is None else fallback
        return is_market_open(schedule, self.timezone(feed_id), now)
