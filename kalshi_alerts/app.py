"""Main application: wires everything together and runs the event loop.

Data flow
---------
    Pyth / gold-api  --->  price history  ---+
                                                 +--> setup engine --> filters --> alert
    Kalshi REST + WS  --->  market snapshot  --+

The engine runs at 5 Hz, so an alert reaches Telegram well inside one second
of the condition becoming true.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiohttp

from .alerter import Alerter
from .commands import CommandHandler
from .config import Config, load_config, telegram_chat_id, telegram_token
from .csvlog import AlertLog
from .filters import DxyCache, FilterEngine
from .history import OddsHistory, PriceHistory
from .kalshi import BASE_URL, WS_URL, KalshiClient, KalshiStream, parse_market
from .models import MarketSnapshot
from .prices import build_source, poll_price
from .recorder import Recorder
from .schedule import ScheduleCache
from .setups import evaluate_with_reasons
from .state import RuntimeState
from .telegram import TelegramClient, format_rollover

ROOT = Path(__file__).resolve().parent.parent


class _Tee:
    """Write to the console and to the log file at the same time.

    The bot reports everything with ``print``; without the tee the rotating
    log file would stay empty. The handler is kept (not its stream) because
    a rotating handler swaps its stream when it rolls over - writing to a
    stale stream would silently stop the log.
    """

    def __init__(self, original, handler):
        self.original = original
        self.handler = handler

    def write(self, text: str) -> int:
        try:
            self.original.write(text)
        except Exception:  # pragma: no cover
            pass
        try:
            stream = self.handler.stream
            stream.write(text)
            # The file stream is block-buffered: flush it, otherwise the log
            # stays empty until the buffer fills up.
            stream.flush()
        except Exception:  # pragma: no cover
            pass
        return len(text)

    def flush(self) -> None:
        for stream in (self.original, self.handler.stream):
            try:
                stream.flush()
            except Exception:  # pragma: no cover
                pass

    def isatty(self) -> bool:
        return bool(getattr(self.original, "isatty", lambda: False)())


class AssetRuntime:
    """Everything the bot knows about one asset at runtime."""

    def __init__(self, name: str, config: Dict[str, Any]):
        self.name = name
        self.config = config
        self.source = build_source(name, config)
        self.snapshot: Optional[MarketSnapshot] = None
        self.last_price: Optional[float] = None
        self.last_price_ts: Optional[float] = None
        self.last_publish_time: Optional[float] = None
        self.market_open: bool = True
        self.feed_id: str = config.get("pyth_feed_id", "")
        self.last_market_fetch: float = 0.0
        self.market_error: Optional[str] = None


class AlertBot:
    """The bot itself."""

    def __init__(self, config: Config, state: RuntimeState, paper: bool = False,
                 send_telegram: bool = True, record: Optional[Path] = None):
        self.config = config
        self.state = state
        self.paper = paper
        self.send_telegram = send_telegram and not paper

        # The price buffer has to cover the longest lookback the filters use
        # (the trend filter needs 60 minutes). With the 200 ms Lazer feed that
        # is 18 000 ticks, so the buffer is generous on purpose.
        self.price_history = PriceHistory(
            maxlen=int(config.bot("price_history_maxlen", 60000))
        )
        self.odds_history = OddsHistory()
        self.schedules = ScheduleCache()
        self.dxy_cache = DxyCache()
        self.recorder = Recorder(record) if record else None

        self.kalshi = KalshiClient(
            api_key=os.environ.get("KALSHI_API_KEY", ""),
            base_url=str(self.config.kalshi("base_url", BASE_URL)),
            proxy=self.config.kalshi("proxy", "") or None,
        )
        self.telegram = TelegramClient(
            token=telegram_token() or "",
            chat_id=telegram_chat_id(),
        )
        log_name = "paper_alerts.csv" if paper else "alerts.csv"
        self.log = AlertLog(ROOT / "logs" / log_name)
        self.alerter = Alerter(
            self.telegram,
            self.log,
            global_cooldown=float(config.bot("global_cooldown_seconds", 60)),
            paper=paper,
            max_alerts_per_hour=int(config.risk("max_alerts_per_hour", 0) or 0),
            suppress_log_interval=float(config.logging("suppress_log_s", 60)),
        )
        self.commands = CommandHandler(
            config,
            state,
            runtime=self.runtime_info,
            journal=self.log.recent,
        )

        self.assets: Dict[str, AssetRuntime] = {}
        for name in config.enabled_assets:
            self.assets[name] = AssetRuntime(name, config.asset(name))

        # One filter engine per asset, kept for the whole run so the DXY
        # history and the filter state survive between evaluations.
        self.filter_engines: Dict[str, FilterEngine] = {}
        for name, runtime in self.assets.items():
            self.filter_engines[name] = FilterEngine(
                name,
                runtime.config,
                self.price_history,
                self.odds_history,
                self.dxy_cache,
                [other for other in self.assets if other != name],
            )

        self.stream: Optional[KalshiStream] = None
        self._running = False
        self._session: Optional[aiohttp.ClientSession] = None
        self._closed_windows: set = set()
        #: last "why did it not fire" reason per setup, for the watch summary
        self._last_reasons: Dict[str, Dict[str, str]] = {}

    # -- helpers ------------------------------------------------------------
    async def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=20),
                headers={"User-Agent": "kalshi-metals-alert-bot/1.0 (alert-only)"},
            )
        return self._session

    def runtime_info(self) -> Dict[str, Any]:
        """Snapshot of the live state, used by /status."""
        info: Dict[str, Any] = {"assets": {}}
        info["kalshi_proxy"] = self.kalshi.proxy
        info["kalshi_ws"] = "disabled" if (self.stream and self.stream.disabled) else "websocket"
        for name, runtime in self.assets.items():
            snap = runtime.snapshot
            info["assets"][name] = {
                "price": runtime.last_price,
                "ticker": snap.ticker if snap else None,
                "target_price": snap.target_price if snap else None,
                "yes_ask": snap.yes_ask if snap else None,
                "no_ask": snap.no_ask if snap else None,
                "minutes_left": snap.minutes_left if snap else None,
                "market_open": runtime.market_open,
            }
        return info

    # -- schedules (metals trading hours) ----------------------------------
    async def refresh_schedules(self) -> None:
        """Download Pyth's session schedule for every configured feed."""
        session = await self.session()
        for name, runtime in self.assets.items():
            feed_id = runtime.feed_id
            if not feed_id:
                continue
            url = f"https://hermes.pyth.network/v2/price_feeds/{feed_id}"
            try:
                async with session.get(url, headers={"User-Agent": "Mozilla/5.0"}) as resp:
                    if resp.status != 200:
                        continue
                    data = await resp.json()
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                continue
            attributes = data.get("attributes", {}) or {}
            schedule = attributes.get("schedule", "")
            tz_name = str(schedule).split(";")[0] if schedule else "America/New_York"
            hours = attributes.get("market_hours") or {}
            self.schedules.set(feed_id, schedule, tz_name, hours.get("is_open"))

    def market_is_open(self, runtime: AssetRuntime) -> bool:
        if not runtime.config.get("respect_trading_hours", True):
            return True
        if not runtime.feed_id:
            return True
        return self.schedules.is_open(runtime.feed_id)

    # -- price feed ---------------------------------------------------------
    async def price_loop(self, runtime: AssetRuntime) -> None:
        """Poll the configured price source for one asset."""
        session = await self.session()
        # The websocket sources push prices into a cache, so it can be read
        # as often as the engine ticks; the REST sources are polled slower.
        if runtime.source.name in ("goldapi", "yahoo"):
            interval = 2.0
        elif runtime.source.name in ("pyth_ws", "pyth_lazer"):
            interval = 0.2
        else:
            interval = 1.0
        while self._running:
            try:
                tick = await poll_price(runtime.source, session)
                if tick is not None:
                    changed = tick.price != runtime.last_price
                    runtime.last_price = tick.price
                    runtime.last_price_ts = time.time()
                    # Exchange publish time (Pyth): lets the health check tell
                    # "the feed stopped updating" apart from "the network is slow".
                    runtime.last_publish_time = tick.publish_time
                    # Only a *changed* price is a new observation: with a
                    # push feed the cache is read several times per second and
                    # storing duplicates would bloat the history and the log.
                    if changed:
                        self.price_history.add(tick)
                        self.recorder and self.recorder.price(runtime.name, tick.price, tick.ts)
            except Exception as exc:  # pragma: no cover
                print(f"[price:{runtime.name}] error: {type(exc).__name__}: {exc}")
            await asyncio.sleep(interval)

    # -- Kalshi market ------------------------------------------------------
    async def market_loop(self, runtime: AssetRuntime) -> None:
        """Discover the current 15-minute contract and keep its snapshot fresh."""
        series = runtime.config.get("series_ticker", "")
        interval = float(self.config.bot("market_poll_seconds", 2.0))
        while self._running:
            try:
                markets = await self.kalshi.list_open_markets(series, limit=50)
                runtime.market_error = None
                runtime.last_market_fetch = time.time()
                snapshot = self._pick_current_market(markets, series, runtime)
                if snapshot is not None:
                    previous = runtime.snapshot
                    runtime.snapshot = snapshot
                    self.odds_history.add(snapshot)
                    self.recorder and self.recorder.market(runtime.name, snapshot)
                    if previous is None or previous.ticker != snapshot.ticker:
                        await self.on_rollover(runtime, snapshot)
            except Exception as exc:
                runtime.market_error = f"{type(exc).__name__}: {exc}".strip()
                print(f"[market:{runtime.name}] error: {runtime.market_error}")
            await asyncio.sleep(interval)

    @staticmethod
    def _pick_current_market(markets: List[Dict[str, Any]], series: str,
                              runtime: AssetRuntime) -> Optional[MarketSnapshot]:
        """Pick the contract that is currently trading.

        Preference order:
          1. markets whose window contains "now"
          2. the next market that has not closed yet
        """
        now = time.time()
        snapshots = []
        for raw in markets:
            snap = parse_market(raw, series, now)
            if snap.close_time is None or snap.target_price is None:
                continue
            snapshots.append(snap)
        if not snapshots:
            return None

        live = [s for s in snapshots if (s.open_time or 0) <= now < (s.close_time or 0)]
        if live:
            # The contract that closes first is the one that is expiring.
            return min(live, key=lambda s: s.close_time or 0)
        upcoming = [s for s in snapshots if (s.close_time or 0) > now]
        if upcoming:
            return min(upcoming, key=lambda s: s.close_time or 0)
        return None

    async def on_rollover(self, runtime: AssetRuntime, snapshot: MarketSnapshot) -> None:
        """A new contract started - tell the user and re-subscribe the stream."""
        print(f"[market:{runtime.name}] active contract {snapshot.ticker} "
              f"target={snapshot.target_price} yes_ask={snapshot.yes_ask}")
        if self.config.health("notify_on_rollover", True) and self.send_telegram:
            await self.telegram.send(
                format_rollover(
                    runtime.config.get("label", runtime.name.upper()),
                    snapshot.ticker,
                    snapshot.target_price,
                    snapshot.minutes_left,
                )
            )
        if self.stream:
            self.stream.set_tickers(self._all_tickers())

    def _all_tickers(self) -> List[str]:
        tickers = []
        for runtime in self.assets.values():
            if runtime.snapshot:
                tickers.append(runtime.snapshot.ticker)
        return tickers

    async def on_market_tick(self, payload: Dict[str, Any]) -> None:
        """Handle a ``market_ticker`` websocket frame."""
        ticker = payload.get("ticker")
        if not ticker:
            return
        for runtime in self.assets.values():
            snapshot = runtime.snapshot
            if snapshot is None or snapshot.ticker != ticker:
                continue
            updated = parse_market(payload, runtime.config.get("series_ticker", ""), time.time())
            # Keep the fields the REST snapshot already knows (target price,
            # close time) when the websocket frame does not carry them.
            if updated.target_price is None:
                updated.target_price = snapshot.target_price
            if updated.close_time is None:
                updated.close_time = snapshot.close_time
            if updated.open_time is None:
                updated.open_time = snapshot.open_time
            updated.event_ticker = snapshot.event_ticker
            # The websocket order book is more precise than the ticker frame:
            # both sides are bids, so yes_ask = 100 - best no bid.
            self._apply_order_book(updated)
            runtime.snapshot = updated
            runtime.last_market_fetch = time.time()
            self.odds_history.add(updated)
            self.recorder and self.recorder.market(runtime.name, updated)

    def _apply_order_book(self, snapshot: MarketSnapshot) -> None:
        """Fold the local order book into the snapshot (asks and bids)."""
        if self.stream is None:
            return
        book = self.stream.books.get(snapshot.ticker)
        if book is None:
            return
        yes_bid, yes_ask = book.yes_bid(), book.yes_ask()
        no_bid, no_ask = book.no_bid(), book.no_ask()
        if yes_bid is not None:
            snapshot.yes_bid = yes_bid
        if yes_ask is not None:
            snapshot.yes_ask = yes_ask
        if no_bid is not None:
            snapshot.no_bid = no_bid
        if no_ask is not None:
            snapshot.no_ask = no_ask

    # -- strategy engine ----------------------------------------------------
    async def evaluate_loop(self) -> None:
        """Run every setup for every asset, as fast as configured."""
        interval = float(self.config.bot("evaluate_interval_seconds", 0.2))
        session = await self.session()
        while self._running:
            try:
                await self.evaluate_once(session)
            except Exception as exc:  # pragma: no cover
                print(f"[engine] error: {exc}")
            await asyncio.sleep(interval)

    async def evaluate_once(self, session: aiohttp.ClientSession) -> None:
        now = time.time()
        if self.state.paused:
            return
        min_minutes = float(self.config.bot("min_minutes_left_to_alert", 1.0))
        # How old the *published* price may be before the engine stops using it.
        max_age = float(self.config.health("stale_after_seconds", 45))

        for name, runtime in self.assets.items():
            runtime.market_open = self.market_is_open(runtime)
            if not runtime.market_open:
                continue
            snapshot = runtime.snapshot
            price = runtime.last_price
            if snapshot is None or price is None:
                continue
            if snapshot.seconds_left is not None and snapshot.seconds_left <= 0:
                await self.close_window(runtime, snapshot, price)
                continue
            if snapshot.minutes_left is None or snapshot.minutes_left < min_minutes:
                continue
            if runtime.last_price_ts and now - runtime.last_price_ts > 30:
                continue  # stale price, do not act on it
            # The exchange publish time is the real age of the price: a feed
            # that stopped updating must not trigger an alert even though we
            # are still receiving (old) prices over the socket.
            published_age = runtime.source.price_age(runtime.last_publish_time, now)
            if published_age is not None and published_age > max_age:
                continue  # published price is too old, do not act on it

            cfg = self.config.asset(name)
            # Liquidity gate: do not alert on a contract nobody trades.
            min_volume = int(self.config.risk("min_contract_volume", 0) or 0)
            if min_volume and snapshot.volume < min_volume:
                continue
            alerts, reasons = evaluate_with_reasons(
                name, cfg, price, snapshot, self.price_history, self.odds_history, now
            )
            self._last_reasons[name] = reasons
            for alert in alerts:
                allowed, notes = await self._run_filters(name, alert, now)
                if not allowed:
                    print(f"[engine:{name}] {alert.setup} blocked by filter: {notes}")
                    continue
                await self.alerter.fire(alert, notes, now)

            await self.alerter.check_take_profits(name, snapshot)

    # -- watch summary ------------------------------------------------------
    async def watch_summary_loop(self) -> None:
        """Log one line per asset: what we watch and why nothing fired.

        A quiet bot is ambiguous: maybe the setup did not trigger, maybe the
        feed is dead, maybe no contract was found. This line answers that.
        The reasons come from the setup evaluators themselves, so they can
        never drift away from the thresholds that actually run.
        """
        interval = float(self.config.logging("watch_summary_s", 60))
        while self._running:
            await asyncio.sleep(max(5.0, interval))
            if interval <= 0:
                continue
            for name, runtime in self.assets.items():
                print(self.watch_summary(name, runtime))

    def watch_summary(self, name: str, runtime: AssetRuntime) -> str:
        """One human-readable line describing the current state of one asset."""
        snapshot = runtime.snapshot
        price = runtime.last_price
        prefix = f"[{name}]"

        if not runtime.market_open:
            return f"{prefix} outside trading hours"
        if snapshot is None:
            return f"{prefix} no contract discovered yet"
        if price is None:
            return f"{prefix} price feed stale (no price yet)"

        target = snapshot.target_price
        parts = [
            f"{prefix} watching {snapshot.ticker}",
            f"price {price:.3f}",
            f"(target {target:.3f})" if target is not None else "(target unknown)",
            f"YES {snapshot.yes_ask}c / NO {snapshot.no_ask}c"
            if snapshot.yes_ask is not None and snapshot.no_ask is not None
            else f"YES {snapshot.yes_ask}c",
            f"{snapshot.minutes_left:.1f} min left" if snapshot.minutes_left is not None else "",
        ]

        # Say which Kalshi path is live: the websocket carries the order book,
        # the REST polling path only carries the quotes.
        if self.stream is not None and self.stream.disabled:
            parts.append("(kalshi: REST polling, websocket disabled)")

        reasons = self._last_reasons.get(name, {})
        if reasons:
            parts.append("| " + " | ".join(f"{setup}: {text}" for setup, text in reasons.items()))
        return " ".join(part for part in parts if part)

    async def _run_filters(self, name: str, alert, now):
        """Run the filter engine of one asset for one alert."""
        engine = self.filter_engines.get(name)
        if engine is None:
            return True, []
        alert_type = f"{alert.setup}_{'buy_yes' if alert.direction == 'YES' else 'buy_no'}"
        session = await self.session()
        return await engine.check(session, alert.direction, alert_type, now)

    async def close_window(self, runtime: AssetRuntime, snapshot: MarketSnapshot,
                           final_price: Optional[float]) -> None:
        """The contract expired - finalise the CSV rows."""
        key = (runtime.name, snapshot.ticker)
        if key in self._closed_windows:
            return
        self._closed_windows.add(key)
        await self.alerter.close_window(runtime.name, snapshot, final_price)
        self.alerter.forget_window(runtime.name, snapshot.ticker)
        runtime.snapshot = None
        print(f"[market:{runtime.name}] window {snapshot.ticker} closed")

    # -- health -------------------------------------------------------------
    async def health_loop(self) -> None:
        stale_after = float(self.config.health("stale_after_seconds", 45))
        notify = bool(self.config.health("notify_on_disconnect", True)) and self.send_telegram
        while self._running:
            await asyncio.sleep(10)
            now = time.time()
            for name, runtime in self.assets.items():
                price_age = None if not runtime.last_price_ts else now - runtime.last_price_ts
                market_age = now - runtime.last_market_fetch
                healthy = True
                lines = []
                if runtime.market_open:
                    if price_age is not None and price_age > stale_after:
                        healthy = False
                        lines.append(f"price feed stale for {int(price_age)}s")
                    # Age of the newest published price, corrected for the
                    # offset between our clock and the exchange clock.
                    publish_age = runtime.source.price_age(
                        runtime.last_publish_time, now
                    )
                    if publish_age is not None and publish_age > stale_after:
                        healthy = False
                        lines.append(
                            f"exchange publish time is {int(publish_age)}s old "
                            "(feed stopped updating)"
                        )
                    if market_age > stale_after * 2:
                        healthy = False
                        lines.append(f"kalshi market data stale for {int(market_age)}s")
                    if runtime.market_error:
                        lines.append(f"last kalshi error: {runtime.market_error[:120]}")
                    # A push-based price source reports its socket state. A
                    # short grace period avoids alarming about the first
                    # seconds after startup or a brief blip.
                    if getattr(runtime.source, "connected", True) is False:
                        since = getattr(runtime.source, "disconnected_since", None)
                        down_for = (now - since) if since else 0.0
                        if down_for > 30:
                            healthy = False
                            lines.append(
                                "price websocket disconnected for "
                                f"{int(down_for)}s"
                                + (f" ({runtime.source.last_error})" if getattr(runtime.source, "last_error", None) else "")
                            )
                        else:
                            lines.append(
                                f"price websocket connecting ({int(down_for)}s)"
                            )
                if healthy and not lines:
                    lines.append(f"last price {runtime.last_price}")
                await self.alerter.health(f"{name} feed", healthy, lines, notify)

    # -- telegram commands --------------------------------------------------
    async def command_loop(self) -> None:
        """Long-poll Telegram for control commands."""
        if not self.telegram.token or self.telegram.chat_id is None:
            print("[telegram] no token/chat id configured - control commands disabled")
            return
        offset = None
        poll = float(self.config.telegram("poll_interval_seconds", 3.0))
        while self._running:
            updates = await self.telegram.get_updates(offset, timeout=20)
            for update in updates:
                offset = update.get("update_id", 0) + 1
                message = update.get("message") or {}
                chat = (message.get("chat") or {}).get("id")
                text = message.get("text", "")
                if chat != self.telegram.chat_id:
                    # Only the configured chat id may control the bot.
                    print(f"[telegram] ignored command from chat {chat}")
                    continue
                reply = self.commands.handle(text, chat)
                if reply:
                    await self.telegram.send(reply, chat)

    # -- main ---------------------------------------------------------------
    def setup_logging(self) -> None:
        """Mirror the console output into a rotating log file.

        Without Telegram the alerts only exist in the log, so this file is
        what you tail: ``Get-Content logs\\bot.log -Wait``.
        """
        target = self.config.logging("log_file", "")
        if not target:
            return
        path = Path(target)
        if not path.is_absolute():
            path = ROOT / path
        path.parent.mkdir(parents=True, exist_ok=True)
        max_mb = float(self.config.logging("log_max_mb", 5) or 5)
        backups = int(self.config.logging("log_backups", 3) or 3)
        handler = RotatingFileHandler(
            path, maxBytes=int(max_mb * 1024 * 1024), backupCount=backups, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logging.getLogger().addHandler(handler)
        logging.getLogger().setLevel(logging.INFO)
        # The bot reports with print(), so tee stdout into the same file.
        if not isinstance(sys.stdout, _Tee):
            sys.stdout = _Tee(sys.stdout, handler)
        print(f"[log] writing to {path} (rotates at {max_mb} MB, keeps {backups} files)")

    async def run(self) -> None:
        self._running = True
        self.setup_logging()
        await self.refresh_schedules()
        session = await self.session()

        self.stream = KalshiStream(
            self.kalshi,
            self.on_market_tick,
            ws_url=str(self.config.kalshi("ws_url", WS_URL)),
        )
        self.stream.start()
        print(f"[kalshi] proxy: {self.kalshi.proxy or 'none (direct connection)'}")

        tasks = [
            asyncio.create_task(self.price_loop(runtime))
            for runtime in self.assets.values()
        ]
        tasks += [
            asyncio.create_task(self.market_loop(runtime))
            for runtime in self.assets.values()
        ]
        tasks.append(asyncio.create_task(self.evaluate_loop()))
        tasks.append(asyncio.create_task(self.health_loop()))
        tasks.append(asyncio.create_task(self.command_loop()))
        tasks.append(asyncio.create_task(self.schedule_refresh_loop()))
        tasks.append(asyncio.create_task(self.watch_summary_loop()))

        print("[bot] running - press Ctrl+C to stop")
        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            pass
        finally:
            self._running = False
            for task in tasks:
                task.cancel()
            if self.stream:
                await self.stream.stop()
            for runtime in self.assets.values():
                # Release any long-lived connection owned by the price source
                # (the Pyth websocket feed).
                await runtime.source.close()
            await self.kalshi.close()
            await self.telegram.close()
            if self.recorder:
                self.recorder.close()
            if self._session:
                await self._session.close()

    async def schedule_refresh_loop(self) -> None:
        """Refresh Pyth's session schedule every 30 minutes."""
        while self._running:
            await asyncio.sleep(1800)
            await self.refresh_schedules()


async def main() -> None:
    config = load_config()
    state = RuntimeState(Path(ROOT / "state" / "runtime_state.json"))
    bot = AlertBot(config, state)
    await bot.run()


if __name__ == "__main__":
    asyncio.run(main())
