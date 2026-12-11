"""Small shared helpers: config merging, time formatting, percentage maths."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, Optional, Tuple

try:  # zoneinfo is stdlib on Python 3.9+
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """Recursively merge ``override`` into a copy of ``base``.

    Only dicts are merged; any other value in ``override`` replaces the base
    value. Returns a new dict, neither input is mutated.
    """
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def get_path(data: Dict[str, Any], path: str, default: Any = None) -> Any:
    """Read ``a.b.c`` out of a nested dict, returning ``default`` when absent."""
    node: Any = data
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node


def set_path(data: Dict[str, Any], path: str, value: Any) -> None:
    """Write ``value`` at ``a.b.c`` inside a nested dict, creating dicts."""
    parts = path.split(".")
    node = data
    for part in parts[:-1]:
        nxt = node.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            node[part] = nxt
        node = nxt
    node[parts[-1]] = value


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def fmt_ts(dt: Optional[datetime] = None) -> str:
    """UTC ISO timestamp with seconds — used in the CSV log."""
    dt = dt or now_utc()
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fmt_local(dt: datetime, tz_name: str) -> str:
    """Format a datetime in the configured exchange timezone."""
    if ZoneInfo is None:
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S %Z")
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = timezone.utc
    return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S %Z")


def pct_change(new: float, old: float) -> float:
    """Percent change from ``old`` to ``new`` (0.1 means +0.1%)."""
    if old == 0:
        return 0.0
    return (new - old) / abs(old) * 100.0


def cents(value: Optional[float]) -> Optional[int]:
    """Normalise a Kalshi quote to integer cents.

    The Kalshi API quotes prices in cents on the trade endpoints (``12`` =
    12c) but some endpoints quote dollars with decimals (``0.12``). The two
    are told apart safely:

    * a value with a fractional part is a dollar price -> ``0.12`` -> ``12``,
    * an integral value is already cents -> ``12`` -> ``12``.

    A contract can never be worth $12, so there is no ambiguity in practice.
    """
    if value is None:
        return None
    v = float(value)
    if v <= 0:
        return 0
    if v < 1:
        return int(round(v * 100))
    if float(v).is_integer():
        return int(round(v))
    return int(round(v * 100))


def fmt_cents(value: Optional[float]) -> str:
    if value is None:
        return "?"
    return f"{cents(value)}c"


def fmt_price(value: Optional[float]) -> str:
    if value is None:
        return "?"
    return f"${value:,.3f}"


def fmt_duration(seconds: float) -> str:
    """'6m 12s' style countdown."""
    seconds = max(0, int(seconds))
    minutes, secs = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    return f"{minutes}m {secs}s"


def parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "y", "on", "enable", "enabled")


def correlation(xs: Iterable[float], ys: Iterable[float]) -> Optional[float]:
    """Pearson correlation of two equal-length series, or None if too short."""
    xs = list(xs)
    ys = list(ys)
    n = min(len(xs), len(ys))
    if n < 3:
        return None
    xs = xs[-n:]
    ys = ys[-n:]
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = sum((x - mx) ** 2 for x in xs) ** 0.5
    dy = sum((y - my) ** 2 for y in ys) ** 0.5
    if dx == 0 or dy == 0:
        return None
    return num / (dx * dy)


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def split_csv_list(value: str) -> Tuple[str, ...]:
    return tuple(part.strip() for part in value.split(",") if part.strip())
