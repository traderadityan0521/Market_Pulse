"""Turn cached bars into the dashboard payload.

Pure computation over the local cache (no network). Built once per push and
shared by every connected trader.

Efficiency: the session's bars live in an in-memory frame that is refreshed
incrementally (only minutes written since the last build are re-read), and
prior-session references are dictionary lookups, so a build costs tens of
milliseconds regardless of how many traders are watching.

Price references (regular trading hours, the values TradingView shows):
* ``prev_close`` / prior high / low: official consolidated daily bar of the
  previous session (EQUS.SUMMARY), or a regular-hours bar derived from
  EQUS.MINI minutes until the official one is published.
* ``open``: first trade of the 09:30 bar for the current session; the
  official open for completed sessions.
* ``last``: latest 1-second trade folded into the current minute; the
  official close for completed sessions.

Derived, always consistent with each other:
    gap            = open / prev_close - 1
    from_open      = last / open - 1
    from_prev      = last / prev_close - 1      ((1+gap)(1+from_open) = 1+from_prev)
"""

from __future__ import annotations

import threading
import time as _time
from datetime import date, datetime, time, timedelta

import pandas as pd

from . import clock, sentiment
from .config import BENCHMARKS, SECTORS, Settings
from .store import Store

BAR_COLUMNS = ["symbol", "ts", "open", "high", "low", "close", "volume"]
SERIES_DATASET = "CALC"          # computed per-minute series (VIX, SPX, TICK, sentiment)
SENTIMENT_SYMBOL = "SENTIMENT"
SENTIMENT_LOOKBACK = 300         # "change over 5 minutes"


def _down(points: list, limit: int = 140) -> list:
    if len(points) <= limit:
        return points
    step = (len(points) - 1) / (limit - 1)
    return [points[round(i * step)] for i in range(limit)]


def _pct(a: float | None, b: float | None) -> float | None:
    if a is None or b is None or not b:
        return None
    return (a / b - 1.0) * 100.0


# --------------------------------------------------------------------------- #
# Incremental day cache
# --------------------------------------------------------------------------- #
class DayCache:
    """In-memory bars of the session on screen + O(1) daily references."""

    def __init__(self, store: Store, dataset: str, reference_dataset: str) -> None:
        self.store = store
        self.dataset = dataset
        self.reference_dataset = reference_dataset
        self._lock = threading.Lock()
        self._key: tuple | None = None
        self._frame = pd.DataFrame(columns=BAR_COLUMNS)
        self._daily_key: tuple | None = None
        self._prev: dict[str, dict] = {}
        self._today: dict[str, dict] = {}

    def bars(self, day: date, symbols: tuple[str, ...]) -> pd.DataFrame:
        start = int(clock.session_open(day).timestamp())
        end = int(clock.session_close(day).timestamp())
        key = (day, symbols)
        with self._lock:
            dirty = self.store.take_dirty(self.dataset)
            if key != self._key:
                self._frame = self.store.bars(self.dataset, symbols, start, end)
                self._key = key
            elif dirty is not None and dirty < end:
                since = max(dirty, start)
                fresh = self.store.bars(self.dataset, symbols, since, end)
                kept = self._frame[self._frame["ts"] < since]
                self._frame = pd.concat([kept, fresh], ignore_index=True) if not kept.empty else fresh
            return self._frame

    def references(self, day: date, symbols: tuple[str, ...]) -> tuple[dict, dict]:
        """({symbol: prior-session row}, {symbol: official row of ``day``})."""
        key = (day, symbols, self.store.daily_version)
        with self._lock:
            if key != self._daily_key:
                daily = self.store.daily(self.reference_dataset, symbols)
                prev, today = {}, {}
                iso = day.isoformat()
                for row in daily.itertuples(index=False):   # ordered by day
                    record = {"open": row.open, "high": row.high, "low": row.low,
                              "close": row.close, "volume": row.volume, "day": row.day}
                    if row.day < iso:
                        prev[row.symbol] = record
                    elif row.day == iso:
                        today[row.symbol] = record
                self._prev, self._today, self._daily_key = prev, today, key
            return self._prev, self._today


def _session_day(store: Store, dataset: str, today: date) -> date:
    for back in range(0, 12):
        day = today - timedelta(days=back)
        if not clock.is_trading_day(day):
            continue
        open_at = clock.session_open(day)
        close_at = clock.session_close(day)
        if store.has_bars(dataset, int(open_at.timestamp()), int(close_at.timestamp())):
            return day
    return today


# --------------------------------------------------------------------------- #
# Metrics
# --------------------------------------------------------------------------- #
def _metrics(groups: dict, symbol: str, prev_ref: dict, today_ref: dict,
             open_ts: int, completed: bool) -> dict | None:
    rows = groups.get(symbol)
    if rows is None or rows.empty:
        return None
    official_today = today_ref.get(symbol) if completed else None
    prev = prev_ref.get(symbol)

    first = rows.iloc[0]
    open_exact = int(first["ts"]) == open_ts
    if official_today is not None:
        open_price, open_source = float(official_today["open"]), "official"
        last = float(official_today["close"])
        high, low = float(official_today["high"]), float(official_today["low"])
    else:
        open_price = float(first["open"])
        open_source = "09:30 bar" if open_exact else "first bar"
        last = float(rows.iloc[-1]["close"])
        high, low = float(rows["high"].max()), float(rows["low"].min())

    prev_close = float(prev["close"]) if prev is not None else None
    return {
        "symbol": symbol,
        "open": open_price,
        "open_source": open_source,
        "open_exact": open_exact or official_today is not None,
        "last": last,
        "high": high,
        "low": low,
        "prev_close": prev_close,
        "prev_high": float(prev["high"]) if prev is not None else None,
        "prev_low": float(prev["low"]) if prev is not None else None,
        "volume": float(rows["volume"].sum()),
        "from_open_pct": _pct(last, open_price),
        "gap_pct": _pct(open_price, prev_close),
        "from_prev_pct": _pct(last, prev_close),
        "change": (last - prev_close) if prev_close else None,
        "rows": rows,
    }


def _vwap(rows: pd.DataFrame) -> list | None:
    if float(rows["volume"].sum()) <= 0:
        return None
    typical = (rows["high"] + rows["low"] + rows["close"]) / 3.0
    cumulative = rows["volume"].cumsum()
    raw = (typical * rows["volume"]).cumsum() / cumulative.replace(0, pd.NA)
    raw = raw.ffill()
    return [[int(t), round(float(v), 4)] for t, v in zip(rows["ts"], raw) if pd.notna(v)]


def _chart_payload(m: dict, opening_seconds: int) -> dict:
    rows: pd.DataFrame = m["rows"]
    first_ts = int(rows.iloc[0]["ts"])
    opening = rows[rows["ts"] < first_ts + opening_seconds]
    candles = [
        [int(t), round(float(o), 4), round(float(h), 4), round(float(l), 4),
         round(float(c), 4), int(v)]
        for t, o, h, l, c, v in zip(rows["ts"], rows["open"], rows["high"],
                                    rows["low"], rows["close"], rows["volume"])
    ]
    return {
        "candles": candles,
        "vwap": _vwap(rows),
        "or_high": float(opening["high"].max()) if not opening.empty else None,
        "or_low": float(opening["low"].min()) if not opening.empty else None,
        "or_minutes": opening_seconds // 60,
        "prev_high": m["prev_high"],
        "prev_low": m["prev_low"],
        "prev_close": m["prev_close"],
        "open": m["open"],
        "last": m["last"],
    }


def _sector_rows(groups, prev_ref, today_ref, open_ts, completed,
                 weights: dict[str, float]) -> list[dict]:
    out = []
    for ticker, name in SECTORS:
        m = _metrics(groups, ticker, prev_ref, today_ref, open_ts, completed)
        if m is None:
            continue
        weight = weights.get(ticker)
        out.append({
            "ticker": ticker,
            "name": name,
            "weight": weight,
            "last": m["last"],
            "from_open_pct": m["from_open_pct"],
            "gap_pct": m["gap_pct"],
            "from_prev_pct": m["from_prev_pct"],
            # contribution to the S&P 500's move today, in basis points
            "contribution_bps": (weight * m["from_prev_pct"])
            if weight is not None and m["from_prev_pct"] is not None else None,
            "open_exact": m["open_exact"],
        })
    out.sort(key=lambda r: -(r["weight"] or 0))
    return out


def _card(m: dict | None, key: str, label: str) -> dict:
    if m is None:
        return {"key": key, "label": label, "price": None}
    return {
        "key": key,
        "label": label,
        "price": m["last"],
        "open": m["open"],
        "high": m["high"],
        "low": m["low"],
        "prev_close": m["prev_close"],
        "change": m["change"],
        "from_prev_pct": m["from_prev_pct"],
        "from_open_pct": m["from_open_pct"],
        "gap_pct": m["gap_pct"],
        "volume": m["volume"],
        "points": _down([[int(t), float(c)] for t, c in zip(m["rows"]["ts"], m["rows"]["close"])], 60),
    }


def _computed_card(store: Store, key: str, label: str, data: dict | None,
                   start_ts: int, end_ts: int, note: str) -> dict:
    """VIX / implied SPX card: no fallback constant, '—' until computed."""
    data = data or {}
    value = data.get("value")
    if value is None:
        return {"key": key, "label": label, "price": None, "computed": True,
                "note": data.get("message") or "waiting for SPX options"}
    series = store.bars(SERIES_DATASET, (key,), start_ts, end_ts + 900)
    points = _down([[int(t), float(c)] for t, c in zip(series["ts"], series["close"])], 60) \
        if not series.empty else []
    return {
        "key": key,
        "label": label,
        "price": value,
        "prev_close": data.get("prev_close"),
        "change": data.get("change"),
        "from_prev_pct": data.get("change_pct"),
        "computed": True,
        "live": bool(data.get("live")),
        "as_of": data.get("as_of"),
        "note": note,
        "points": points,
    }


def _sentiment_before(store: Store, latest_ts: int | None, start_ts: int) -> float | None:
    """Stored score of the minute ``SENTIMENT_LOOKBACK`` seconds before the newest bar."""
    if not latest_ts:
        return None
    target = (latest_ts - SENTIMENT_LOOKBACK) // 60 * 60
    if target < start_ts:
        return None
    rows = store.bars(SERIES_DATASET, (SENTIMENT_SYMBOL,), target - 120, target + 60)
    rows = rows[rows["ts"] <= target] if not rows.empty else rows
    return float(rows["close"].iloc[-1]) if not rows.empty else None


def store_sentiment(store: Store, snapshot: dict) -> None:
    """Record the live score into its minute (called by the service, not the builder)."""
    data = snapshot.get("sentiment") or {}
    if data.get("value") is None or not snapshot.get("live") or not snapshot.get("latest_ts"):
        return
    store.merge_minute(SERIES_DATASET, SENTIMENT_SYMBOL, int(snapshot["latest_ts"]) // 60 * 60,
                       float(data["value"]))


# --------------------------------------------------------------------------- #
# Snapshot
# --------------------------------------------------------------------------- #
def build_snapshot(settings: Settings, store: Store, feed_state: dict, calendar: dict,
                   vix: dict | None = None, weights: dict | None = None,
                   pipelines: dict | None = None, *, spx: dict | None = None,
                   symbols: tuple[str, ...] | None = None,
                   cache: DayCache | None = None, market_internals=None,
                   extra: dict | None = None) -> dict:
    """``market_internals``: callable(day) -> NYSE / Nasdaq internals of that session."""
    pipelines = pipelines or {}
    weights = weights or {"weights": settings.sector_weights,
                          "source": "approximate defaults", "as_of": None}
    symbols = symbols or settings.symbols
    cache = cache or DayCache(store, settings.dataset, settings.reference_dataset)

    now = clock.now_et()
    info = clock.session(now)
    today = now.date()
    dataset = settings.dataset
    day = _session_day(store, dataset, today)
    open_at = clock.session_open(day)
    close_at = clock.session_close(day)
    start_ts, end_ts = int(open_at.timestamp()), int(close_at.timestamp())
    completed = now >= close_at

    bars = cache.bars(day, symbols)
    prev_ref, today_ref = cache.references(day, symbols)
    groups = {s: g for s, g in bars.groupby("symbol", sort=False)} if not bars.empty else {}
    for s in groups:
        groups[s] = groups[s].sort_values("ts")

    bench = {
        symbol: _metrics(groups, symbol, prev_ref, today_ref, start_ts, completed)
        for symbol, _, _ in BENCHMARKS
    }
    spy = bench.get("SPY")

    benchmarks = {
        "SPX": _computed_card(store, "SPX", "SPX · implied", spx, start_ts, end_ts,
                              "put-call parity, nearest-expiry SPX options"),
        "VIX": _computed_card(store, "VIX", "VIX", vix, start_ts, end_ts,
                              "Cboe method on SPX options"),
    }
    if benchmarks["VIX"].get("price") is not None and vix:
        detail = vix.get("detail") or {}
        near, nxt = detail.get("near") or {}, detail.get("next") or {}
        benchmarks["VIX"]["terms"] = f"{near.get('expiry')} / {nxt.get('expiry')}" \
            if near.get("expiry") else ""
    for symbol, label, root in BENCHMARKS:
        benchmarks[symbol] = _card(bench.get(symbol), symbol, f"{label} · {root}")

    opening_seconds = settings.opening_range_minutes * 60
    charts = {
        symbol: (_chart_payload(bench[symbol], opening_seconds) if bench.get(symbol) else None)
        for symbol, _, _ in BENCHMARKS
    }

    sectors = _sector_rows(groups, prev_ref, today_ref, start_ts, completed, weights["weights"])
    internals = market_internals(day) if market_internals is not None else None

    calendar = dict(calendar or {"next": None, "upcoming": [], "updated": None})
    next_event = calendar.get("next")
    if next_event:
        event_time = datetime.fromisoformat(next_event["time"])
        calendar["next"] = {**next_event,
                            "minutes_away": int((event_time - now).total_seconds() // 60)}

    state = feed_state.get(dataset, {})
    feeds = [{
        "dataset": dataset,
        "label": "EQUS.MINI",
        "status": state.get("status", "idle"),
        "message": state.get("message", "Waiting"),
        "lag_minutes": state.get("lag_minutes"),
        "source": state.get("source"),
        "live": bool(state.get("live")),
        "replaying": bool(state.get("replaying")),
        "pipeline": pipelines.get("equities"),
    }]
    if vix is not None:
        feeds.append({
            "dataset": settings.options_dataset,
            "label": "OPRA · VIX/SPX",
            "status": vix.get("status", "idle"),
            "message": vix.get("message", ""),
            "source": "live" if vix.get("live") else "historical",
            "live": bool(vix.get("live")),
            "pipeline": pipelines.get("opra"),
        })
    if internals is not None and settings.tick_enabled:
        n = internals.get("universe") or {}
        feeds.append({
            "dataset": dataset,
            "label": f"Internals · NYSE {n.get('nyse', 0):,} + Nasdaq {n.get('nasdaq', 0):,}",
            "status": internals.get("status", "idle"),
            "message": internals.get("message", ""),
            "source": "live" if internals.get("live") else (
                "stored" if internals.get("nyse") else None),
            "live": bool(internals.get("live")),
            "pipeline": pipelines.get("internals"),
        })

    latest_ts = int(bars["ts"].max()) if not bars.empty else store.latest_bar(dataset)
    latest = datetime.fromtimestamp(latest_ts, tz=clock.ET) if latest_ts else None
    live_now = bool(state.get("live")) and day == today and info["state"] == "open"

    usage = store.usage_get(today.isoformat())
    warnings: list[str] = []
    if not settings.has_key:
        warnings.append(
            "DATABENTO_API_KEY is missing or invalid. Put a valid key in .env and restart.")
    elif settings.key_problems:
        warnings.append(f"DATABENTO_API_KEY {settings.key_fingerprint} looks malformed: "
                        + "; ".join(settings.key_problems))
    for feed in feeds:
        if feed["status"] in {"error", "degraded"}:
            warnings.append(f"{feed['label']}: {feed['message']}")
    if calendar.get("error"):
        warnings.append(f"Economic calendar: {calendar['error']}")
    if latest is None:
        warnings.append("No EQUS.MINI bars cached yet — the first fetch is running.")
    reference = state.get("reference")
    if latest is not None and reference is None:
        warnings.append("Prior-session reference not loaded yet — gap and prior-close changes pending.")

    spy_ref = {k: (spy or {}).get(k) for k in ("from_open_pct", "gap_pct", "from_prev_pct")}
    top4 = sum(r["weight"] or 0 for r in sectors[:4])

    spy_vwap = (charts.get("SPY") or {}).get("vwap") or []
    mood = sentiment.compute(
        settings.sentiment_weights,
        internals=internals,
        spy={**{k: (spy or {}).get(k) for k in ("from_prev_pct", "last", "high", "low")},
             "vwap": spy_vwap[-1][1] if spy_vwap else None} if spy else None,
        sector_rows=sectors,
        vix=benchmarks.get("VIX"),
        previous=_sentiment_before(store, latest_ts, start_ts),
    )
    mood["day"] = day.isoformat()

    return {
        "ready": any(charts.values()),
        "dataset": dataset,
        "live": live_now,
        "server_time": clock.true_time(),     # exchange-aligned (machine clock error removed)
        "clock_offset": round(clock.offset(), 3),
        "last_tick": state.get("last_tick"),
        "generated_at": now.isoformat(timespec="seconds"),
        "as_of": latest.strftime("%H:%M") if latest else None,
        "latest_ts": latest_ts,
        "day": day.isoformat(),
        "is_today": day == today,
        "lag_minutes": round(max((now - latest).total_seconds() / 60.0, 0.0), 1)
        if latest and day == today else None,
        "session": {
            "state": info["state"] if day == today else "closed",
            "label": info["label"] if day == today else "Previous session",
            "trading_day": day.isoformat(),
            "open_at": open_at.isoformat(),
            "close_at": close_at.isoformat(),
            "start_ts": start_ts,
            "end_ts": end_ts,
        },
        # current / next cash session (holidays and early closes included):
        # drives the open / close countdown independently of the day on screen
        "market": clock.market_clock(now),
        "benchmarks": benchmarks,
        "charts": charts,
        "sectors": sectors,
        "sector_meta": {"spy": spy_ref, "top4_weight": round(top4, 1),
                        "top4": [r["ticker"] for r in sectors[:4]],
                        "weights_source": weights.get("source"),
                        "weights_as_of": weights.get("as_of")},
        "internals": internals,
        "sentiment": mood,
        "reference": reference,
        "calendar": calendar,
        "feeds": feeds,
        "usage": {
            "requests": usage["requests"],
            "bytes": usage["bytes"],
            "cost": round(usage["cost"], 4),
        },
        "warnings": warnings,
        **(extra or {}),
    }


# --------------------------------------------------------------------------- #
# Per-second delta
# --------------------------------------------------------------------------- #
TAIL = 2   # the forming minute + the one before it (finalised in its first second)


def tick_view(snapshot: dict) -> dict:
    """Small per-second update: everything except completed chart history.

    The browser merges ``charts.*.candles``/``vwap`` and ``internals.series``
    tails by timestamp into the last full snapshot it received.
    """
    out = {k: v for k, v in snapshot.items() if k not in {"charts", "internals", "calendar"}}
    charts = {}
    for symbol, chart in (snapshot.get("charts") or {}).items():
        if chart is None:
            charts[symbol] = None
            continue
        charts[symbol] = {**{k: v for k, v in chart.items() if k not in {"candles", "vwap"}},
                          "candles": chart["candles"][-TAIL:],
                          "vwap": (chart.get("vwap") or [])[-TAIL:]}
    out["charts"] = charts
    internals = snapshot.get("internals")
    if internals is not None:
        internals = {**internals, "series": (internals.get("series") or [])[-TAIL:]}
    out["internals"] = internals
    out["calendar"] = {"next": (snapshot.get("calendar") or {}).get("next")}
    out["kind"] = "tick"
    return out
