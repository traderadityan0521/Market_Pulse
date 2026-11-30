"""Scheduler, publisher and health for an unattended multi-trader deployment.

* Live sessions (EQUS.MINI 1-second bars, OPRA for VIX / implied SPX) run during
  their market hours; historical requests only fill gaps.
* Daily maintenance is automatic: internals universe + prior closes, sector weights,
  Treasury curve, prior-session reference, cache pruning, and a daily retry
  of anything that had been disabled by an error.
* ``Broadcaster``: one snapshot build per push, encoded once, fanned out to
  every connected trader (full payload when history changes, a small tick
  otherwise). Cost per trader is a socket write, not a rebuild.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import timedelta

from . import clock
from .analytics import DayCache, build_snapshot, store_sentiment, tick_view
from .calendar import EconomicCalendar
from .config import Settings
from .feed import MarketFeed
from .rates import RiskFreeCurve
from .store import Store
from .internals import MarketInternals
from .universe import Universe
from .vix import VixEngine, vix_close_at
from .weights import SectorWeights

log = logging.getLogger("equistar.service")


def _encode(event: str, payload: dict) -> bytes:
    body = json.dumps(payload, default=str, separators=(",", ":"))
    return f"event: {event}\ndata: {body}\n\n".encode()


class Broadcaster:
    """Latest encoded snapshot + a condition traders' streams wait on."""

    def __init__(self) -> None:
        self.seq = 0                    # bumps on every publication
        self.full_seq = 0               # bumps when the full payload changed
        self.full: bytes | None = None
        self.tick: bytes | None = None
        self.snapshot: dict | None = None
        self._cond = asyncio.Condition()
        self.clients = 0

    async def publish(self, snapshot: dict, full: bytes | None, tick: bytes) -> None:
        async with self._cond:
            self.snapshot = snapshot
            if full is not None:
                self.full = full
                self.full_seq += 1
            self.tick = tick
            self.seq += 1
            self._cond.notify_all()

    async def wait(self, seen: int, timeout: float) -> int:
        async with self._cond:
            try:
                await asyncio.wait_for(self._cond.wait_for(lambda: self.seq != seen), timeout)
            except asyncio.TimeoutError:
                pass
            return self.seq

    async def wake_all(self) -> None:
        async with self._cond:
            self._cond.notify_all()


class DashboardService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.store = Store(settings.db_path)
        self.weights = SectorWeights(settings, self.store)
        self.universe = Universe(settings, self.store, self.weights)
        self.rates = RiskFreeCurve(self.store, settings.risk_free_rate)
        self.feed = MarketFeed(settings, self.store, self.universe)
        self.calendar = EconomicCalendar(settings, self.store)
        self.vix = VixEngine(settings, self.store, lambda: self.feed.client, rates=self.rates)
        self.internals = MarketInternals(settings, self.store)
        self.cache = DayCache(self.store, settings.dataset, settings.reference_dataset)
        self.broadcaster = Broadcaster()
        self.started_at = time.time()
        self.closing = False
        self._stop = asyncio.Event()
        self._tasks: dict[str, asyncio.Task] = {}
        self._loop_task: asyncio.Task | None = None
        self._publisher_task: asyncio.Task | None = None
        self._last_client = 0.0
        self._calendar_at = float("-inf")
        self._daily_tasks_at: dict[str, float] = {}
        self._bootstrapped_for: str | None = None
        self._bootstrap_retry_at = 0.0
        self._vix_bootstrapped_for: str | None = None
        self._day: str | None = None
        self._publish_key: tuple | None = None
        self._full_key: tuple | None = None
        self._last_build_ms = 0.0
        self._last_publish = 0.0
        self._heartbeat = time.monotonic()
        self._clock_warned = False
        self._ntp_at = float("-inf")
        self._ntp_failed = False

    # ---------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        self._loop_task = asyncio.create_task(self._loop(), name="equistar-scheduler")
        self._publisher_task = asyncio.create_task(self._publisher(), name="equistar-publisher")

    async def stop(self) -> None:
        """Bounded, parallel shutdown: never blocks Ctrl+C for long."""
        self.closing = True
        self._stop.set()
        await self.broadcaster.wake_all()   # let every trader stream end now
        tasks = [t for t in (self._loop_task, self._publisher_task, *self._tasks.values()) if t]
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await asyncio.wait_for(task, timeout=1.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
        try:
            await asyncio.wait_for(asyncio.gather(
                asyncio.to_thread(self.feed.live.stop),
                asyncio.to_thread(self.vix.stop),
                asyncio.to_thread(self.internals.stop),
                return_exceptions=True,
            ), timeout=6.0)
        except asyncio.TimeoutError:
            log.warning("live sessions did not stop within 6 s; exiting anyway")
        try:
            self.store.close()
        except Exception:
            pass
        log.info("dashboard service stopped")

    def pipelines(self) -> dict:
        """Live ingestion health: queue depth, queue latency, throughput."""
        return {"equities": self.feed.live.metrics(), "opra": self.vix.metrics(),
                "internals": self.internals.metrics()}

    def touch(self) -> None:
        """A trader is watching; keep the historical fallback warm."""
        self._last_client = time.monotonic()

    # ------------------------------------------------------------------ publish
    def _change_key(self) -> tuple:
        """Cheap (no I/O): evaluated every 50 ms by the publisher."""
        live = self.feed.live.state
        return (self.store.version, self.vix.state.version, self.vix.state.status,
                live.get("status"), live.get("message"), live.get("replaying"),
                self.feed.status_key(), self.feed.reference_source,
                self.calendar.version, self.weights.version, self.universe.version,
                self.internals.status, clock.now_et().strftime("%H:%M"))

    def _build(self) -> dict:
        started = time.perf_counter()
        snap = build_snapshot(
            self.settings, self.store, self.feed.state, self.calendar.payload(),
            self.vix.snapshot(), self.weights.current(), self.pipelines(),
            spx=self.vix.spx_snapshot(),
            symbols=self.universe.symbols, cache=self.cache, market_internals=self.internals.snapshot,
            extra={"viewers": self.broadcaster.clients,
                   "universe": self.universe.describe(),
                   "rates": {"source": self.rates.source,
                             "r30": round(self.rates.rate(30) * 100, 3)}},
        )
        store_sentiment(self.store, snap)   # minute history for the 5-minute change
        self._last_build_ms = (time.perf_counter() - started) * 1000
        return snap

    def _full_key_of(self, snap: dict) -> tuple:
        """The full payload is re-sent only when history or structure changed."""
        return (snap["day"], snap.get("latest_ts"), snap["session"]["state"],
                self.calendar.version, self.weights.version, self.universe.version,
                snap.get("reference"))

    def _live_offset(self) -> float | None:
        offsets = [o for o in (self.feed.live.pipeline.clock_offset,
                               self.vix.pipeline.clock_offset,
                               self.internals.pipeline.clock_offset) if o is not None]
        return min(offsets) if offsets else None

    def _apply_offset(self, offset: float, source: str) -> None:
        clock.set_offset(offset)
        if abs(offset) > 1.0 and not self._clock_warned:
            self._clock_warned = True
            log.warning("this machine's clock is %+.1f s off exchange time (%s); the dashboard "
                        "compensates, but please enable Windows time sync (Settings > Time > "
                        "Sync now)", offset, source)

    def _sync_clock(self) -> None:
        """Align all timing with the exchange clock (see clock.set_offset).

        Live gateway timestamps are the reference while a session runs; before
        that (startup, pre-market) an NTP check keeps the first connection of
        the day on exchange time.
        """
        offset = self._live_offset()
        if offset is not None:
            self._apply_offset(offset, "Databento gateway")

    async def _sync_clock_ntp(self) -> None:
        offset = await asyncio.to_thread(clock.ntp_offset)
        if offset is None:
            if not self._ntp_failed:
                self._ntp_failed = True
                log.warning("time servers unreachable (UDP 123); exchange time is taken from "
                            "the Databento gateway once a live session runs")
            return
        self._ntp_failed = False
        if self._live_offset() is None:      # the gateway measurement, when present, wins
            self._apply_offset(offset, "NTP")
            log.info("clock check (NTP): this machine is %+.3f s off true time", offset)

    async def _publisher(self) -> None:
        """Push as soon as new data lands: the change key is checked every 50 ms
        and a snapshot is built when it moved, at most once per PUSH_SECONDS."""
        last_build = float("-inf")
        while not self._stop.is_set():
            try:
                self._sync_clock()
                key = self._change_key()
                now = time.monotonic()
                stale = now - self._last_publish > 15                 # header clock, viewers
                changed = key != self._publish_key or stale or self.broadcaster.full is None
                if changed and now - last_build >= self.settings.push_seconds:
                    last_build = now
                    snap = await asyncio.to_thread(self._build)
                    full_key = self._full_key_of(snap)
                    full = None
                    if full_key != self._full_key or self.broadcaster.full is None:
                        full = _encode("full", {**snap, "kind": "full"})
                        self._full_key = full_key
                    tick = _encode("tick", tick_view(snap))
                    await self.broadcaster.publish(snap, full, tick)
                    self._publish_key = key
                    self._last_publish = time.monotonic()
            except Exception:
                log.exception("snapshot publish failed")
            await asyncio.sleep(0.05)

    async def latest(self) -> dict:
        """Latest snapshot (REST); builds one if the publisher has not yet."""
        self.touch()
        if self.broadcaster.snapshot is None:
            return await asyncio.to_thread(self._build)
        return self.broadcaster.snapshot

    # ------------------------------------------------------------------- health
    def health(self) -> dict:
        """Liveness + readiness for monitors / auto-restart."""
        now = time.monotonic()
        info = clock.session()
        feed_state = self.feed.state.get(self.settings.dataset, {})
        problems = []
        if now - self._heartbeat > 30:
            problems.append("scheduler loop stalled")
        if self.broadcaster.snapshot is not None and now - self._last_publish > 60:
            problems.append("publisher stalled")
        if not self.settings.has_key:
            problems.append("API key missing")
        if info["state"] == "open" and self.settings.live and self.settings.has_key:
            tick_age = clock.true_time() - (self.feed.last_tick or 0)
            minutes_in = (clock.now_et() - info["open_at"]).total_seconds() / 60
            if minutes_in > 3 and tick_age > 180 and feed_state.get("source") != "historical":
                problems.append(f"no live trade for {tick_age:.0f}s during the session")
        return {
            "ok": not problems,
            "problems": problems,
            "session": info["state"],
            "uptime_s": round(time.time() - self.started_at),
            "clock_offset_s": round(clock.offset(), 3),
            "viewers": self.broadcaster.clients,
            "build_ms": round(self._last_build_ms, 1),
            "feed": self.feed.state,
            "vix": {k: v for k, v in self.vix.snapshot().items() if k != "detail"},
            "spx": {k: v for k, v in self.vix.spx_snapshot().items() if k != "detail"},
            "internals": self.internals.snapshot(clock.now_et().date()),
            "pipelines": self.pipelines(),
            "universe": self.universe.describe(),
            "rates": {"source": self.rates.source, "r30": self.rates.rate(30)},
            "weights": {k: v for k, v in self.weights.current().items() if k != "weights"},
            "usage": self.store.usage_get(clock.now_et().date().isoformat()),
        }

    # ---------------------------------------------------------------- scheduler
    async def _loop(self) -> None:
        while not self._stop.is_set():
            self._heartbeat = time.monotonic()
            try:
                await self._tick()
            except Exception:  # never let the scheduler die
                log.exception("scheduler tick failed")
            await asyncio.sleep(1.0)

    def _background(self, name: str, coro_fn, *args) -> None:
        """Run a slow job once at a time, never blocking the scheduler."""
        task = self._tasks.get(name)
        if task is not None and not task.done():
            return
        self._tasks[name] = asyncio.create_task(coro_fn(*args), name=f"equistar-{name}")

    def _session_window(self) -> bool:
        """Equities live window: WARMUP_SECONDS before the open to the close + grace.

        Connecting before the open means the first regular-session second is
        streamed with no connection delay (pre-open bars are ignored by the
        price feed and only set reference prices for TICK). Once the sessions
        run, a clock correction of a few seconds cannot stop them again.
        """
        now = clock.now_et()
        day = now.date()
        if not clock.is_trading_day(day):
            return False
        start = clock.session_open(day) - timedelta(seconds=self.settings.warmup_seconds)
        if self.feed.live.running or self.internals.running:
            start -= timedelta(minutes=5)          # hysteresis
        end = clock.session_close(day) + timedelta(minutes=self.settings.close_grace_minutes)
        return start <= now <= end

    def _options_window(self) -> bool:
        """SPX options regular hours: 09:30 to 16:15 (13:15 on early closes) + 1 min.

        The session thread starts during the warm-up; its plan subscribes at
        09:30:00 exactly (re-planned every 0.5 s), so no time is lost connecting."""
        now = clock.now_et()
        if not clock.is_trading_day(now.date()):
            return False
        start = clock.session_open(now.date()) - timedelta(seconds=self.settings.warmup_seconds)
        if self.vix.running:
            start -= timedelta(minutes=5)          # hysteresis
        return start <= now <= vix_close_at(now.date()) + timedelta(minutes=1)

    @staticmethod
    def _phase_tag() -> str:
        now = clock.now_et()
        if now < clock.session_open(now.date()):
            phase = "pre"
        elif now < clock.session_close(now.date()) + timedelta(minutes=1):
            phase = "day"
        elif now < vix_close_at(now.date()) + timedelta(minutes=1):
            phase = "spx-closed"
        else:
            phase = "post"
        return f"{now.date().isoformat()}:{phase}"

    def _daily_maintenance(self, today) -> None:
        """New day: prune caches, retry anything an error had disabled."""
        first = today
        for _ in range(self.settings.prior_sessions):
            first = clock.previous_trading_day(first)
        daily_start, _ = self.feed._daily_window(today)
        self.store.prune_bars(bars_before=clock.session_open(first),
                              daily_before=daily_start.date())
        keep = (today - timedelta(days=30)).isoformat()
        for prefix in (f"daily:{self.settings.reference_dataset}:", "vix:close:", "spx:close:"):
            self.store.meta_prune(prefix, keep)
        # errors that disabled a feed get a fresh chance every day (no human needed)
        if self.feed.live_disabled or self.vix.disabled or self.internals.disabled:
            log.info("daily retry of previously disabled feeds")
        self.feed.live_disabled = False
        self.feed.live.connection.disabled = False
        self.vix.disabled = False
        self.vix.connection.disabled = False
        self.internals.connection.disabled = False
        # (the TICK / sentiment minute series live in the bars table: pruned above)

    async def _job(self, fn, *args, **kwargs) -> object:
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except Exception:
            log.exception("background job %s failed", getattr(fn, "__name__", fn))
            return None

    async def _refresh_reference_data(self) -> None:
        """Weights -> Treasury curve -> internals universe and prior closes."""
        if self.weights.due():
            await self._job(self.weights.refresh)
        if self.rates.due():
            await self._job(self.rates.refresh)
        if self.settings.tick_enabled and self.settings.has_key and self.internals.due():
            changed = await self._job(self.internals.refresh, self.feed)
            rebuild = self.internals.take_rebuild()
            if self.internals.running and (changed or rebuild):
                # new listings or prior closes while streaming: reconnect, which
                # rebuilds the session (A/D, volume, TICK) with them
                await asyncio.to_thread(self.internals.stop)

    async def _run_vix_bootstrap(self, tag: str) -> None:
        if await self._job(self.vix.bootstrap):
            self._vix_bootstrapped_for = tag

    async def _run_feed_bootstrap(self, day: str) -> None:
        if await self._job(self.feed.bootstrap):
            self._bootstrapped_for = day
        self._bootstrap_retry_at = time.monotonic() + 120

    async def _tick(self) -> None:
        mono = time.monotonic()
        today = clock.now_et().date()

        if self._day != today.isoformat():
            await self._job(self._daily_maintenance, today)
            self._day = today.isoformat()

        # exchange time before any live session: NTP at startup, then every 30 min
        # while no gateway measurement exists (it is the reference once one does)
        if mono - self._ntp_at > 1800 and self._live_offset() is None:
            self._ntp_at = mono
            self._background("clock", self._sync_clock_ntp)

        if mono - self._calendar_at > 300:
            self._calendar_at = mono
            self._background("calendar", self._job, self.calendar.refresh)

        # weights / Treasury curve / internals universe: daily, retried every 30 min
        tick_due = self.settings.tick_enabled and self.internals.due()
        if (self.weights.due() or self.rates.due() or tick_due) and \
                mono - self._daily_tasks_at.get("reference", float("-inf")) > 1800:
            self._daily_tasks_at["reference"] = mono
            self._background("reference", self._refresh_reference_data)

        if not self.settings.has_key:
            return  # nothing to fetch without a key

        # live sessions first: they replay what they missed from the cache
        if self._session_window():
            if not self.feed.live.running and not self.feed.live_disabled:
                await asyncio.to_thread(self.feed.live.start)
        elif self.feed.live.running:
            await asyncio.to_thread(self.feed.live.stop)

        # NYSE / Nasdaq internals: own live session over the cash session (+ warm-up, grace)
        if self.settings.tick_enabled and self.settings.live:
            if self._session_window():
                if not self.internals.running and not self.internals.disabled and self.internals.symbols:
                    await asyncio.to_thread(self.internals.start)
            elif self.internals.running:
                await asyncio.to_thread(self.internals.stop)

        if self.settings.vix_enabled:
            if self._options_window():
                if not self.vix.running and not self.vix.disabled:
                    await asyncio.to_thread(self.vix.start)
            elif self.vix.running:
                await asyncio.to_thread(self.vix.stop)
            tag = self._phase_tag()
            if self._vix_bootstrapped_for != tag and not self.vix.disabled:
                self._background("vix-bootstrap", self._run_vix_bootstrap, tag)

        # historical backfill of the session on screen: once per day, retried
        if self._bootstrapped_for != today.isoformat() and mono >= self._bootstrap_retry_at:
            self._background("feed-bootstrap", self._run_feed_bootstrap, today.isoformat())
        elif self._bootstrapped_for == today.isoformat():
            await asyncio.to_thread(self.feed.ensure_daily)

        if not self._session_window() or self._bootstrapped_for != today.isoformat():
            return
        if mono - self._last_client > self.settings.idle_timeout_seconds and not self.feed.live_active:
            return  # nobody watching and no live socket: spend nothing
        if mono - self.feed.last_poll < self.settings.poll_seconds:
            return
        await asyncio.to_thread(self.feed.poll)
