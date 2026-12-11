"""Command line entry point.

    python -m kalshi_alerts                 # run the bot
    python -m kalshi_alerts --paper         # run without sending Telegram
    python -m kalshi_alerts --check         # validate the config and exit
    python -m kalshi_alerts --probe         # verify the Kalshi side
    python -m kalshi_alerts --replay file.jsonl
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from .config import (DEFAULT_CONFIG_PATH, DEFAULT_STATE_PATH, SETTING_PATHS,
                     TOGGLE_PATHS, load_config, load_dotenv_file,
                     telegram_chat_id, telegram_token)
from .kalshi import normalize_proxy
from .state import RuntimeState

ROOT = Path(__file__).resolve().parent.parent


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kalshi_alerts",
        description="Alert-only bot for the Kalshi 15-minute Gold/Silver markets.",
    )
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH),
                        help="path to config.yaml")
    parser.add_argument("--state", default=str(DEFAULT_STATE_PATH),
                        help="path to the runtime state file (toggles / set values)")
    parser.add_argument("--paper", action="store_true",
                        help="paper mode: print alerts instead of sending them to Telegram")
    parser.add_argument("--no-telegram", action="store_true",
                        help="run without the Telegram control channel")
    parser.add_argument("--record", default=None,
                        help="write the raw input stream to this JSONL file (for --replay)")
    parser.add_argument("--probe", action="store_true",
                        help="probe the Kalshi API once and exit")
    parser.add_argument("--asset", default=None,
                        help="restrict --probe to one asset")
    parser.add_argument("--ws-seconds", type=int, default=0,
                        help="with --probe: also listen to the websocket for N seconds")
    parser.add_argument("--replay", default=None,
                        help="replay a recorded JSONL file instead of going live")
    parser.add_argument("--quiet", action="store_true",
                        help="with --replay: only print the summary")
    parser.add_argument("--check", action="store_true",
                        help="validate the configuration and print the effective settings")
    parser.add_argument("--set", nargs=3, metavar=("ASSET", "SETTING", "VALUE"),
                        help="set a threshold at startup (e.g. --set gold max_entry 12)")
    return parser


def apply_startup_set(config, state, asset: str, setting: str, value: str) -> None:
    """Apply a ``--set`` override and persist it."""
    name = setting.strip().lower()
    if name not in SETTING_PATHS:
        print(f"unknown setting '{setting}'. Known: {', '.join(sorted(SETTING_PATHS))}")
        sys.exit(2)
    try:
        parsed = float(value)
        if parsed.is_integer() and "." not in value:
            parsed = int(parsed)
    except ValueError:
        print(f"'{value}' is not a number")
        sys.exit(2)
    path = f"assets.{asset}.{SETTING_PATHS[name]}"
    state.set(path, parsed)
    from .utils import set_path

    set_path(config.raw, path, parsed)
    print(f"[cli] {path} = {parsed} (saved to {state.path})")


def print_check(config, state) -> None:
    print("configuration check")
    print("-" * 50)
    print(f"config file   : {config.path}")
    print(f"state file    : {state.path}")
    print(f"assets        : {', '.join(config.enabled_assets) or '(none)'}")
    print(f"telegram token: {'set' if telegram_token() else 'MISSING'}")
    print(f"telegram chat : {telegram_chat_id() if telegram_chat_id() else 'MISSING'}")
    proxy = normalize_proxy(config.kalshi("proxy", "") or os.environ.get("KALSHI_PROXY", ""))
    print(f"kalshi proxy  : {proxy or 'none (direct connection)'}")
    if os.environ.get("KALSHI_API_KEY_ID") and os.environ.get("KALSHI_PRIVATE_KEY"):
        print("kalshi ws key : set (websocket handshake will be signed)")
    else:
        print("kalshi ws key : MISSING (websocket skipped, REST polling is used)")
    print(f"paused        : {state.paused}")
    for name in config.enabled_assets:
        cfg = config.asset(name)
        print()
        print(f"[{name}] {cfg.get('label')}  series={cfg.get('series_ticker')}")
        print(f"  price_source : {cfg.get('price_source', 'pyth')} "
              f"(pyth_feed_id={cfg.get('pyth_feed_id', '')[:16]}...)")
        print(f"  trading hours: {'respected' if cfg.get('respect_trading_hours', True) else 'ignored'}")
        for group in ("setups", "filters"):
            for key in (cfg.get(group) or {}):
                enabled = (cfg.get(group)[key] or {}).get("enabled", False)
                print(f"  {group[:-1]:7s} {key:12s} {'ON' if enabled else 'off'}")
        params = cfg.get("params", {})
        print(f"  params       : {params}")
    print()
    print("runtime overrides saved in state file:")
    if state.overrides:
        for key, value in state.overrides.items():
            print(f"  {key} = {value}")
    else:
        print("  (none)")


async def run(args) -> None:
    from .app import AlertBot

    config = load_config(Path(args.config), Path(args.state))
    state = RuntimeState(Path(args.state))

    if args.set:
        apply_startup_set(config, state, *args.set)

    bot = AlertBot(
        config,
        state,
        paper=args.paper,
        send_telegram=not args.no_telegram,
        record=Path(args.record) if args.record else None,
    )
    if args.paper:
        print("[bot] PAPER MODE - alerts are printed, not sent to Telegram")
    if not bot.telegram.token or bot.telegram.chat_id is None:
        print("[bot] warning: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID missing - "
              "alerts cannot be delivered (see .env.example)")
    await bot.run()

def main() -> None:
    load_dotenv_file(ROOT / ".env")
    args = build_parser().parse_args()

    config = load_config(Path(args.config), Path(args.state))
    state = RuntimeState(Path(args.state))

    if args.check:
        print_check(config, state)
        return

    if args.probe:
        from .probe import run_probe

        assets = [args.asset] if args.asset else None
        code = asyncio.run(run_probe(config, assets, args.ws_seconds))
        sys.exit(code)

    if args.replay:
        from .replay import replay

        replay(config, Path(args.replay), quiet=args.quiet)
        return

    asyncio.run(run(args))


if __name__ == "__main__":
    main()
