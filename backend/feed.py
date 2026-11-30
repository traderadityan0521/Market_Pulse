"""Databento market data: EQUS.MINI live + historical, EQUS.SUMMARY reference.

Architecture
------------
* **Live** (Standard plan): one persistent gateway session subscribed to
  ``ohlcv-1s`` for the whole universe. Every second's bar is folded into the
  1-minute candle it belongs to, so prices, candles and internals move every
  second instead of once a minute. Aggregation is keyed by second, so a replay
  after a reconnect rebuilds a minute exactly instead of double counting it.
* **Intraday replay**: when the socket attaches mid-session it replays from the
  newest cached minute (or the open), so there is never a hole.
* **Historical**: backfills the session at start-up and, whenever the live
  socket is down, polls the incremental tail. EQUS.MINI historical intraday is
  released ~10 minutes behind, and the UI says so.
* **Prior session reference**: official consolidated open/high/low/close from
  ``EQUS.SUMMARY`` ``ohlcv-1d`` (what TradingView shows). EQUS.MINI's own daily
  bar is a UTC day including extended hours, which gives a wrong prior close.
  If the reference is unavailable the prior session is derived from EQUS.MINI
  regular-hours minute bars instead.
"""

from __future__ import annotations

import logging
import threading
import time
import warnings
from datetime import date, datetime, timedelta, timezone

import pandas as pd

# The Databento SDK still calls DataFrame.set_index(inplace=True), which pandas
# 3.x flags on every request. Harmless, but it floods the console. Importing
# the SDK installs an "always show DeprecationWarning" filter at the front of
# the list, so ours must be registered after that import to take precedence.
try:
    import databento as _databento  # noqa: F401
except ImportError:  # pragma: no cover
    pass
warnings.filterwarnings("ignore", message=r".*inplace keyword in DataFrame\.set_index")

from . import clock
from .config import Settings, clean_api_key
from .store import Store

log = logging.getLogger("equistar.feed")

# Uncompressed DBN size per record, used only for the on-screen cost estimate.
RECORD_BYTES = {"ohlcv-1s": 56, "ohlcv-1m": 56, "ohlcv-1d": 72}

# Databento problems that retrying will not fix: stop asking for a while.
PERMANENT_HINTS = (
    "401", "403", "auth_authentication_failed", "auth_invalid", "invalid api key",
    "authentication failed", "cram authentication", "entitle", "licen",
    "permission", "unknown dataset", "invalid dataset",
)
HISTORICAL_COOLDOWN = 1800.0   # seconds before historical retries after a permanent error
LIVE_BACKOFF_MAX = 60.0        # seconds between live reconnect attempts
PRICE_SCALE = 1_000_000_000.0  # Databento fixed-point prices are 1e-9
UNDEF_PRICE = 9_223_372_036_854_775_807
FLUSH_SECONDS = 0.1            # live -> SQLite write cadence (only when bars changed)


class FeedError(RuntimeError):
    pass


def _epoch_seconds(values) -> list[int]:
    """UTC epoch seconds, independent of pandas' datetime resolution."""
    stamps = pd.to_datetime(values, utc=True)
    base = pd.Timestamp("1970-01-01", tz="UTC")
    return [int(x) for x in ((stamps - base).dt.total_seconds() // 1)]


def friendly_error(exc: Exception, settings: Settings | None = None) -> str:
    text = f"{type(exc).__name__}: {exc}"
    if settings is not None and settings.api_key:
        text = text.replace(settings.api_key, "[redacted]")
    low = text.lower()
    if ("401" in low or "auth_authentication_failed" in low or "invalid api key" in low
            or "authentication failed" in low):
        if settings is None:
            return "Databento rejected the API key (check DATABENTO_API_KEY)"
        return (
            f"Databento rejected the API key {settings.key_report()} - compare it with "
            f"the key that works elsewhere, fix .env and restart"
        )
    if "403" in low or "entitle" in low or "licen" in low or "permission" in low:
        return "This dataset is not included in the Databento plan/licence"
    if "429" in low or ("rate" in low and "limit" in low):
        return "Databento rate limit hit, backing off"
    if "504" in low or "timed out" in low:
        return "Databento gateway timed out, retrying"
    return " ".join(text.split())[:200]


def _is_permanent(exc: Exception) -> bool:
    low = f"{type(exc).__name__}: {exc}".lower()
    return any(hint in low for hint in PERMANENT_HINTS)


def _scaled(value) -> float:
    """Databento live records carry fixed-point 1e-9 prices."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if number >= UNDEF_PRICE:
        return 0.0
    return number / PRICE_SCALE if abs(number) > 1e6 else number


def _symbol_of(record) -> str | None:
    """Best-effort raw symbol on a decoded DBN record (bytes or str)."""
    raw = getattr(record, "symbol", None)
    if isinstance(raw, (bytes, bytearray)):
        try:
            return raw.decode().strip("\x00") or None
        except UnicodeDecodeError:
            return None
    if isinstance(raw, str) and raw:
        return raw
    return None


# --------------------------------------------------------------------------- #
# 1-second -> 1-minute aggregation
# --------------------------------------------------------------------------- #
class MinuteAggregator:
    """Folds 1-second OHLCV bars into 1-minute rows.

    Seconds are stored by timestamp, so receiving the same second twice (live
    replay after a reconnect) overwrites instead of double counting volume.
    """

    KEEP_SECONDS = 300  # minutes older than this behind the newest are final

    def __init__(self, dataset: str) -> None:
        self.dataset = dataset
        self._buckets: dict[tuple[str, int], dict[int, tuple]] = {}
        self._dirty: set[tuple[str, int]] = set()
        self.newest = 0

    def reset(self) -> None:
        self._buckets.clear()
        self._dirty.clear()
        self.newest = 0

    def add(self, symbol: str, ts: int, o: float, h: float, l: float, c: float, v: float) -> None:
        minute = ts - ts % 60
        key = (symbol, minute)
        self._buckets.setdefault(key, {})[ts] = (o, h, l, c, v)
        self._dirty.add(key)
        if ts > self.newest:
            self.newest = ts

    def drain(self) -> list[tuple]:
        rows: list[tuple] = []
        for key in self._dirty:
            seconds = self._buckets.get(key)
            if not seconds:
                continue
            ordered = [seconds[t] for t in sorted(seconds)]
            rows.append((
                self.dataset, key[0], key[1],
                ordered[0][0],
                max(s[1] for s in ordered),
                min(s[2] for s in ordered),
                ordered[-1][3],
                float(sum(s[4] for s in ordered)),
            ))
        self._dirty.clear()
        horizon = self.newest - self.KEEP_SECONDS
        for key in [k for k in self._buckets if k[1] < horizon]:
            del self._buckets[key]
        return rows


class LiveStream:
    """Real-time EQUS.MINI ohlcv-1s: gateway -> receiver -> queue -> worker.

    The SDK callback only enqueues (see ``pipeline.py``); the worker folds each
    1-second bar into its 1-minute candle and flushes dirty minutes to SQLite in
    one transaction every 0.25 s.
    """

    def __init__(self, feed: "MarketFeed") -> None:
        from .pipeline import LiveConnection, Pipeline

        self.feed = feed
        self.settings = feed.settings
        self.store = feed.store
        self._lock = threading.RLock()
        self.aggregator = MinuteAggregator(self.settings.dataset)
        self._names: dict[int, str] = {}
        self._bounds: tuple[int, int, str] | None = None
        self._pending_records = 0
        self._usage_bytes = 0
        self._usage_at = time.monotonic()
        self.pipeline = Pipeline("equities", self._process, self._flush, tick_seconds=FLUSH_SECONDS)
        self.connection = LiveConnection(
            "EQUS.MINI", clean_api_key(self.settings.api_key), self.pipeline, self._plan,
            self._on_connection_state, _is_permanent,
            lambda exc: friendly_error(exc, self.settings),
            stall_seconds=self.settings.stall_seconds, max_queue=self.settings.max_queue,
        )
        self._state = {
            "status": "idle",
            "message": "Live stream idle",
            "connected": False,
            "replaying": False,
            "reconnects": 0,
            "updated": None,
        }

    # ------------------------------------------------------------------ state
    @property
    def state(self) -> dict:
        with self._lock:
            return dict(self._state)

    @property
    def running(self) -> bool:
        return self.connection.running

    @property
    def connected(self) -> bool:
        with self._lock:
            return bool(self._state["connected"])

    def metrics(self) -> dict:
        return self.pipeline.metrics()

    def _on_connection_state(self, status: str, message: str) -> None:
        if status == "ok":
            self._set("ok", "Live · connected to the Databento gateway", connected=True)
        elif status == "error":
            self._set("error", message, connected=False, reconnect=True)
            if self.connection.disabled:
                self.feed.live_disabled = True
        else:
            self._set("idle", "Live stream stopped", connected=False)

    def _set(self, status: str, message: str, *, connected: bool | None = None,
             reconnect: bool = False, replaying: bool | None = None) -> None:
        with self._lock:
            self._state.update(status=status, message=message[:240])
            if connected is not None:
                self._state["connected"] = connected
            if replaying is not None:
                self._state["replaying"] = replaying
            if reconnect:
                self._state["reconnects"] += 1
            self._state["updated"] = clock.now_et().isoformat(timespec="seconds")

    # ---------------------------------------------------------------- control
    def start(self) -> None:
        if not self.settings.live:
            self._set("idle", "Live stream disabled (LIVE=false)", connected=False)
            return
        if not self.settings.has_key:
            self._set("error", "DATABENTO_API_KEY is missing", connected=False)
            self.feed.live_disabled = True
            return
        if self.running:
            return
        self.connection.start()

    def stop(self) -> None:
        self.connection.stop()   # also drains + flushes the worker
        with self._lock:
            self._state.update(status="idle", message="Live stream stopped", connected=False)

    # ------------------------------------------------------------------ thread
    def replay_start(self, now: datetime | None = None) -> datetime | None:
        """Replay from the newest complete cached minute (or the open)."""
        if not self.settings.live_replay:
            return None
        info = clock.session(now)
        if not info.get("is_trading_day") or info["state"] not in {"open", "post"}:
            return None
        open_at: datetime = info["open_at"]
        symbols = self.feed.universe.symbols
        newest = self.store.newest_by_symbol(self.settings.dataset, symbols,
                                             int(open_at.timestamp()))
        if len(newest) < len(symbols):
            return open_at.astimezone(timezone.utc)   # a symbol has no bars today yet
        # replay from the oldest "newest minute": that minute is rebuilt from
        # its seconds, everything after it is re-sent, nothing is skipped
        return datetime.fromtimestamp(min(newest.values()), tz=timezone.utc)

    def _plan(self):
        """Called on every (re)connect: replay from the cache so nothing is missed."""
        from .pipeline import Subscription

        replay_from = self.replay_start()
        with self._lock:
            self._state["replaying"] = replay_from is not None
        symbols = list(self.feed.universe.symbols)
        log.info("live stream connecting (%s ohlcv-1s, %d symbols, replay from %s)",
                 self.settings.dataset, len(symbols),
                 replay_from.astimezone(clock.ET).strftime("%H:%M") if replay_from else "-")
        return self.settings.dataset, [Subscription("ohlcv-1s", symbols, replay_from)]

    def _bounds_for(self, ts: int) -> tuple[int, int, str]:
        """Regular-session [09:30, close) of the record's ET day (cached)."""
        day_key = datetime.fromtimestamp(ts, tz=clock.ET).date().isoformat()
        if self._bounds is None or self._bounds[2] != day_key:
            d = date.fromisoformat(day_key)
            self._bounds = (
                int(clock.session_open(d).timestamp()),
                int(datetime.combine(d, clock.close_time(d), tzinfo=clock.ET).timestamp()),
                day_key,
            )
        return self._bounds

    def _process(self, records: list) -> None:
        """Worker thread: fold a batch of 1-second bars into minute candles."""
        agg, names = self.aggregator, self._names
        for record in records:
            if getattr(record, "open", None) is None:
                symbol = getattr(record, "stype_in_symbol", None)
                if symbol:  # SymbolMappingMsg
                    names[int(record.instrument_id)] = str(symbol)
                continue
            symbol = names.get(int(record.instrument_id)) or _symbol_of(record)
            if not symbol:
                continue
            ts = int(record.ts_event) // 1_000_000_000
            lo, hi, _ = self._bounds_for(ts)
            if not (lo <= ts < hi):
                continue
            close = _scaled(record.close)
            if not close:
                continue
            agg.add(symbol, ts, _scaled(record.open) or close, _scaled(record.high) or close,
                    _scaled(record.low) or close, close, float(record.volume or 0))
            self._pending_records += 1

    def _flush(self) -> None:
        """Worker tick (4x/s): one SQLite transaction for all dirty minutes."""
        rows = self.aggregator.drain()
        if rows:
            self.store.upsert_bars(rows)
            self.feed.note_live_records(0, self.aggregator.newest)
            self._usage_bytes += self._pending_records * RECORD_BYTES["ohlcv-1s"]
            self._pending_records = 0
            with self._lock:
                if self._state.get("replaying") and clock.true_time() - self.aggregator.newest < 5:
                    self._state["replaying"] = False
        # usage meter: write every 30 s, not on every flush
        if self._usage_bytes and time.monotonic() - self._usage_at > 30:
            self.store.usage_add(clock.now_et().date().isoformat(), 0, self._usage_bytes, 0.0)
            self._usage_bytes = 0
            self._usage_at = time.monotonic()


# --------------------------------------------------------------------------- #
# Feed
# --------------------------------------------------------------------------- #
class _StaticUniverse:
    """Fallback when no live Universe is wired in (tools, tests)."""

    def __init__(self, settings: Settings) -> None:
        self.symbols = settings.symbols
        self.digest = "static"


class MarketFeed:
    """EQUS.MINI live + historical tails, EQUS.SUMMARY prior-session reference."""

    def __init__(self, settings: Settings, store: Store, universe=None) -> None:
        self.settings = settings
        self.store = store
        self.universe = universe or _StaticUniverse(settings)
        self._lock = threading.RLock()
        self._client = None
        self._unit_prices: dict[tuple[str, str], float] = {}
        self._unit_prices_day: str | None = None
        self.historical_delay_min: float | None = None   # measured, not assumed
        self.live = LiveStream(self)
        self.live_disabled = False
        self._range_cache: dict[tuple[str, str], tuple[float, datetime]] = {}
        self._backoff_until = 0.0
        self._backoff_attempt = 0
        self._quiet_until = 0.0
        self._daily_retry_at = 0.0
        self._daily_done: set[str] = set()
        self._last_poll = 0.0
        self._last_live_record = 0.0
        self.last_tick = 0.0        # epoch seconds of the newest live second (bar end)
        self._requests = 0
        self._last_error: str | None = None
        self._last_success: str | None = None
        self._status = "idle"
        self._message = "Waiting for the cash session"
        self._source: str | None = None
        self.reference_source: str | None = None   # "official" | "derived"
        self.last_sync_failed = False

    # --------------------------------------------------------------- helpers
    @property
    def last_poll(self) -> float:
        return self._last_poll

    @property
    def dataset(self) -> str:
        return self.settings.dataset

    @property
    def live_active(self) -> bool:
        return self.live.connected

    @property
    def client(self):
        with self._lock:
            if self._client is not None:
                return self._client
            if not self.settings.has_key:
                raise FeedError("No Databento API key configured (DATABENTO_API_KEY)")
            try:
                import databento as db
            except ImportError as exc:  # pragma: no cover
                raise FeedError("The 'databento' package is not installed") from exc
            # NOTE: the Historical client's parameter is ``key`` (not ``api_key``).
            self._client = db.Historical(key=clean_api_key(self.settings.api_key))
            return self._client

    def note_live_records(self, count: int, newest_ts: int) -> None:
        self._last_live_record = time.monotonic()
        if newest_ts:
            self.last_tick = max(self.last_tick, float(newest_ts) + 1.0)
        self._last_success = clock.now_et().isoformat(timespec="seconds")
        nbytes = int(count * RECORD_BYTES["ohlcv-1s"])
        # Live bandwidth is covered by the plan: bytes are tracked, not billed.
        if nbytes:
            self.store.usage_add(clock.now_et().date().isoformat(), 0, nbytes, 0.0)

    def status_key(self) -> tuple:
        """Historical-path status, without the I/O of ``state`` (change detection)."""
        with self._lock:
            return self._status, self._message, self._source

    def _set(self, status: str, message: str, source: str | None = None) -> None:
        self._status = status
        self._message = message
        if source:
            self._source = source

    def _unit_price(self, dataset: str, schema: str) -> float:
        """USD/GB from Databento's own price list (free call, cached daily)."""
        override = self.settings.cost_per_gb.get(dataset)
        if override is not None:
            return override
        today = clock.now_et().date().isoformat()
        if self._unit_prices_day != today:
            self._unit_prices, self._unit_prices_day = {}, today
        key = (dataset, schema)
        if key not in self._unit_prices:
            price = 0.0
            try:
                for entry in self.client.metadata.list_unit_prices(dataset=dataset):
                    if entry.get("mode") == "historical":
                        price = float((entry.get("unit_prices") or {}).get(schema, 0.0))
            except Exception as exc:  # meter only: never fail a fetch over it
                log.debug("unit price lookup failed: %s", exc)
            self._unit_prices[key] = price
        return self._unit_prices[key]

    def _record_usage(self, n_records: int, schema: str, dataset: str | None = None) -> None:
        dataset = dataset or self.dataset
        nbytes = int(n_records * RECORD_BYTES.get(schema, 64))
        cost = nbytes / 1e9 * self._unit_price(dataset, schema)
        self.store.usage_add(clock.now_et().date().isoformat(), 1, nbytes, cost)

    def resolve_symbols(self, symbols) -> set[str]:
        """Which raw symbols Databento can stream on the equities dataset."""
        symbols = [s for s in dict.fromkeys(symbols) if s]
        if not symbols:
            return set()
        # Window = the previous trading day only (end is exclusive). Including
        # today makes Databento flag *every* symbol "partial" until today's data
        # is published, which would wrongly reject them all.
        today = clock.now_et().date()
        start = clock.previous_trading_day(today)
        missing: set[str] = set()
        for i in range(0, len(symbols), 1000):           # request size limit
            result = self.client.symbology.resolve(
                dataset=self.dataset, symbols=symbols[i:i + 1000], stype_in="raw_symbol",
                stype_out="instrument_id", start_date=start.isoformat(),
                end_date=today.isoformat(),
            )
            # the gateway upper-cases symbols in its reply
            missing |= {str(s).upper() for s in result.get("not_found") or []}
        return {s for s in symbols if s.upper() not in missing}

    def _range_end(self, max_age: float = 60.0, *, dataset: str | None = None,
                   schema: str | None = None) -> datetime:
        """Newest timestamp the historical gateway will release (free call)."""
        dataset = dataset or self.dataset
        key = (dataset, schema or "")
        cached = self._range_cache.get(key)
        if cached and time.monotonic() - cached[0] < max_age:
            return cached[1]
        try:
            info = self.client.metadata.get_dataset_range(dataset=dataset)
            raw = None
            if isinstance(info, dict):
                if schema:
                    raw = ((info.get("schema") or {}).get(schema) or {}).get("end")
                raw = raw or info.get("end")
            if not raw:
                raise FeedError(f"No data range reported for {dataset}")
            ts = pd.Timestamp(raw)
            if ts.tzinfo is None:
                ts = ts.tz_localize("UTC")
            end = ts.floor("s").to_pydatetime()
        except Exception:
            if cached:
                log.warning("dataset range failed for %s, using cached value", dataset)
                return cached[1]
            raise
        self._range_cache[key] = (time.monotonic(), end)
        if dataset == self.dataset and not schema and clock.session()["state"] == "open":
            # how far behind real time the historical gateway is, right now
            delay = (clock.utc_now() - end).total_seconds() / 60.0
            self.historical_delay_min = round(max(delay, 0.0), 1)
        return end

    @property
    def delay_text(self) -> str:
        if self.historical_delay_min is None:
            return "historical (delayed)"
        return f"historical, ~{self.historical_delay_min:.0f}-minute delay"

    def _lag_minutes(self) -> float | None:
        last = self.store.last_ts(self.dataset, self.universe.symbols)
        if last is None:
            return None
        now_ts = clock.true_time()
        return round(max(now_ts - last, 0.0) / 60.0, 1)

    # ------------------------------------------------------------------ state
    @property
    def state(self) -> dict:
        """Per-dataset view used by the API and the snapshot (one dataset)."""
        with self._lock:
            status, message, source = self._status, self._message, self._source
            requests, success = self._requests, self._last_success
        live = self.live.state
        if live["status"] == "ok":
            status, source = "ok", "live"
            stale = (time.monotonic() - self._last_live_record) > 30 if self._last_live_record else False
            if live.get("replaying"):
                message = "Live stream · replaying the session to catch up"
            elif stale:
                message = "Live stream · connected, waiting for trades"
            else:
                message = "Live stream · real-time 1-second updates"
        elif live["status"] == "error":
            source = "historical"
            if status in {"ok", "waiting"}:
                status = "degraded"
            message = f"Live unavailable ({live['message']}) · {self.delay_text}"
        return {
            self.dataset: {
                "dataset": self.dataset,
                "status": status,
                "message": message[:240],
                "source": source,
                "last_success": success,
                "lag_minutes": self._lag_minutes(),
                "last_tick": self.last_tick or None,
                "requests": requests,
                "live": bool(live["connected"]),
                "replaying": bool(live.get("replaying")),
                "live_message": live["message"],
                "reference": self.reference_source,
            }
        }

    # ------------------------------------------------------- Databento reads
    def _frame_to_rows(self, df: pd.DataFrame, daily: bool, dataset: str | None = None) -> list[tuple]:
        if df is None or df.empty:
            return []
        df = df.reset_index()
        ts_col = "ts_event" if "ts_event" in df.columns else df.columns[0]
        if "symbol" not in df.columns:
            return []
        volume = df["volume"] if "volume" in df.columns else pd.Series([0.0] * len(df))
        if daily:
            # Daily bars are labelled 00:00 UTC of the session date.
            keys = [d.isoformat() for d in pd.to_datetime(df[ts_col], utc=True).dt.date]
        else:
            keys = _epoch_seconds(df[ts_col])
        rows: list[tuple] = []
        for symbol, key, o, h, l, c, v in zip(
            df["symbol"], keys, df["open"], df["high"], df["low"], df["close"], volume
        ):
            if pd.isna(c):
                continue
            rows.append(
                (
                    dataset or self.dataset,
                    str(symbol),
                    key,
                    float(o) if not pd.isna(o) else float(c),
                    float(h) if not pd.isna(h) else float(c),
                    float(l) if not pd.isna(l) else float(c),
                    float(c),
                    float(v) if not pd.isna(v) else 0.0,
                )
            )
        return rows

    def _databento_bars(self, start: datetime, end: datetime, symbols=None) -> int:
        data = self.client.timeseries.get_range(
            dataset=self.dataset,
            symbols=list(symbols or self.universe.symbols),
            schema="ohlcv-1m",
            start=start,
            end=end,
            stype_in="raw_symbol",
        )
        rows = self._frame_to_rows(data.to_df(), daily=False)
        self.store.upsert_bars(rows)
        self._record_usage(len(rows), "ohlcv-1m")
        return len(rows)

    # ---------------------------------------------------- prior-session data
    def _daily_window(self, today) -> tuple[datetime, datetime]:
        """Prior sessions only: the session on screen and the one before it.

        During the session the dashboard needs yesterday; pre-market and on
        weekends it shows the last session and needs the session before that.
        """
        first = today
        for _ in range(self.settings.prior_sessions + 1):
            first = clock.previous_trading_day(first)
        # Databento labels daily bars at 00:00 UTC of the session date.
        start = datetime.combine(first, datetime.min.time(), tzinfo=timezone.utc)
        end = datetime.combine(today, datetime.min.time(), tzinfo=timezone.utc)
        return start, end

    def _sessions_in(self, start: datetime, end: datetime) -> list[date]:
        day, out = start.date(), []
        while day < end.date():
            if clock.is_trading_day(day):
                out.append(day)
            day += timedelta(days=1)
        return out

    def _reference_daily(self, start: datetime, end: datetime) -> list[tuple]:
        """Official regular-hours daily bars (EQUS.SUMMARY)."""
        ref = self.settings.reference_dataset
        end = min(end, self._range_end(dataset=ref, schema="ohlcv-1d"))
        if end <= start:
            return []
        data = self.client.timeseries.get_range(
            dataset=ref, symbols=list(self.universe.symbols), schema="ohlcv-1d",
            start=start, end=end, stype_in="raw_symbol",
        )
        rows = self._frame_to_rows(data.to_df(), daily=True, dataset=ref)
        self._record_usage(len(rows), "ohlcv-1d", ref)
        return rows

    def _derived_daily(self, days: list[date]) -> list[tuple]:
        """Fallback: regular-hours OHLCV built from EQUS.MINI minute bars."""
        rows: list[tuple] = []
        ref = self.settings.reference_dataset
        for day in days:
            open_at = clock.session_open(day).astimezone(timezone.utc)
            close_at = datetime.combine(day, clock.close_time(day), tzinfo=clock.ET).astimezone(timezone.utc)
            close_at = min(close_at, self._range_end())
            if close_at <= open_at:
                continue
            data = self.client.timeseries.get_range(
                dataset=self.dataset, symbols=list(self.universe.symbols), schema="ohlcv-1m",
                start=open_at, end=close_at, stype_in="raw_symbol",
            )
            df = data.to_df()
            if df is None or df.empty:
                continue
            df = df.reset_index().sort_values("ts_event")
            self._record_usage(len(df), "ohlcv-1m")
            for symbol, g in df.groupby("symbol"):
                rows.append((ref, str(symbol), day.isoformat(), float(g["open"].iloc[0]),
                             float(g["high"].max()), float(g["low"].min()),
                             float(g["close"].iloc[-1]), float(g["volume"].sum())))
        return rows

    def _databento_daily(self, today) -> tuple[int, bool]:
        """Returns (rows stored, complete). Complete = the latest prior session
        is present from the official source."""
        start, end = self._daily_window(today)
        sessions = self._sessions_in(start, end)
        expected = clock.previous_trading_day(today)
        rows: list[tuple] = []
        official = True
        try:
            rows = [r for r in self._reference_daily(start, end) if r[2] < today.isoformat()]
        except Exception as exc:
            if not _is_permanent(exc):
                raise
            official = False
            log.warning("%s unavailable (%s); deriving prior session from %s",
                        self.settings.reference_dataset, friendly_error(exc, self.settings),
                        self.dataset)
        have = {r[2] for r in rows}
        missing = [d for d in sessions if d.isoformat() not in have]
        if missing:
            rows += self._derived_daily(missing)
        self.store.upsert_daily(rows)
        got_expected = expected.isoformat() in {r[2] for r in rows}
        complete = official and expected.isoformat() in have
        self.reference_source = "official" if complete else ("derived" if got_expected else None)
        return len(rows), complete

    # ------------------------------------------------------------- ingestion
    def _historical_allowed(self) -> bool:
        if not self.settings.has_key:
            return False
        return time.monotonic() >= self._backoff_until

    def _sync_history(self, open_at: datetime, close_at: datetime) -> bool:
        """Bring the cache up to the end of the gateway range. True if usable."""
        stored_last = self.store.last_ts(self.dataset, self.universe.symbols)
        if not self._historical_allowed():
            reason = self._last_error or "Databento unavailable"
            self._set("degraded" if stored_last else "error", reason, "historical")
            return bool(stored_last)

        now_utc = clock.utc_now()
        open_utc = open_at.astimezone(timezone.utc)
        symbols = self.universe.symbols
        # per symbol, for THIS session: a new basket member has no bars yet and
        # must be filled from the open, not from where the others left off
        newest = self.store.newest_by_symbol(self.dataset, symbols, int(open_at.timestamp()))
        missing = [s for s in symbols if s not in newest]
        start = open_utc
        if newest:
            # bars are 1 minute wide: the next one starts 60 s after the last
            start = max(start, datetime.fromtimestamp(min(newest.values()) + 60, tz=timezone.utc))
        cap = min(close_at.astimezone(timezone.utc), now_utc)
        try:
            end = min(self._range_end(), cap)
            fetched = 0
            if missing and newest and end - open_utc >= timedelta(seconds=60):
                fetched += self._databento_bars(open_utc, end, missing)
                self._requests += 1
            if end - start < timedelta(seconds=60):
                self._set("ok" if (stored_last or fetched) else "waiting",
                          "Cache is current", "historical")
                return bool(stored_last or fetched)
            if time.monotonic() < self._quiet_until and not missing:
                return bool(stored_last)
            fetched += self._databento_bars(start, end)
            self._requests += 1
            self._backoff_attempt = 0
            self._last_error = None
            self.last_sync_failed = False
            if fetched:
                self._last_success = clock.now_et().isoformat(timespec="seconds")
                self._set("ok", f"Historical · {self.delay_text}",
                          "historical")
            else:
                self._set("ok" if stored_last else "waiting", "No new bars yet", "historical")
                self._quiet_until = time.monotonic() + 60
            return bool(fetched or stored_last)
        except Exception as exc:
            self._backoff_attempt = min(self._backoff_attempt + 1, 6)
            delay = min(30 * (2 ** (self._backoff_attempt - 1)), 300)
            self._backoff_until = time.monotonic() + delay
            if _is_permanent(exc):
                self._backoff_until = time.monotonic() + HISTORICAL_COOLDOWN
            message = friendly_error(exc, self.settings)
            log.warning("historical sync failed: %s", message)
            self._last_error = message
            self.last_sync_failed = True
            if stored_last:
                message = f"Historical top-up failed ({message}); showing cached bars"
            self._set("error" if not stored_last else "degraded", message, "historical")
            return bool(stored_last)

    def _live_is_stale(self) -> bool:
        """Live connected but silent for 2 minutes in session -> top up from historical."""
        if not self.live.connected:
            return False
        if not self._last_live_record:
            return (time.monotonic() - self._last_poll) > 120
        return (time.monotonic() - self._last_live_record) > 120

    def poll(self, force: bool = False) -> None:
        """Keep the cache current. Live socket first, historical tail as backup."""
        info = clock.session()
        if not info["is_trading_day"]:
            return
        now = clock.now_et()
        open_at: datetime = info["open_at"]
        close_at: datetime = info["close_at"]
        if now < open_at:
            return
        if now > close_at + timedelta(minutes=self.settings.close_grace_minutes) and not force:
            return

        self.ensure_daily()
        if self.live.connected and not self._live_is_stale():
            self._last_poll = time.monotonic()
            return
        try:
            self._sync_history(open_at, close_at)
        except Exception as exc:  # never let the scheduler die
            log.exception("historical poll failed")
            self._set("error", friendly_error(exc, self.settings), "historical")
        self._last_poll = time.monotonic()

    def bootstrap(self) -> bool:
        """Load the latest cash session (first run, after hours, weekends).

        Incremental and idempotent: a series already complete costs nothing.
        """
        now = clock.now_et()
        info = clock.session(now)
        if not info["is_trading_day"] or info["state"] == "pre":
            day = clock.previous_trading_day(now.date())
        else:
            day = now.date()
        open_at = datetime.combine(day, clock.OPEN_TIME, tzinfo=clock.ET)
        close_at = datetime.combine(day, clock.close_time(day), tzinfo=clock.ET)
        if not self.settings.has_key:
            self._set(
                "error",
                "DATABENTO_API_KEY is missing or not loaded from .env",
                None,
            )
            return False
        self.ensure_daily()
        ok = self._sync_history(open_at, close_at)
        # A transient failure (e.g. gateway 504) must be retried even when
        # cached bars exist, otherwise the session tail could stay incomplete.
        return ok and not self.last_sync_failed

    # ------------------------------------------------------------------ daily
    def ensure_daily(self) -> None:
        """One small request per day for the official prior-session reference."""
        today = clock.now_et().date()
        # keyed by day AND universe: a new basket member needs its prior close too
        key = f"daily:{self.settings.reference_dataset}:{today.isoformat()}:{self.universe.digest}"
        if key in self._daily_done or self.store.meta_get(key):
            self._daily_done.add(key)
            if self.reference_source is None:
                self.reference_source = "official"
            return
        if time.monotonic() < self._daily_retry_at or not self._historical_allowed():
            return
        try:
            count, complete = self._databento_daily(today)
            self._requests += 1
        except Exception as exc:
            if _is_permanent(exc):
                self._backoff_until = time.monotonic() + HISTORICAL_COOLDOWN
            self._last_error = friendly_error(exc, self.settings)
            log.warning("prior-session reference failed: %s", self._last_error)
            self._daily_retry_at = time.monotonic() + 300
            return
        if complete:
            self.store.meta_set(key, "1")
            self._daily_done.add(key)
        else:
            # official bar not published yet: keep the derived one, retry later
            self._daily_retry_at = time.monotonic() + 300

    # ------------------------------------------------------------ diagnostics
    def probe(self) -> dict:
        """Free metadata checks (key, entitlement, schemas, range, prices)."""
        report: dict = {
            "api_key": bool(self.settings.has_key),
            "dataset": self.dataset,
            "symbols": len(self.universe.symbols),
        }
        if not self.settings.has_key:
            report["error"] = "DATABENTO_API_KEY is empty"
            return report
        try:
            available = list(self.client.metadata.list_datasets())
            report["datasets_available"] = available
            report["entitled"] = self.dataset in available
        except Exception as exc:
            report["error"] = friendly_error(exc, self.settings)
            return report
        try:
            report["schemas"] = list(self.client.metadata.list_schemas(dataset=self.dataset))
        except Exception as exc:
            report["schemas_error"] = friendly_error(exc, self.settings)
        try:
            report["range"] = self.client.metadata.get_dataset_range(dataset=self.dataset)
        except Exception as exc:
            report["range_error"] = friendly_error(exc, self.settings)
        try:
            prices = self.client.metadata.list_unit_prices(dataset=self.dataset)
            report["unit_prices"] = prices
        except Exception as exc:
            report["unit_prices_error"] = friendly_error(exc, self.settings)
        return report
