"""NYSE and Nasdaq market internals from the live consolidated tape.

Computed for every NYSE-listed and every Nasdaq-listed issue (TradingView
equivalents in brackets):

TICK  (USI:TICK, USI:TICKQ)
    issues whose last trade was an uptick minus issues whose last trade was a
    downtick. Exchange tick test: a trade at the same price (zero tick) keeps
    the previous direction; the first trade of the day is compared with the
    prior session's official close.
ADD   (USI:ADD, USI:ADDQ)
    issues trading above the prior close minus issues below it (unchanged
    issues are reported separately).
Up-volume share  (USI:UVOL / (UVOL + DVOL), and the Nasdaq equivalents)
    regular-session volume of advancing issues over the volume of advancing
    plus declining issues.

Universe
--------
Nasdaq Trader symbol directory, refreshed daily: issues listed on the NYSE
(``otherlisted.txt``, exchange N) and on Nasdaq (``nasdaqlisted.txt``),
common stocks, ADRs, closed-end funds and ETFs; test issues, preferreds,
warrants, rights, units and notes are left out. Every symbol is validated
against Databento symbology. Prior closes: EQUS.SUMMARY official daily bars.

Data
----
One dedicated EQUS.MINI live session (its own pipeline, so it can never delay
the price feed):

* connecting before or at the open: ``ohlcv-1s`` replayed from
  ``TICK_SEED_SECONDS`` before now (pre-market trades set reference prices);
* connecting mid-session (restart, reconnect): the state is rebuilt from the
  open with ``ohlcv-1m`` up to a cut-off two minutes ago, then ``ohlcv-1s``
  from the cut-off. Each bar is used by exactly one of the two schemas, so
  volume is never double counted.

From 1-second bars the direction of the last price change in a second is
exact when the second traded at more than one price and closed at its high
(uptick) or low (downtick); only a close strictly inside the range is
estimated from the net move. The exchanges' own indices are proprietary and
not redistributed by Databento, so values are computed from the same trades:
they track the published indices closely, not to the unit.
"""

from __future__ import annotations

import logging
import re
import threading
import time
import urllib.request
from collections import deque
from datetime import date, datetime, timedelta, timezone

from . import clock
from .config import Settings, clean_api_key
from .feed import _is_permanent, _scaled, friendly_error
from .pipeline import LiveConnection, Pipeline, Subscription
from .store import Store

log = logging.getLogger("equistar.internals")

try:  # record types of the two bar streams
    from databento_dbn import RType as _RType

    RTYPE_1S = int(_RType.OHLCV_1S.value)
    RTYPE_1M = int(_RType.OHLCV_1M.value)
except Exception:  # pragma: no cover - older/newer bindings
    RTYPE_1S, RTYPE_1M = 32, 33

CACHE_KEY = "internals:universe:v1"
CLOSES_KEY = "internals:prior-closes:v1"
STATE_KEY = "internals:last"
SERIES_DATASET = "CALC"
GROUPS = ("nyse", "nasdaq")
NYSE, NASDAQ = 0, 1
EXCHANGE_GROUP = {"N": NYSE, "Q": NASDAQ}
# per-minute series: (ADD, up-volume %, TICK) for NYSE then Nasdaq
SERIES_SYMBOLS = ("ADD.NY", "UVOL.NY", "TICK.NY", "ADD.NQ", "UVOL.NQ", "TICK.NQ")
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Equistar/1.0"
MIN_GROUP = 1000               # NYSE and Nasdaq each: below this a download is not trusted
AVG_SECONDS = 300              # "5-minute average"
LIVE_WITHIN = 5                # data newer than this (s) counts as live
CATCHUP_QUIET = 20             # s without catch-up bars before the catch-up is closed anyway
STATE_EVERY = 15               # s between saved snapshots (restart after the close)
FULL_SCALE_SHARE = 0.2         # sentiment: TICK of +/-20 % of the universe = full reading
RECORD_BYTES = 56

# symbol formats: BRK.B / HEI.A share classes, not units (.U), warrants (.W), rights (.R)
OTHER_SYMBOL = re.compile(r"[A-Z]{1,5}(\.(?![URW])[A-Z])?")
NASDAQ_SYMBOL = re.compile(r"[A-Z]{1,5}")
# Security types left out, by security name. Kept on purpose: ADRs (also those
# representing preferred shares), partnership / trust units, closed-end funds
# with "Preferred" in the fund name, companies whose name contains such a word.
DEBT = re.compile(r"\b(notes?|debentures?)\b", re.IGNORECASE)
DERIVATIVE = re.compile(r"\bwarrants?\b|\brights?\b(?!\s+to\s+receive)", re.IGNORECASE)
NOT_EQUITY = re.compile(
    r"\b(preferred|pfd)\s+(stock|shares?|securities|class|units?)\b"  # preferred issues
    r"|\bdepositary\s+shares?\b.*?\b1/\d"                        # fractional (preferred) depositary
    r"|\s-\s*units?\s*$|\bunits?,?\s+each\s+consisting"          # SPAC units
    r"|\b(corporate|equity)\s+units?\b", re.IGNORECASE)          # mandatory-convertible units
ADR = re.compile(r"american\s+depositary|\bADRs?\b", re.IGNORECASE)


def is_equity(name: str) -> bool:
    """True for common stock, ADRs, funds and ETFs (see the patterns above)."""
    if DEBT.search(name) or DERIVATIVE.search(name):
        return False
    return bool(ADR.search(name)) or not NOT_EQUITY.search(name)


def _rows(text: str, columns: tuple[str, ...]):
    """Pipe-delimited symbol-directory rows as dicts of the wanted columns."""
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return
    header = [h.strip() for h in lines[0].split("|")]
    try:
        index = {name: header.index(name) for name in columns}
    except ValueError:
        raise ValueError("unexpected symbol-directory format") from None
    for line in lines[1:]:
        if line.startswith("File Creation Time"):
            continue
        parts = line.split("|")
        if len(parts) < len(header):
            continue
        yield {name: parts[i].strip() for name, i in index.items()}


def parse_other_listed(text: str) -> dict[str, str]:
    """NYSE-listed issues from ``otherlisted.txt``: symbol -> "N"."""
    out = {}
    for row in _rows(text, ("ACT Symbol", "Security Name", "Exchange", "Test Issue")):
        symbol = row["ACT Symbol"]
        if (row["Exchange"] == "N" and row["Test Issue"] == "N"
                and OTHER_SYMBOL.fullmatch(symbol) and is_equity(row["Security Name"])):
            out[symbol] = "N"
    return out


def parse_nasdaq_listed(text: str) -> dict[str, str]:
    """Nasdaq-listed issues from ``nasdaqlisted.txt``: symbol -> "Q"."""
    out = {}
    for row in _rows(text, ("Symbol", "Security Name", "Test Issue")):
        symbol = row["Symbol"]
        if (row["Test Issue"] == "N" and NASDAQ_SYMBOL.fullmatch(symbol)
                and is_equity(row["Security Name"])):
            out[symbol] = "Q"
    return out


def tick_step(o: float, h: float, l: float, c: float, prev: float | None) -> int:
    """Direction of the last price change, from one bar's OHLC (see module doc)."""
    if h > l:
        if c >= h:
            return 1
        if c <= l:
            return -1
        if prev is not None and c != prev:
            return 1 if c > prev else -1
        return (c > o) - (c < o)
    if prev is None:
        return 0
    return (c > prev) - (c < prev)


def _download(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read().decode("utf-8", "replace")


def _pct(part: float, other: float) -> float | None:
    total = part + other
    return part / total * 100.0 if total > 0 else None


class MarketInternals:
    def __init__(self, settings: Settings, store: Store) -> None:
        self.settings = settings
        self.store = store
        self._lock = threading.Lock()
        cached = store.get_json(CACHE_KEY) or {}
        self._exchanges: dict[str, str] = dict(cached.get("exchanges") or {})
        self._symbols: tuple[str, ...] = tuple(sorted(self._exchanges))
        self._universe_day: str | None = cached.get("day")
        closes = store.get_json(CLOSES_KEY) or {}
        self._closes_day: str | None = closes.get("day")
        self._closes: dict[str, float] = dict(closes.get("closes") or {})
        self._names: dict[int, str] = {}         # instrument_id -> symbol (per session)
        self._group: dict[int, int] = {}
        self._rebuild = False
        self._cutoff: int | None = None          # 1-minute bars before, 1-second bars from
        self._catchup_at = 0.0                   # monotonic time of the last catch-up bar
        self._day: str | None = None
        self._clear()
        self._pending = 0
        self._usage_bytes = 0
        self._usage_at = time.monotonic()
        self._persisted: tuple | None = None
        self._saved_at = 0.0
        self._was_live = False
        self.status, self.message = "idle", "Waiting for the cash session"
        self.pipeline = Pipeline("internals", self._process, self._on_tick, tick_seconds=0.1)
        self.connection = LiveConnection(
            "EQUS.MINI · internals", clean_api_key(settings.api_key), self.pipeline, self._plan,
            self._on_state, _is_permanent, lambda exc: friendly_error(exc, settings),
            stall_seconds=settings.stall_seconds,
            # a mid-session catch-up replays the day's 1-minute bars at once
            max_queue=max(settings.max_queue, 4_000_000),
        )

    # ------------------------------------------------------------- universe
    @property
    def symbols(self) -> tuple[str, ...]:
        return self._symbols

    def counts(self) -> dict[str, int]:
        groups = [EXCHANGE_GROUP[x] for x in self._exchanges.values() if x in EXCHANGE_GROUP]
        return {"nyse": groups.count(NYSE), "nasdaq": groups.count(NASDAQ)}

    def due(self) -> bool:
        today = clock.now_et().date()
        if self._universe_day != today.isoformat():
            return True
        return self._closes_day != clock.previous_trading_day(today).isoformat()

    def refresh(self, feed) -> bool:
        """Daily: listings -> validated universe, then prior-session closes."""
        changed = False
        if self._universe_day != clock.now_et().date().isoformat():
            changed = self._refresh_universe(feed.resolve_symbols)
        if self._symbols:
            self._refresh_closes(feed)
        return changed

    def _refresh_universe(self, resolve) -> bool:
        listed = parse_nasdaq_listed(_download(self.settings.tick_nasdaq_url))
        for symbol, exchange in parse_other_listed(_download(self.settings.tick_listings_url)).items():
            listed.setdefault(symbol, exchange)
        nyse = sum(1 for x in listed.values() if x == "N")
        nasdaq = len(listed) - nyse
        if nyse < MIN_GROUP or nasdaq < MIN_GROUP:
            log.warning("symbol directory incomplete (NYSE %d, Nasdaq %d); keeping the cached "
                        "universe", nyse, nasdaq)
            return False
        valid = resolve(sorted(listed))
        exchanges = {s: x for s, x in listed.items() if s in valid}
        if len(exchanges) < 0.9 * len(listed):
            log.warning("only %d of %d listed issues resolvable; keeping the cached universe",
                        len(exchanges), len(listed))
            return False
        today = clock.now_et().date().isoformat()
        changed = exchanges != self._exchanges
        self._exchanges = exchanges
        self._symbols = tuple(sorted(exchanges))
        self._universe_day = today
        self.store.set_json(CACHE_KEY, {"exchanges": exchanges, "day": today})
        c = self.counts()
        log.info("internals universe: NYSE %d, Nasdaq %d issues (%d listed)",
                 c["nyse"], c["nasdaq"], len(listed))
        return changed

    def _refresh_closes(self, feed) -> None:
        """Prior session's official closes: A/D reference and first-trade tick."""
        today = clock.now_et().date()
        prior = clock.previous_trading_day(today)
        if self._closes_day == prior.isoformat():
            return
        ref = self.settings.reference_dataset
        start = datetime.combine(prior, datetime.min.time(), tzinfo=timezone.utc)
        end = min(datetime.combine(today, datetime.min.time(), tzinfo=timezone.utc),
                  feed._range_end(dataset=ref, schema="ohlcv-1d"))
        if end <= start:
            log.info("prior-session closes for %s not published yet; retrying later", prior)
            return
        closes: dict[str, float] = {}
        symbols = list(self._symbols)
        for i in range(0, len(symbols), 2000):                  # request size limit
            data = feed.client.timeseries.get_range(
                dataset=ref, symbols=symbols[i:i + 2000], schema="ohlcv-1d",
                start=start, end=end, stype_in="raw_symbol")
            rows = feed._frame_to_rows(data.to_df(), daily=True, dataset=ref)
            feed._record_usage(len(rows), "ohlcv-1d", ref)
            closes.update({r[1]: r[6] for r in rows if r[2] == prior.isoformat() and r[6] > 0})
        if len(closes) < 0.5 * len(symbols):
            log.warning("prior-session closes: only %d of %d issues; retrying later",
                        len(closes), len(symbols))
            return
        self.store.set_json(CLOSES_KEY, {"day": prior.isoformat(), "closes": closes})
        with self._lock:
            self._closes, self._closes_day = closes, prior.isoformat()
            if self._day == today.isoformat():
                # issues already seen today have no A/D status: rebuild the session
                self._rebuild = True
        log.info("internals reference: %d prior closes (%s)", len(closes), prior)

    def take_rebuild(self) -> bool:
        with self._lock:
            needed, self._rebuild = self._rebuild, False
        return needed

    # ---------------------------------------------------------------- live
    @property
    def running(self) -> bool:
        return self.connection.running

    @property
    def disabled(self) -> bool:
        return self.connection.disabled

    def start(self) -> None:
        if not (self.settings.tick_enabled and self.settings.live and self.settings.has_key):
            return
        if not self._symbols:
            self.status, self.message = "idle", "Symbol directory not loaded yet"
            return
        self.connection.start()

    def stop(self) -> None:
        self.connection.stop()

    def metrics(self) -> dict:
        return self.pipeline.metrics()

    def _on_state(self, status: str, message: str) -> None:
        self.status = status
        self.message = {"ok": "Live · consolidated tape",
                        "idle": "Stopped outside the cash session"}.get(status, message)

    def _plan(self):
        """Every (re)connect rebuilds the session state from scratch (no double counting)."""
        symbols = list(self._symbols)
        if not symbols:
            return None
        now = clock.utc_now()
        today = clock.now_et().date()
        open_at = clock.session_open(today)
        with self._lock:
            self._day = None                     # next record: fresh day state
            self._catchup_at = time.monotonic()
            self._names.clear()
            self._group.clear()
            if clock.is_trading_day(today) and now.timestamp() >= open_at.timestamp() + 120:
                cutoff = int(now.timestamp()) // 60 * 60 - 120
                self._cutoff = cutoff
                subs = [Subscription("ohlcv-1m", symbols, open_at.astimezone(timezone.utc)),
                        Subscription("ohlcv-1s", symbols,
                                     datetime.fromtimestamp(cutoff, tz=timezone.utc))]
                note = (f"rebuilding the session from 09:30 (1-minute bars to "
                        f"{datetime.fromtimestamp(cutoff, tz=clock.ET):%H:%M})")
            else:
                self._cutoff = None
                start = now - timedelta(seconds=self.settings.tick_seed_seconds)
                subs = [Subscription("ohlcv-1s", symbols, start)]
                note = f"seed from {start.astimezone(clock.ET):%H:%M:%S} ET"
        c = self.counts()
        log.info("internals stream connecting (NYSE %d + Nasdaq %d issues, %s)",
                 c["nyse"], c["nasdaq"], note)
        return self.settings.dataset, subs

    # -------------------------------------------------------------- worker
    def _clear(self) -> None:
        """Per-day state (called under the lock, or before the threads start)."""
        self._ref: dict[str, float] = {}
        self._bounds: tuple[int, int] = (0, 0)
        self._last: dict[int, float] = {}
        self._last_ts: dict[int, int] = {}
        self._dir: dict[int, int] = {}
        self._status: dict[int, int] = {}       # -1 below / 0 at / +1 above prior close
        self._volume: dict[int, int] = {}       # regular-session volume per issue
        self._ticks = [[0, 0], [0, 0]]          # [downticks, upticks] per group
        self._count = [[0, 0, 0], [0, 0, 0]]    # [declining, unchanged, advancing] per group
        self._vol = [[0, 0, 0], [0, 0, 0]]      # volume of the same buckets per group
        self._newest = 0
        self._samples: deque = deque()          # (second, tick NYSE, tick Nasdaq), live only
        self._high = [None, None]
        self._low = [None, None]
        self._series: dict[int, list] = {}      # minute -> SERIES_SYMBOLS values
        self._catch_minute: int | None = None   # catch-up: minute being replayed
        self._catch_closed = False              # catch-up history finished / abandoned
        self._catch_rows: list = []             # rebuilt minutes still to be stored
        self._catch_count = 0
        self._catch_complete = False            # catch-up finished: 1-second bars apply
        self._held: list = []                   # 1-second bars waiting for the catch-up

    def _reset_day(self, day_key: str) -> None:
        d = date.fromisoformat(day_key)
        self._clear()
        self._day = day_key
        self._bounds = (int(clock.session_open(d).timestamp()),
                        int(clock.session_close(d).timestamp()))
        prior = clock.previous_trading_day(d).isoformat()
        self._ref = self._closes if self._closes_day == prior else {}
        self._persisted = None
        # history already recorded today (restart): series + session TICK high/low
        self._series, highs, lows = self._stored_series(*self._bounds)
        self._high, self._low = highs, lows

    def _stored_series(self, start: int, end: int):
        rows = self.store.bars(SERIES_DATASET, SERIES_SYMBOLS, start, end)
        series: dict[int, list] = {}
        highs, lows = [None, None], [None, None]
        index = {s: i for i, s in enumerate(SERIES_SYMBOLS)}
        for symbol, ts, high, low, close in zip(rows["symbol"], rows["ts"], rows["high"],
                                                rows["low"], rows["close"]):
            i = index[symbol]
            series.setdefault(int(ts), [None] * len(SERIES_SYMBOLS))[i] = float(close)
            if symbol.startswith("TICK."):
                g = NYSE if symbol.endswith(".NY") else NASDAQ
                highs[g] = int(high) if highs[g] is None else max(highs[g], int(high))
                lows[g] = int(low) if lows[g] is None else min(lows[g], int(low))
        return series, highs, lows

    def _process(self, records: list) -> None:
        with self._lock:
            for record in records:
                self._handle(record)

    def _handle(self, record) -> None:
        """Route one record (under the lock): mapping, day roll, catch-up partition."""
        close = getattr(record, "close", None)
        if close is None:
            symbol = getattr(record, "stype_in_symbol", None)
            if symbol:                     # SymbolMappingMsg: instrument -> ticker
                iid = int(record.instrument_id)
                self._names[iid] = str(symbol)
                g = EXCHANGE_GROUP.get(self._exchanges.get(str(symbol), ""))
                if g is not None:
                    self._group[iid] = g
            return
        ts = int(record.ts_event) // 1_000_000_000
        day_key = datetime.fromtimestamp(ts, tz=clock.ET).date().isoformat()
        if day_key != self._day:
            if self._day is not None and day_key < self._day:
                return                     # stale record from a previous day
            self._reset_day(day_key)
        cutoff = self._cutoff
        if int(getattr(record, "rtype", RTYPE_1S)) == RTYPE_1M:
            if cutoff is None:
                return
            if ts >= cutoff:
                # the 1-minute stream reached the cut-off: the catch-up is complete
                if not self._catch_complete:
                    self._finish_catchup()
                return                     # from the cut-off on, 1-second bars count
            self._catchup_at = time.monotonic()
            if not self._catch_complete:   # (late after a fallback close: state only)
                self._catchup_minute(ts)
        elif cutoff is not None:
            if ts < cutoff:
                return                     # covered by the 1-minute catch-up
            if not self._catch_complete:
                self._held.append(record)  # applied in order once the catch-up ends
                return
        self._apply(record, ts, close)

    def _apply(self, record, ts: int, close: int) -> None:
        """Fold one bar into the tick / A/D / volume state (under the lock)."""
        lo, hi = self._bounds
        if ts >= hi:
            return                         # after the close: internals are frozen
        iid = int(record.instrument_id)
        g = self._group.get(iid)
        price = _scaled(close)
        if g is None or not price:
            return
        self._pending += 1
        status, volume = self._status, self._volume
        in_session = ts >= lo
        if in_session:
            size = int(record.volume or 0)
            if size:
                volume[iid] = volume.get(iid, 0) + size
                st = status.get(iid)
                if st is not None:
                    self._vol[g][st + 1] += size
        if ts <= self._last_ts.get(iid, -1):
            return                         # an older bar: its volume counted, price superseded
        symbol = self._names.get(iid, "")
        prev = self._last.get(iid)
        if prev is None:
            prev = self._ref.get(symbol)
        self._last[iid] = price
        self._last_ts[iid] = ts
        if not in_session:
            return                         # pre-market: reference price only
        if ts > self._newest:
            self._newest = ts
        step = tick_step(_scaled(record.open) or price, _scaled(record.high) or price,
                         _scaled(record.low) or price, price, prev)
        if step:
            old = self._dir.get(iid, 0)
            if old != step:
                self._dir[iid] = step
                ticks = self._ticks[g]
                if old:
                    ticks[(old + 1) // 2] -= 1
                ticks[(step + 1) // 2] += 1
        ref = self._ref.get(symbol)
        if ref:
            new = (price > ref) - (price < ref)
            old = status.get(iid)
            if new != old:
                status[iid] = new
                held = volume.get(iid, 0)
                count, vol = self._count[g], self._vol[g]
                if old is not None:
                    count[old + 1] -= 1
                    vol[old + 1] -= held
                count[new + 1] += 1
                vol[new + 1] += held

    # ---------------------------------------------- history from the catch-up
    # The 1-minute catch-up arrives in time order, so the state when the first
    # bar of minute M+1 arrives is the state at the end of minute M: that row
    # rebuilds the trend lines for the minutes the app was not running. The
    # live 1-second bars (from the cut-off) are held until the catch-up is
    # complete, so no row ever contains later data.
    def _catchup_minute(self, ts: int) -> None:
        current = self._catch_minute
        if self._catch_closed or (current is not None and ts < current):
            self._catch_closed = True           # out of order: stop recording history
            return
        if current is not None and ts > current:
            self._record_catchup(current)
        self._catch_minute = ts

    def _finish_catchup(self) -> None:
        """End of the catch-up: last history row, then the held 1-second bars."""
        self._catch_complete = True
        if not self._catch_closed and self._catch_minute is not None:
            self._record_catchup(self._catch_minute)
        self._catch_closed = True
        held, self._held = self._held, []
        held.sort(key=lambda r: r.ts_event)
        for record in held:
            self._apply(record, int(record.ts_event) // 1_000_000_000, record.close)
        log.info("internals catch-up complete: %d minutes of history rebuilt, "
                 "%d live bars applied", self._catch_count, len(held))

    def _record_catchup(self, minute: int) -> None:
        lo, hi = self._bounds
        if not lo <= minute < hi or minute in self._series:
            return                                # stored live values take precedence
        row = self._row()
        self._series[minute] = row
        self._catch_rows.append((minute, row))
        self._catch_count += 1
        for g, value in enumerate((row[2], row[5])):
            self._high[g] = value if self._high[g] is None else max(self._high[g], value)
            self._low[g] = value if self._low[g] is None else min(self._low[g], value)

    def _row(self) -> list:
        out = []
        for g in (NYSE, NASDAQ):
            dec, _, adv = self._count[g]
            up = _pct(self._vol[g][2], self._vol[g][0])
            out += [adv - dec, round(up, 2) if up is not None else None,
                    self._ticks[g][1] - self._ticks[g][0]]
        return out

    def _replaying(self) -> bool:
        return self._cutoff is not None and not self._catch_complete

    def _on_tick(self) -> None:
        """Worker cadence (10x/s): sample live values, persist the minute series."""
        write = save = None
        with self._lock:
            if (self._cutoff is not None and not self._catch_complete and self._day
                    and time.monotonic() - self._catchup_at > CATCHUP_QUIET):
                self._finish_catchup()     # fallback: no 1-minute bar past the cut-off came
            rebuilt, self._catch_rows = self._catch_rows, []
            newest, (lo, hi) = self._newest, self._bounds
            in_session = bool(newest) and lo <= newest < hi
            live = (in_session and clock.true_time() - newest <= LIVE_WITHIN
                    and not self._replaying())
            if live:
                row = self._row()
                ticks = (row[2], row[5])
                self._samples.append((newest, *ticks))
                while self._samples and self._samples[0][0] <= newest - AVG_SECONDS:
                    self._samples.popleft()
                for g, value in enumerate(ticks):
                    self._high[g] = value if self._high[g] is None else max(self._high[g], value)
                    self._low[g] = value if self._low[g] is None else min(self._low[g], value)
                minute = newest // 60 * 60
                self._series[minute] = row
                done = self._persisted
                if (done is None or minute != done[0] // 60 * 60
                        or (newest != done[0] and row != done[1])
                        or newest - done[0] >= 15):
                    write = (minute, dict(zip(SERIES_SYMBOLS, row)))
                    self._persisted = (newest, row)
                now = time.monotonic()
                if now - self._saved_at >= STATE_EVERY:
                    save, self._saved_at = self._stats(), now
            elif self._was_live and in_session:
                save = self._stats()           # final values when the tape goes quiet
            self._was_live = live
        for minute, row in rebuilt:
            self.store.merge_minutes(SERIES_DATASET, minute, dict(zip(SERIES_SYMBOLS, row)))
        if write:
            self.store.merge_minutes(SERIES_DATASET, *write)
        if save:
            self.store.set_json(STATE_KEY, save)
        self._usage_bytes += self._pending * RECORD_BYTES
        self._pending = 0
        if self._usage_bytes and time.monotonic() - self._usage_at > 30:
            self.store.usage_add(clock.now_et().date().isoformat(), 0, self._usage_bytes, 0.0)
            self._usage_bytes = 0
            self._usage_at = time.monotonic()

    # -------------------------------------------------------------- reader
    def _stats(self) -> dict:
        """Current values per exchange (called under the lock)."""
        out = {"day": self._day, "as_of": self._newest}
        samples = list(self._samples)
        for g, name in enumerate(GROUPS):
            dec, unch, adv = self._count[g]
            down_ticks, up_ticks = self._ticks[g]
            vol_dn, _, vol_up = self._vol[g]
            avg = (sum(s[1 + g] for s in samples) / len(samples)) if samples else None
            out[name] = {
                "tick": up_ticks - down_ticks,
                "upticks": up_ticks,
                "downticks": down_ticks,
                "tick_high": self._high[g],
                "tick_low": self._low[g],
                "tick_avg": round(avg, 1) if avg is not None else None,
                "advancers": adv,
                "decliners": dec,
                "unchanged": unch,
                "add": adv - dec,
                "up_volume": vol_up,
                "down_volume": vol_dn,
                "up_volume_pct": _pct(vol_up, vol_dn),
                "down_volume_pct": _pct(vol_dn, vol_up),
            }
        return out

    @staticmethod
    def _combined(stats: dict, counts: dict) -> dict:
        """NYSE + Nasdaq together (sentiment inputs)."""
        ny, nq = stats.get("nyse") or {}, stats.get("nasdaq") or {}
        adv = (ny.get("advancers") or 0) + (nq.get("advancers") or 0)
        dec = (ny.get("decliners") or 0) + (nq.get("decliners") or 0)
        up = (ny.get("up_volume") or 0) + (nq.get("up_volume") or 0)
        down = (ny.get("down_volume") or 0) + (nq.get("down_volume") or 0)
        avgs = [x.get("tick_avg") for x in (ny, nq)]
        universe = counts["nyse"] + counts["nasdaq"]
        return {
            "advancers": adv, "decliners": dec,
            "up_volume_pct": _pct(up, down),
            "tick_avg": sum(avgs) if all(a is not None for a in avgs) else None,
            "full_scale": round(FULL_SCALE_SHARE * universe) or None,
        }

    def snapshot(self, day: date) -> dict:
        """Internals for the session ``day`` on screen (live state, else stored)."""
        counts = self.counts()
        base = {"universe": counts, "status": self.status, "message": self.message,
                "reference": "prior close" if self._closes_day else None,
                "columns": ["ts", *SERIES_SYMBOLS]}
        if not self.settings.tick_enabled:
            return {**base, "status": "idle", "message": "disabled (TICK_ENABLED=false)",
                    "nyse": None, "nasdaq": None, "series": []}
        with self._lock:
            lo, hi = self._bounds
            if self._day == day.isoformat() and self._newest and lo <= self._newest < hi:
                stats = self._stats()
                age = clock.true_time() - self._newest
                replaying = self._replaying()
                series = [[ts, *row] for ts, row in sorted(self._series.items())]
                return {**base, **stats, "series": series,
                        "combined": self._combined(stats, counts),
                        "replaying": replaying,
                        "live": self.connection.connected and age <= 15 and not replaying}
        # not streaming this session (pre-market, restart after the close): stored values
        start = int(clock.session_open(day).timestamp())
        end = int(clock.session_close(day).timestamp())
        series, highs, lows = self._stored_series(start, end)
        rows = [[ts, *row] for ts, row in sorted(series.items())]
        saved = self.store.get_json(STATE_KEY) or {}
        if saved.get("day") != day.isoformat():
            saved = {}
        stats = {name: saved.get(name) for name in GROUPS}
        for g, name in enumerate(GROUPS):
            if stats[name] is None and rows:
                last = rows[-1]
                stats[name] = {"tick": last[3 + 3 * g], "add": last[1 + 3 * g],
                               "up_volume_pct": last[2 + 3 * g]}
            if stats[name] is not None:
                stats[name] = {**stats[name], "tick_high": highs[g], "tick_low": lows[g]}
        return {**base, **stats, "series": rows, "live": False, "replaying": False,
                "as_of": saved.get("as_of") or ((rows[-1][0] + 59) if rows else None),
                "combined": self._combined(stats, counts) if stats["nyse"] else None}
