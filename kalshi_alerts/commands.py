"""Telegram control commands.

Commands are only accepted from the configured chat id. Every change is
written to ``state/runtime_state.json`` and also applied to the in-memory
config, so it takes effect immediately *and* survives a restart.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from .config import SETTING_PATHS, TOGGLE_GROUPS, TOGGLE_PATHS, Config
from .state import RuntimeState
from .utils import fmt_cents, fmt_duration, fmt_price, parse_bool

HELP_TEXT = """\
Controls (chat id restricted):
/status - show setups, filters, current numbers and live state
/toggle <asset> <setup|filter> <on|off> - e.g. /toggle gold dip off
/set <asset> <setting> <value> - e.g. /set gold max_entry 12
/pause - stop all alerts
/resume - start alerts again
/alerts - the last alerts from the CSV journal
/settings - list the settings you can change with /set
"""


class CommandHandler:
    """Parses and executes the control commands."""

    def __init__(self, config: Config, state: RuntimeState,
                 runtime: Optional[Callable[[], Dict[str, Any]]] = None,
                 journal: Optional[Callable[[int], List[Dict[str, Any]]]] = None):
        self.config = config
        self.state = state
        self.runtime = runtime or (lambda: {})
        #: optional callable returning the last N journal rows (for /alerts)
        self.journal = journal

    # -- entry point --------------------------------------------------------
    def handle(self, text: str, chat_id: Optional[int]) -> Optional[str]:
        """Execute a command and return the reply text (or None for silence)."""
        if not text or not text.startswith("/"):
            return None
        parts = text.strip().split()
        command = parts[0].split("@")[0].lower()
        args = parts[1:]

        if command == "/help":
            return HELP_TEXT
        if command == "/settings":
            return self._settings_listing()
        if command == "/status":
            return self._status()
        if command == "/pause":
            self.state.set_paused(True)
            return "All alerts are PAUSED. Use /resume to switch them back on."
        if command == "/resume":
            self.state.set_paused(False)
            return "Alerts resumed."
        if command == "/toggle":
            return self._toggle(args)
        if command == "/set":
            return self._set(args)
        if command == "/alerts":
            return self._alerts(args)
        return f"Unknown command {command}. Try /help"

    # -- helpers ------------------------------------------------------------
    def _asset_names(self) -> List[str]:
        return list(self.config.assets.keys())

    def _resolve_asset(self, name: str) -> Optional[str]:
        name = (name or "").strip().lower()
        for asset in self._asset_names():
            if asset.lower() == name:
                return asset
        return None

    def _toggle(self, args: List[str]) -> str:
        if len(args) < 2:
            return "Usage: /toggle <asset> <setup|filter> <on|off>"
        asset = self._resolve_asset(args[0])
        if asset is None:
            return f"Unknown asset '{args[0]}'. Available: {', '.join(self._asset_names())}"
        name = args[1].strip().lower()
        if name not in TOGGLE_PATHS:
            return (
                f"Unknown toggle '{name}'. Available: {', '.join(sorted(TOGGLE_PATHS.keys()))}"
            )
        if len(args) >= 3:
            value = parse_bool(args[2])
        else:
            # No value given -> flip it.
            current = bool(self.config.asset_param(asset, TOGGLE_PATHS[name], False))
            value = not current
        path = f"assets.{asset}.{TOGGLE_PATHS[name]}"
        self.state.set(path, value)
        self._apply_to_config(path, value)
        group = TOGGLE_GROUPS.get(name, "setting")
        return f"{asset}: {group} '{name}' is now {'ON' if value else 'OFF'} (saved)."

    def _set(self, args: List[str]) -> str:
        if len(args) < 3:
            return "Usage: /set <asset> <setting> <value>"
        asset = self._resolve_asset(args[0])
        if asset is None:
            return f"Unknown asset '{args[0]}'. Available: {', '.join(self._asset_names())}"
        name = args[1].strip().lower()
        if name not in SETTING_PATHS:
            return (
                f"Unknown setting '{name}'. Use /settings to see the list."
            )
        raw_value = args[2]
        try:
            value = float(raw_value)
            if value.is_integer() and not any(ch in raw_value for ch in ".eE"):
                value = int(value)
        except ValueError:
            return f"'{raw_value}' is not a number."
        path = f"assets.{asset}.{SETTING_PATHS[name]}"
        self.state.set(path, value)
        self._apply_to_config(path, value)
        return f"{asset}: {name} = {value} (saved)."

    def _alerts(self, args: List[str]) -> str:
        """Show the most recent alerts from the CSV journal."""
        count = 10
        if args:
            try:
                count = max(1, min(50, int(args[0])))
            except ValueError:
                return f"'{args[0]}' is not a number."
        if self.journal is None:
            return "The alert journal is not available."
        rows = self.journal(count) or []
        if not rows:
            return "No alerts in the journal yet."
        lines = [f"Last {len(rows)} alert(s):"]
        for row in rows:
            stamp = str(row.get("timestamp", ""))[-8:]
            asset = str(row.get("asset", ""))
            setup = str(row.get("setup", ""))
            direction = str(row.get("direction", ""))
            entry = row.get("entry_price", "")
            outcome = row.get("final_outcome", "")
            pnl = row.get("pnl_cents", "")
            pnl_text = f", pnl {pnl}c" if pnl not in ("", None) else ""
            lines.append(
                f"  {stamp} {asset} {setup} {direction} @{entry}c -> {outcome}{pnl_text}"
            )
        return "\n".join(lines)

    def _apply_to_config(self, path: str, value: Any) -> None:
        """Apply a persisted override to the live config object."""
        from .utils import set_path

        set_path(self.config.raw, path, value)

    def _settings_listing(self) -> str:
        lines = ["Settings you can change with /set <asset> <setting> <value>:"]
        for name, path in sorted(SETTING_PATHS.items()):
            lines.append(f"  {name}  ->  {path}")
        return "\n".join(lines)

    # -- /status ------------------------------------------------------------
    def _status(self) -> str:
        runtime = self.runtime()
        paused = self.state.paused
        lines = [f"Status: {'PAUSED' if paused else 'RUNNING'}"]
        if paused:
            lines.append("Use /resume to re-enable alerts.")
        lines.append("")

        for asset in self._asset_names():
            cfg = self.config.asset(asset)
            label = cfg.get("label", asset.upper())
            lines.append(f"=== {label} ({asset}) ===")

            live = (runtime.get("assets", {}) or {}).get(asset, {})
            price = live.get("price")
            ticker = live.get("ticker")
            target = live.get("target_price")
            minutes_left = live.get("minutes_left")
            market_open = live.get("market_open", True)

            if ticker:
                lines.append(f"Contract: {ticker}")
                lines.append(f"Target price: {fmt_price(target)}")
                lines.append(f"YES ask: {fmt_cents(live.get('yes_ask'))}")
                if minutes_left is not None:
                    lines.append(f"Time left: {fmt_duration(minutes_left * 60)}")
            else:
                lines.append("Contract: (none open right now)")
            if price is not None:
                lines.append(f"Price: {fmt_price(price)}")
            lines.append(f"Metals session open: {'yes' if market_open else 'no'}")

            params = cfg.get("params", {})
            lines.append(
                f"Setups: dip={self._on(cfg, 'setups', 'dip')}, "
                f"momentum={self._on(cfg, 'setups', 'momentum')}, "
                f"fade={self._on(cfg, 'setups', 'fade')}"
            )
            lines.append(
                f"Filters: trend={self._on(cfg, 'filters', 'trend')}, "
                f"correlation={self._on(cfg, 'filters', 'correlation')}, "
                f"dxy={self._on(cfg, 'filters', 'dxy')}"
            )
            lines.append(
                "  max entry {max_entry}c | dip {dmin}-{dmax}m, bounce {bounce}%/{look}s | "
                "momentum {move}%/{mlook}s, odds<{odds}c, {mmin}-{mmax}m, TP +{tp}c | "
                "fade >{fmin}m, spike {spike}%, YES>{ey}c/<{en}c".format(
                    max_entry=params.get("max_entry_cents"),
                    dmin=params.get("dip", {}).get("min_minutes_left"),
                    dmax=params.get("dip", {}).get("max_minutes_left"),
                    bounce=params.get("dip", {}).get("bounce_pct"),
                    look=params.get("dip", {}).get("bounce_lookback_s"),
                    move=params.get("momentum", {}).get("move_pct"),
                    mlook=params.get("momentum", {}).get("lookback_s"),
                    odds=params.get("momentum", {}).get("odds_move_max_cents"),
                    mmin=params.get("momentum", {}).get("min_minutes_left"),
                    mmax=params.get("momentum", {}).get("max_minutes_left"),
                    tp=params.get("momentum", {}).get("take_profit_cents"),
                    fmin=params.get("fade", {}).get("min_minutes_left"),
                    spike=params.get("fade", {}).get("spike_pct"),
                    ey=params.get("fade", {}).get("extreme_yes_cents"),
                    en=params.get("fade", {}).get("extreme_no_cents"),
                )
            )
            lines.append("")
        return "\n".join(lines)

    @staticmethod
    def _on(cfg: Dict[str, Any], group: str, name: str) -> str:
        value = (cfg.get(group, {}) or {}).get(name, {}).get("enabled", False)
        return "ON" if value else "off"
