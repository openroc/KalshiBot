"""Configuration loading.

``config.yaml`` holds every threshold. Runtime changes made through the
Telegram commands (``/set``, ``/toggle``) are stored separately in
``state/runtime_state.json`` and merged on top of the YAML file at load time.
That keeps the YAML file as the readable "source of truth" while still letting
changes survive a restart.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml
from dotenv import load_dotenv

from .utils import deep_merge, get_path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = ROOT / "config.yaml"
DEFAULT_STATE_PATH = ROOT / "state" / "runtime_state.json"

# --------------------------------------------------------------------------
# Whitelists for the /set and /toggle commands.
# --------------------------------------------------------------------------

#: Settings that may be changed at runtime, mapped to their path in the
#: per-asset config. The value on the right is the name used in
#: ``/set <asset> <setting> <value>``.
SETTING_PATHS: Dict[str, str] = {
    # shared
    "max_entry": "params.max_entry_cents",
    # setup A — dip reversal
    "dip_min_minutes": "params.dip.min_minutes_left",
    "dip_max_minutes": "params.dip.max_minutes_left",
    "dip_bounce_pct": "params.dip.bounce_pct",
    "dip_bounce_lookback_s": "params.dip.bounce_lookback_s",
    # setup B — momentum scalp
    "mom_move_pct": "params.momentum.move_pct",
    "mom_lookback_s": "params.momentum.lookback_s",
    "mom_odds_max_move_cents": "params.momentum.odds_move_max_cents",
    "mom_min_minutes": "params.momentum.min_minutes_left",
    "mom_max_minutes": "params.momentum.max_minutes_left",
    "mom_take_profit_cents": "params.momentum.take_profit_cents",
    # setup C — overreaction fade
    "fade_min_minutes": "params.fade.min_minutes_left",
    "fade_spike_pct": "params.fade.spike_pct",
    "fade_extreme_yes_cents": "params.fade.extreme_yes_cents",
    "fade_extreme_no_cents": "params.fade.extreme_no_cents",
}

#: Toggles that may be flipped at runtime, mapped to their config path.
TOGGLE_PATHS: Dict[str, str] = {
    "dip": "setups.dip.enabled",
    "momentum": "setups.momentum.enabled",
    "fade": "setups.fade.enabled",
    "trend": "filters.trend.enabled",
    "correlation": "filters.correlation.enabled",
    "dxy": "filters.dxy.enabled",
}

#: Which asset a setup/filter belongs to, for /status output.
TOGGLE_GROUPS = {
    "dip": "setup",
    "momentum": "setup",
    "fade": "setup",
    "trend": "filter",
    "correlation": "filter",
    "dxy": "filter",
}


def load_dotenv_file(path: Optional[Path] = None) -> None:
    """Load ``.env`` from the project root (if present)."""
    load_dotenv(str(path or (ROOT / ".env")))


def read_yaml(path: Path) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a mapping at the top level")
    return data


class Config:
    """Effective configuration: YAML defaults merged with persisted overrides."""

    def __init__(self, raw: Dict[str, Any], path: Path):
        self.raw = raw
        self.path = path

    # -- asset helpers ------------------------------------------------------
    @property
    def assets(self) -> Dict[str, Dict[str, Any]]:
        return self.raw.get("assets", {}) or {}

    @property
    def enabled_assets(self) -> List[str]:
        return [name for name, cfg in self.assets.items() if cfg.get("enabled", True)]

    def asset(self, name: str) -> Dict[str, Any]:
        return self.assets.get(name.lower(), {})

    def label(self, name: str) -> str:
        return self.asset(name).get("label", name.upper())

    def series_ticker(self, name: str) -> str:
        return self.asset(name).get("series_ticker", "")

    def pyth_feed_id(self, name: str) -> str:
        return self.asset(name).get("pyth_feed_id", "")

    # -- generic accessors --------------------------------------------------
    def bot(self, key: str, default: Any = None) -> Any:
        return get_path(self.raw, f"bot.{key}", default)

    def health(self, key: str, default: Any = None) -> Any:
        return get_path(self.raw, f"health.{key}", default)

    def telegram(self, key: str, default: Any = None) -> Any:
        return get_path(self.raw, f"telegram.{key}", default)

    def kalshi(self, key: str, default: Any = None) -> Any:
        return get_path(self.raw, f"kalshi.{key}", default)

    def risk(self, key: str, default: Any = None) -> Any:
        return get_path(self.raw, f"risk.{key}", default)

    def logging(self, key: str, default: Any = None) -> Any:
        return get_path(self.raw, f"logging.{key}", default)

    def addons(self, name: str) -> Dict[str, Any]:
        return get_path(self.raw, f"addons.{name}", {}) or {}

    def asset_param(self, asset: str, path: str, default: Any = None) -> Any:
        return get_path(self.asset(asset), path, default)


def load_config(
    config_path: Optional[Path] = None,
    state_path: Optional[Path] = None,
) -> Config:
    """Load config.yaml + state/runtime_state.json and merge them."""
    config_path = Path(config_path or DEFAULT_CONFIG_PATH)
    state_path = Path(state_path or DEFAULT_STATE_PATH)

    raw = read_yaml(config_path)

    if state_path.exists():
        try:
            import json

            with open(state_path, "r", encoding="utf-8") as handle:
                overrides = json.load(handle)
        except Exception as exc:  # pragma: no cover - corrupt file shouldn't kill the bot
            print(f"[config] could not read {state_path}: {exc}; ignoring overrides")
            overrides = {}
        raw = deep_merge(raw, overrides.get("config", {}) or {})

    return Config(raw, config_path)


def telegram_token() -> Optional[str]:
    return os.environ.get("TELEGRAM_BOT_TOKEN") or None


def telegram_chat_id() -> Optional[int]:
    raw = os.environ.get("TELEGRAM_CHAT_ID")
    if not raw:
        return None
    try:
        return int(str(raw).strip())
    except ValueError:
        return None
