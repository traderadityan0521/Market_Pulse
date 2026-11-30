"""VIX computed from SPX options with the Cboe VIX methodology.

TradingView's ``VIX`` symbol is the Cboe Volatility Index. Cboe publishes the
formula (VIX white paper); this module implements it on OPRA quotes:

* Options: standard SPX (AM-settled, 3rd Friday) and weekly SPXW options that
  expire on the last trading day of the week (Friday, or Thursday when Friday
  is a holiday). On a standard-expiry Friday the standard SPX series is used.
* Near / next term: the expirations bracketing 30 days, taken from the
  23-37 day window, with time measured in minutes to settlement
  (09:30 ET for AM-settled SPX, 16:00 ET for SPXW). The pair is chosen at
  every calculation, because it can roll intraday (e.g. when a PM expiry
  crosses 30 days at 16:00, before the 16:15 close).
* Per term: forward ``F`` from put-call parity at the strike where the
  call/put mid difference is smallest, ``K0`` = first strike at or below
  ``F``, out-of-the-money puts below / calls above ``K0`` until two
  consecutive zero bids, ``K0`` priced at the put/call mid average.
* ``sigma^2 = 2/T * sum(dK/K^2 * e^(RT) * Q(K)) - 1/T * (F/K0 - 1)^2``
* 30-day interpolation, annualised, ``VIX = 100 * sqrt(...)``.

Validated against Cboe's published closes using the OPRA ``cbbo-1m`` snapshot
stamped 16:15:00: 11-20 35.87 vs 35.89 · 11-23 26.62 vs 26.62 · 11-24 26.35
vs 26.36. The only approximation is the risk-free rate (Cboe uses Treasury
CMT yields; effect < 0.01 pt).

Live data path (one OPRA session, see ``pipeline.py``)::

    cbbo-1m  (replayed from the last stored minute) -> minute snapshots
             -> gap-free minute series + the exact 16:15 close
    cbbo-1s  (live)                                  -> per-second value
"""

from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta, timezone

import numpy as np
import pandas as pd

from . import clock

log = logging.getLogger("equistar.vix")

# Historical requests for a past session use today's option list, which
# includes strikes listed later; Databento warns that those did not resolve.
# Expected and harmless (they simply have no quotes), so keep the log clean.
import warnings  # noqa: E402

warnings.filterwarnings("ignore", message=r".*symbols which did not resolve")
# An empty answer (holiday, minute not released yet) is handled as "no rows"
# everywhere a historical request is made; it is not a problem to report.
warnings.filterwarnings("ignore", message=r".*No data found for the request")

MINUTES_YEAR = 525_600.0
MINUTES_30D = 43_200.0
WINDOW_MIN_DAYS = 23
WINDOW_MAX_DAYS = 37
AM_SETTLE = dtime(9, 30)
PM_SETTLE = dtime(16, 0)
VIX_CLOSE = dtime(16, 15)       # Cboe VIX regular-hours close (normal days)
SPX_OPTIONS_CURB = timedelta(minutes=15)   # SPX options trade 15 min past the equity close


def vix_close_at(day: date) -> datetime:
    """VIX close: 16:15 ET, or 13:15 ET on an early-close (13:00) day."""
    return datetime.combine(day, clock.close_time(day), tzinfo=clock.ET) + SPX_OPTIONS_CURB
PRICE_SCALE = 1_000_000_000.0
UNDEF_PRICE = 9_223_372_036_854_775_807
PARENTS = ("SPX.OPT", "SPXW.OPT")
SERIES_DATASET = "CALC"         # computed VIX minute series lives in the bars table

try:  # record types of the two quote streams
    from databento_dbn import RType as _RType

    RTYPE_CBBO_1S = int(_RType.CBBO_1S.value)
    RTYPE_CBBO_1M = int(_RType.CBBO_1M.value)
except Exception:  # pragma: no cover - older/newer bindings
    RTYPE_CBBO_1S, RTYPE_CBBO_1M = 192, 193


# --------------------------------------------------------------------------- #
# Expiry selection
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Expiry:
    root: str            # "SPX" (AM, standard) or "SPXW" (PM, weekly)
    day: date

    @property
    def settles_at(self) -> datetime:
        settle = AM_SETTLE if self.root == "SPX" else PM_SETTLE
        return datetime.combine(self.day, settle, tzinfo=clock.ET)

    def minutes_to(self, now: datetime) -> float:
        return (self.settles_at - now).total_seconds() / 60.0

    @property
    def label(self) -> str:
        return f"{self.day.strftime('%b %d')} {'AM' if self.root == 'SPX' else 'PM'}"


def _last_trading_day_of_week(day: date) -> bool:
    if not clock.is_trading_day(day):
        return False
    probe = day + timedelta(days=1)
    while probe.weekday() < 5:
        if clock.is_trading_day(probe):
            return False
        probe += timedelta(days=1)
    return True


def eligible_expiries(pairs) -> list[Expiry]:
    """Filter ``(root, date)`` pairs down to the series VIX is allowed to use."""
    standard = {d for root, d in pairs if root == "SPX"}
    out: set[Expiry] = set()
    for root, day in pairs:
        if root == "SPX":
            if _last_trading_day_of_week(day) or day.weekday() == 4:
                out.add(Expiry("SPX", day))
        elif root == "SPXW":
            if day in standard:
                continue  # standard (AM) series replaces the weekly on 3rd Fridays
            if _last_trading_day_of_week(day):
                out.add(Expiry("SPXW", day))
    return sorted(out, key=lambda e: e.settles_at)


def select_terms(expiries: list[Expiry], now: datetime) -> tuple[Expiry, Expiry] | None:
    """Near (<= 30 days) and next (> 30 days) expirations, Cboe 23-37 day window."""
    lo, hi = WINDOW_MIN_DAYS * 1440.0, WINDOW_MAX_DAYS * 1440.0
    window = [e for e in expiries if lo < e.minutes_to(now) < hi]
    pool = window if window else [e for e in expiries if e.minutes_to(now) > 0]
    near = [e for e in pool if e.minutes_to(now) <= MINUTES_30D]
    nxt = [e for e in pool if e.minutes_to(now) > MINUTES_30D]
    if not near or not nxt:
        # fall back to the closest pair around 30 days anywhere on the curve
        near = near or [e for e in expiries if 0 < e.minutes_to(now) <= MINUTES_30D]
        nxt = nxt or [e for e in expiries if e.minutes_to(now) > MINUTES_30D]
    if not near or not nxt:
        return None
    return max(near, key=lambda e: e.settles_at), min(nxt, key=lambda e: e.settles_at)


# --------------------------------------------------------------------------- #
# Variance of one term
# --------------------------------------------------------------------------- #
@dataclass
class TermResult:
    variance: float
    minutes: float
    forward: float
    k0: float
    strikes_used: int


def term_variance(strikes, call_bid, call_ask, put_bid, put_ask,
                  minutes: float, rate: float) -> TermResult | None:
    """Cboe single-term variance. Arrays are aligned and sorted by strike.

    Missing quotes are NaN. A missing or crossed quote counts as a zero bid.
    """
    K = np.asarray(strikes, dtype=float)
    cb, ca = np.asarray(call_bid, float), np.asarray(call_ask, float)
    pb, pa = np.asarray(put_bid, float), np.asarray(put_ask, float)
    if minutes <= 0 or len(K) < 3:
        return None
    T = minutes / MINUTES_YEAR
    growth = math.exp(rate * T)

    with np.errstate(invalid="ignore"):
        c_ok = np.isfinite(cb) & np.isfinite(ca) & (cb > 0) & (ca >= cb)
        p_ok = np.isfinite(pb) & np.isfinite(pa) & (pb > 0) & (pa >= pb)
    c_mid = np.where(c_ok, (cb + ca) / 2.0, np.nan)
    p_mid = np.where(p_ok, (pb + pa) / 2.0, np.nan)

    both = c_ok & p_ok
    if not both.any():
        return None
    diff = np.abs(c_mid - p_mid)
    diff[~both] = np.inf
    i_star = int(np.argmin(diff))
    forward = K[i_star] + growth * (c_mid[i_star] - p_mid[i_star])

    below = np.nonzero(K <= forward)[0]
    if not len(below):
        return None
    i0 = int(below[-1])
    k0 = K[i0]

    chosen_k: list[float] = []
    chosen_q: list[float] = []

    # OTM puts, walking down from K0
    zeros = 0
    for i in range(i0 - 1, -1, -1):
        if not p_ok[i]:
            zeros += 1
            if zeros >= 2:
                break
            continue
        zeros = 0
        chosen_k.append(K[i]); chosen_q.append(p_mid[i])
    chosen_k.reverse(); chosen_q.reverse()

    # K0: average of put and call mids
    at_k0 = [v for v in (p_mid[i0], c_mid[i0]) if np.isfinite(v)]
    if not at_k0:
        return None
    chosen_k.append(k0); chosen_q.append(sum(at_k0) / len(at_k0))

    # OTM calls, walking up from K0
    zeros = 0
    for i in range(i0 + 1, len(K)):
        if not c_ok[i]:
            zeros += 1
            if zeros >= 2:
                break
            continue
        zeros = 0
        chosen_k.append(K[i]); chosen_q.append(c_mid[i])

    ks = np.asarray(chosen_k)
    qs = np.asarray(chosen_q)
    if len(ks) < 3:
        return None
    dk = np.empty_like(ks)
    dk[1:-1] = (ks[2:] - ks[:-2]) / 2.0
    dk[0] = ks[1] - ks[0]
    dk[-1] = ks[-1] - ks[-2]

    contribution = (dk / ks ** 2) * growth * qs
    variance = (2.0 / T) * contribution.sum() - (1.0 / T) * (forward / k0 - 1.0) ** 2
    return TermResult(float(variance), float(minutes), float(forward), float(k0), int(len(ks)))


def vix_from_terms(near: TermResult, nxt: TermResult) -> float | None:
    """30-day constant-maturity interpolation (Cboe step 3)."""
    n1, n2 = near.minutes, nxt.minutes
    if n2 <= n1:
        return None
    t1, t2 = n1 / MINUTES_YEAR, n2 / MINUTES_YEAR
    w1 = (n2 - MINUTES_30D) / (n2 - n1)
    w2 = (MINUTES_30D - n1) / (n2 - n1)
    blend = (t1 * near.variance * w1 + t2 * nxt.variance * w2) * (MINUTES_YEAR / MINUTES_30D)
    if not math.isfinite(blend) or blend <= 0:
        return None
    return 100.0 * math.sqrt(blend)


# --------------------------------------------------------------------------- #
# Chain: every contract that can be a VIX term today, two quote layers
# --------------------------------------------------------------------------- #
class Chain:
    """Contracts of all candidate expirations + their latest bid/ask.

    Two quote layers, each with its own timestamps:
    * ``hist`` - minute snapshots (cbbo-1m live replay, or historical);
    * ``live`` - per-second quotes (cbbo-1s).
    A calculation uses, per contract, whichever layer is newer. Minute-series
    points are computed from the ``hist`` layer alone, so replayed minutes are
    never contaminated by later live quotes.

    Single writer (the pipeline worker); computations run on the same thread.
    """

    def __init__(self, contracts: pd.DataFrame, expiries: list[Expiry],
                 spot_expiries: list[Expiry] | None = None) -> None:
        self.contracts = contracts.reset_index(drop=True)
        self.expiries = sorted(set(expiries), key=lambda e: e.settles_at)       # VIX terms
        self.spot_expiries = sorted(set(spot_expiries or ()), key=lambda e: e.settles_at)
        self.index = {s: i for i, s in enumerate(self.contracts["raw_symbol"])}
        n = len(self.contracts)
        self.hist_bid = np.full(n, np.nan); self.hist_ask = np.full(n, np.nan)
        self.hist_ts = np.zeros(n)
        self.live_bid = np.full(n, np.nan); self.live_ask = np.full(n, np.nan)
        self.live_ts = np.zeros(n)
        # per-expiry strike grid with call/put row indices (-1 = not listed)
        self._grid: dict[Expiry, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
        c = self.contracts
        for exp in {*self.expiries, *self.spot_expiries}:
            sub = c[(c["root"] == exp.root) & (c["day"] == exp.day)]
            strikes = np.array(sorted(set(sub["strike"])), dtype=float)
            pos = {k: j for j, k in enumerate(strikes)}
            calls = np.full(len(strikes), -1, dtype=np.int64)
            puts = np.full(len(strikes), -1, dtype=np.int64)
            for row, k, cp in zip(sub.index, sub["strike"], sub["cp"]):
                (calls if cp == "C" else puts)[pos[k]] = row
            self._grid[exp] = (strikes, calls, puts)

    @property
    def symbols(self) -> list[str]:
        return list(self.contracts["raw_symbol"])

    # ---------------------------------------------------------------- quotes
    def set_quote(self, row: int, bid: float, ask: float, ts: float, live: bool) -> None:
        if live:
            self.live_bid[row] = bid; self.live_ask[row] = ask; self.live_ts[row] = ts
        else:
            self.hist_bid[row] = bid; self.hist_ask[row] = ask; self.hist_ts[row] = ts

    def update(self, symbol: str, bid: float, ask: float, ts: float = 0.0, live: bool = False) -> bool:
        row = self.index.get(symbol)
        if row is None:
            return False
        self.set_quote(row, bid, ask, ts, live)
        return True

    def load_frame(self, quotes: pd.DataFrame) -> int:
        """Seed the ``hist`` layer from a historical cbbo frame (last per symbol)."""
        if quotes is None or quotes.empty:
            return 0
        frame = quotes.reset_index()
        ts_col = "ts_recv" if "ts_recv" in frame.columns else frame.columns[0]
        frame = frame.sort_values(ts_col).groupby("symbol").tail(1)
        epoch = (pd.to_datetime(frame[ts_col], utc=True)
                 - pd.Timestamp("1970-01-01", tz="UTC")).dt.total_seconds()
        count = 0
        for sym, b, a, t in zip(frame["symbol"], frame["bid_px_00"], frame["ask_px_00"], epoch):
            b = float(b) if pd.notna(b) else np.nan
            a = float(a) if pd.notna(a) else np.nan
            count += self.update(str(sym), b, a, float(t))
        return count

    # ------------------------------------------------------------- compute
    def _quotes(self, layer: str) -> tuple[np.ndarray, np.ndarray]:
        if layer == "hist":
            return self.hist_bid, self.hist_ask
        use_live = self.live_ts >= self.hist_ts
        use_live &= self.live_ts > 0
        return (np.where(use_live, self.live_bid, self.hist_bid),
                np.where(use_live, self.live_ask, self.hist_ask))

    def _term(self, exp: Expiry, bid: np.ndarray, ask: np.ndarray, now: datetime, rate: float):
        strikes, calls, puts = self._grid[exp]
        def pick(arr, idx):
            out = np.full(len(idx), np.nan)
            ok = idx >= 0
            out[ok] = arr[idx[ok]]
            return out
        return term_variance(strikes, pick(bid, calls), pick(ask, calls), pick(bid, puts),
                             pick(ask, puts), minutes=exp.minutes_to(now), rate=rate)

    def compute_spot(self, now: datetime, rate, layer: str = "merged") -> dict | None:
        """SPX implied by put-call parity on the nearest expiry (>= 10 min left).

        C - P = S*e^(-qT) - K*e^(-rT)  =>  S ~= C - P + K*e^(-rT); with T under
        a day the dividend term is < 0.3 pt. The median over the 5 strikes
        closest to the money (smallest |C - P|) rejects a stale quote.
        """
        candidates = [e for e in self.spot_expiries if e.minutes_to(now) >= 10]
        if not candidates:
            return None
        exp = candidates[0]
        strikes, calls, puts = self._grid[exp]
        bid, ask = self._quotes(layer)
        ok = (calls >= 0) & (puts >= 0)
        if not ok.any():
            return None
        k = strikes[ok]
        cb, ca = bid[calls[ok]], ask[calls[ok]]
        pb, pa = bid[puts[ok]], ask[puts[ok]]
        with np.errstate(invalid="ignore"):
            valid = (np.isfinite(cb) & np.isfinite(ca) & np.isfinite(pb) & np.isfinite(pa)
                     & (cb > 0) & (pb > 0) & (ca >= cb) & (pa >= pb))
        if valid.sum() < 3:
            return None
        k, cmid, pmid = k[valid], ((cb + ca) / 2)[valid], ((pb + pa) / 2)[valid]
        minutes = exp.minutes_to(now)
        r = rate(minutes / 1440.0) if callable(rate) else rate
        discount = math.exp(-r * minutes / MINUTES_YEAR)
        implied = cmid - pmid + k * discount
        nearest = np.argsort(np.abs(cmid - pmid))[:5]
        value = float(np.median(implied[nearest]))
        return {"value": round(value, 2), "raw": value, "expiry": exp.label,
                "minutes": round(minutes), "strikes": int(len(nearest))}

    def compute(self, now: datetime, rate, layer: str = "merged") -> dict | None:
        """VIX. ``rate`` is a float or a callable(days) -> continuous rate."""
        terms = select_terms(self.expiries, now)
        if terms is None:
            return None
        near_exp, next_exp = terms
        if near_exp not in self._grid or next_exp not in self._grid:
            return None
        bid, ask = self._quotes(layer)

        def rate_for(exp: Expiry) -> float:
            return rate(exp.minutes_to(now) / 1440.0) if callable(rate) else rate

        near = self._term(near_exp, bid, ask, now, rate_for(near_exp))
        nxt = self._term(next_exp, bid, ask, now, rate_for(next_exp))
        if near is None or nxt is None:
            return None
        value = vix_from_terms(near, nxt)
        if value is None:
            return None
        quoted = int(np.isfinite(bid).sum())
        return {
            "value": round(value, 2),
            "raw": value,
            "near": {"expiry": near_exp.label, "minutes": round(near.minutes),
                     "forward": round(near.forward, 2), "k0": near.k0, "strikes": near.strikes_used},
            "next": {"expiry": next_exp.label, "minutes": round(nxt.minutes),
                     "forward": round(nxt.forward, 2), "k0": nxt.k0, "strikes": nxt.strikes_used},
            "quoted": quoted,
            "contracts": len(self.contracts),
        }


# --------------------------------------------------------------------------- #
# Definitions / historical quotes (Databento OPRA.PILLAR)
# --------------------------------------------------------------------------- #
def _transient(exc: Exception) -> bool:
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(h in text for h in ("504", "502", "503", "timed out", "timeout", "connection"))


def with_retry(fn, attempts: int = 4, base_delay: float = 3.0):
    """Call ``fn``; retry gateway timeouts / 5xx with linear backoff."""
    for attempt in range(attempts):
        try:
            return fn()
        except Exception as exc:
            if attempt + 1 >= attempts or not _transient(exc):
                raise
            log.info("Databento transient error (%s), retry %d/%d", exc, attempt + 1, attempts - 1)
            time.sleep(base_delay * (attempt + 1))
    return None  # pragma: no cover


def definitions_frame(client, dataset: str, day: date, range_end: datetime) -> pd.DataFrame:
    """SPX / SPXW option definitions published for ``day`` (UTC day)."""
    start = datetime.combine(day, dtime(0), tzinfo=timezone.utc)
    # The day's definitions are published overnight; 12:00 UTC is before the
    # open and avoids re-downloading every intraday status update.
    end = min(start + timedelta(hours=12), range_end)
    if end <= start:
        return pd.DataFrame()
    data = with_retry(lambda: client.timeseries.get_range(
        dataset=dataset, schema="definition", symbols=list(PARENTS),
        stype_in="parent", start=start, end=end,
    ))
    df = data.to_df()
    if df is None or df.empty:
        return pd.DataFrame()
    df = df.reset_index()
    out = pd.DataFrame({
        "raw_symbol": df["raw_symbol"].astype(str),
        "root": df["underlying"].astype(str).str.strip(),
        "day": pd.to_datetime(df["expiration"], utc=True).dt.date,
        "cp": df["instrument_class"].astype(str).str.strip().str[0],
        "strike": df["strike_price"].astype(float),
    })
    out = out[out["root"].isin(["SPX", "SPXW"]) & out["cp"].isin(["C", "P"])]
    return out.drop_duplicates("raw_symbol").reset_index(drop=True)


def candidate_expiries(defs: pd.DataFrame, moments: list[datetime]) -> list[Expiry]:
    """Every expiration selected as near/next at any of ``moments``."""
    eligible = eligible_expiries(set(zip(defs["root"], defs["day"])))
    out: set[Expiry] = set()
    for at in moments:
        terms = select_terms(eligible, at)
        if terms:
            out.update(terms)
    return sorted(out, key=lambda e: e.settles_at)


SPOT_STRIKE_BAND = 0.06   # spot expiries: strikes within +-6 % of the last level


def spot_expiries(defs: pd.DataFrame, day: date) -> list[Expiry]:
    """The session's own SPXW expiry and the next one (for after 16:00)."""
    days = sorted({d for r, d in zip(defs["root"], defs["day"]) if r == "SPXW" and d >= day})
    return [Expiry("SPXW", d) for d in days[:2]]


def build_chain(defs: pd.DataFrame, now: datetime, reference: float | None = None,
                spot: bool = True, vix: bool = True) -> Chain | None:
    """Chain for the session containing ``now``: VIX candidates at the open,
    every half hour and at the close (an intraday roll is covered), plus the
    nearest expiries used for the implied SPX level."""
    if defs is None or defs.empty:
        return None
    day = now.astimezone(clock.ET).date()
    open_at = clock.session_open(day)
    close_at = vix_close_at(day)
    moments, t = [now], open_at
    while t <= close_at:
        moments.append(t)
        t += timedelta(minutes=30)
    moments.append(close_at)
    expiries = candidate_expiries(defs, moments) if vix else []
    if vix and len(expiries) < 2:
        return None
    vix_keys = {(e.root, e.day) for e in expiries}
    mask = pd.Series([(r, d) in vix_keys for r, d in zip(defs["root"], defs["day"])],
                     index=defs.index)
    spots = spot_expiries(defs, day) if spot else []
    for exp in spots:
        part = (defs["root"] == exp.root) & (defs["day"] == exp.day)
        if reference:
            part &= defs["strike"].between(reference * (1 - SPOT_STRIKE_BAND),
                                           reference * (1 + SPOT_STRIKE_BAND))
        mask |= part
    return Chain(defs[mask].copy(), expiries, spots)


def historical_quotes(client, dataset: str, symbols: list[str], start: datetime,
                      end: datetime, schema: str = "cbbo-1m") -> pd.DataFrame:
    """Quotes for ``symbols`` (chunked to the API cap, transient errors retried)."""
    frames = []
    for i in range(0, len(symbols), 2000):  # Databento symbol cap per request
        chunk = symbols[i:i + 2000]
        data = with_retry(lambda: client.timeseries.get_range(
            dataset=dataset, schema=schema, symbols=chunk,
            stype_in="raw_symbol", start=start, end=end,
        ))
        df = data.to_df()
        if df is not None and not df.empty:
            frames.append(df)
    return pd.concat(frames) if frames else pd.DataFrame()


# --------------------------------------------------------------------------- #
# Engine
# --------------------------------------------------------------------------- #
@dataclass
class VixState:
    status: str = "idle"
    message: str = "VIX engine idle"
    value: float | None = None
    as_of: float | None = None          # epoch seconds of the quotes used
    prev_close: float | None = None
    prev_day: str | None = None
    detail: dict = field(default_factory=dict)
    live: bool = False
    version: int = 0


@dataclass
class SpotState:
    """SPX implied from the nearest-expiry options (put-call parity)."""
    value: float | None = None
    as_of: float | None = None
    prev_close: float | None = None
    prev_day: str | None = None
    detail: dict = field(default_factory=dict)
    live: bool = False
    message: str = "waiting for SPX options"


class VixEngine:
    """Owns the option chain, the OPRA live session, the VIX and implied SPX."""

    LIVE_EVERY = 1.0       # seconds between live recalculations

    def __init__(self, settings, store, historical_client_factory, rates=None) -> None:
        from .feed import _is_permanent, friendly_error
        from .pipeline import LiveConnection, Pipeline

        self.settings = settings
        self.store = store
        self._client_factory = historical_client_factory
        self._rates = rates
        self.state = VixState()
        self.spx = SpotState()
        self._lock = threading.RLock()
        self._defs_lock = threading.Lock()
        self._defs: pd.DataFrame | None = None
        self._defs_day: date | None = None
        self._retry_at = 0.0
        self.disabled = False
        # live path
        self._live_chain: Chain | None = None
        self._live_day: date | None = None
        self._rows: dict[int, int] = {}            # instrument_id -> chain row
        self._minute: float | None = None          # minute snapshot being assembled
        self._minute_dirty = False
        self._minute_seen = 0.0                    # wall time of the last 1m record
        self._newest_live = 0.0
        self._last_live_calc = 0.0
        self.pipeline = Pipeline("opra", self._process, self._tick, tick_seconds=0.25)
        self.connection = LiveConnection(
            "OPRA", settings.api_key, self.pipeline, self._plan, self._on_connection_state,
            _is_permanent, lambda exc: friendly_error(exc, settings),
            stall_seconds=settings.stall_seconds, max_queue=settings.max_queue,
        )

    def _rate(self, days: float) -> float:
        """Continuous risk-free rate for ``days`` (Treasury curve or pinned)."""
        if self._rates is not None:
            return self._rates.rate(days)
        return self.settings.risk_free_rate or 0.0

    # ------------------------------------------------------------ publication
    def spx_snapshot(self) -> dict:
        with self._lock:
            s = self.spx
            change = (s.value - s.prev_close) if (s.value is not None and s.prev_close) else None
            return {
                "value": s.value, "as_of": s.as_of, "prev_close": s.prev_close,
                "prev_day": s.prev_day, "live": s.live, "detail": s.detail,
                "message": s.message,
                "change": round(change, 2) if change is not None else None,
                "change_pct": round(change / s.prev_close * 100, 2) if change is not None else None,
            }

    def snapshot(self) -> dict:
        with self._lock:
            s = self.state
            change = (s.value - s.prev_close) if (s.value is not None and s.prev_close) else None
            return {
                "status": s.status,
                "message": s.message,
                "value": s.value,
                "as_of": s.as_of,
                "prev_close": s.prev_close,
                "prev_day": s.prev_day,
                "change": round(change, 2) if change is not None else None,
                "change_pct": round(change / s.prev_close * 100, 2) if change is not None else None,
                "detail": s.detail,
                "live": s.live,
                "version": s.version,
            }

    def metrics(self) -> dict:
        return self.pipeline.metrics()

    def _publish(self, result: dict, as_of: float, *, live: bool, message: str | None = None) -> bool:
        with self._lock:
            if self.state.as_of is not None and as_of < self.state.as_of:
                return False  # never move the headline value backwards in time
            self.state.value = result["value"]
            self.state.as_of = as_of
            self.state.detail = {k: result.get(k) for k in ("near", "next", "quoted", "contracts")}
            self.state.live = live
            self.state.status = "ok"
            self.state.message = message or ("Live · Cboe method on SPX options" if live
                                             else "Cboe method on SPX options (last quotes)")
            self.state.version += 1
        return True

    def _publish_spx(self, result: dict, as_of: float, *, live: bool, message: str) -> bool:
        with self._lock:
            if self.spx.as_of is not None and as_of < self.spx.as_of:
                return False
            self.spx.value = result["value"]
            self.spx.as_of = as_of
            self.spx.detail = {k: result.get(k) for k in ("expiry", "minutes", "strikes")}
            self.spx.live = live
            self.spx.message = message
            self.state.version += 1
        return True

    def _store_point(self, ts: float, value: float, symbol: str = "VIX") -> None:
        """Per-minute computed series (sparklines), stored like any bar."""
        self.store.merge_minute(SERIES_DATASET, symbol, int(ts // 60 * 60), value)

    def _set(self, status: str, message: str) -> None:
        with self._lock:
            self.state.status = status
            self.state.message = message[:240]
            self.state.version += 1

    def _on_connection_state(self, status: str, message: str) -> None:
        if status == "error":
            self._set("degraded", f"VIX live unavailable: {message}")
            with self._lock:
                self.state.live = self.spx.live = False
            if self.connection.disabled:
                self.disabled = True
        elif status == "idle":
            with self._lock:
                self.state.live = self.spx.live = False

    # ----------------------------------------------------------- definitions
    def _client(self):
        return self._client_factory()

    def _range_end(self, schema: str) -> datetime:
        info = with_retry(lambda: self._client().metadata.get_dataset_range(
            dataset=self.settings.options_dataset))
        raw = (info.get("schema", {}).get(schema, {}) or {}).get("end") or info.get("end")
        ts = pd.Timestamp(raw)
        return (ts.tz_localize("UTC") if ts.tzinfo is None else ts).to_pydatetime()

    def _definitions(self, today: date) -> pd.DataFrame:
        with self._defs_lock:  # live session and bootstrap may ask at once
            return self._definitions_locked(today)

    def _definitions_locked(self, today: date) -> pd.DataFrame:
        if self._defs is not None and self._defs_day == today:
            return self._defs
        cache = self.settings.db_path.parent / f"spx_defs_{today.isoformat()}.csv"
        if cache.is_file():
            try:
                defs = pd.read_csv(cache)
                defs["day"] = pd.to_datetime(defs["day"]).dt.date
                self._defs, self._defs_day = defs, today
                return defs
            except (OSError, ValueError, KeyError):
                pass
        end = self._range_end("definition")
        defs = pd.DataFrame()
        probe = today
        for _ in range(5):  # today's file may not be published yet pre-market
            defs = definitions_frame(self._client(), self.settings.options_dataset, probe, end)
            if not defs.empty:
                break
            probe -= timedelta(days=1)
        self._defs, self._defs_day = defs, today
        log.info("VIX: %d SPX/SPXW definitions loaded (%s)", len(defs), probe)
        if not defs.empty and (probe == today or not clock.is_trading_day(today)):
            try:  # one download per day: restarts reuse the file
                defs.to_csv(cache, index=False)
                for old in cache.parent.glob("spx_defs_*.csv"):
                    if old != cache:
                        old.unlink(missing_ok=True)
            except OSError:
                pass
        return defs

    # --------------------------------------------------------- historical path
    def _snapshot_at(self, defs: pd.DataFrame, at: datetime) -> tuple[dict | None, dict | None]:
        """(VIX, implied SPX) from the cbbo-1m snapshot stamped exactly ``at``."""
        at = at.replace(second=0, microsecond=0)
        end = at + timedelta(minutes=1)
        dataset = self.settings.options_dataset
        # 1) VIX terms; their near-term forward (within ~15 pt of SPX) is the
        #    reference that keeps the spot request small
        chain = build_chain(defs, at, spot=False)
        vix_result = None
        if chain is not None:
            chain.load_frame(historical_quotes(self._client(), dataset, chain.symbols, at, end))
            vix_result = chain.compute(at, self._rate, layer="hist")
        reference = (vix_result or {}).get("near", {}).get("forward") or self._reference()
        # 2) implied SPX from the nearest expiries, strikes within +-6 % only
        spot_chain = build_chain(defs, at, reference=reference, vix=False)
        spot_result = None
        if spot_chain is not None and reference and spot_chain.symbols:
            spot_chain.load_frame(historical_quotes(self._client(), dataset,
                                                    spot_chain.symbols, at, end))
            spot_result = spot_chain.compute_spot(at, self._rate, layer="hist")
        return vix_result, spot_result

    def _close_for(self, defs: pd.DataFrame, day: date, kind: str = "vix") -> float | None:
        """VIX close (16:15 / 13:15 snapshot) or implied SPX close (equity close)."""
        key = f"{kind}:close:{day.isoformat()}"
        cached = self.store.meta_get(key)
        if cached:
            return float(cached)
        at = vix_close_at(day) if kind == "vix" else clock.session_close(day)
        if at + timedelta(minutes=1) > self._range_end("cbbo-1m"):
            return None  # not released yet
        vix_result, spx_result = self._snapshot_at(defs, at)
        result = vix_result if kind == "vix" else spx_result
        if not result:
            return None
        self.store.meta_set(key, f"{result['raw']:.4f}")
        self._store_point(at.timestamp(), result["raw"], kind.upper())
        return result["raw"]

    def backfill_series(self, defs: pd.DataFrame, day: date, until: datetime) -> int:
        """Fill missing minutes of ``day``'s VIX series from historical cbbo-1m.

        Used when the dashboard was not running (e.g. started after the close):
        each minute's snapshot is replayed through a rolling chain.
        """
        open_at = clock.session_open(day)
        close_at = vix_close_at(day)
        end = min(until, close_at + timedelta(minutes=1), self._range_end("cbbo-1m"))
        if end <= open_at:
            return 0
        spot_end = min(end, clock.session_close(day) + timedelta(minutes=1))

        def missing_for(symbol: str, until_dt: datetime) -> list[int]:
            have = set(self.store.bars(SERIES_DATASET, (symbol,), int(open_at.timestamp()),
                                       int(until_dt.timestamp()))["ts"].astype(int))
            return [t for t in range(int(open_at.timestamp()), int(until_dt.timestamp()), 60)
                    if t not in have]

        missing_vix = missing_for("VIX", end)
        missing_spx = missing_for("SPX", spot_end) if spot_end > open_at else []
        if not missing_vix and not missing_spx:
            return 0
        anchor = close_at if day != clock.now_et().date() else clock.now_et()
        forwards: list[float] = []
        filled = 0

        def vix_point(chain, at, minute):
            result = chain.compute(at, self._rate, layer="hist")
            if result:
                self._store_point(minute, result["raw"])
                forwards.append(result["near"]["forward"])
                return True
            return False

        if missing_vix:
            chain = build_chain(defs, anchor, spot=False)
            if chain is not None:
                filled = self._replay_minutes(
                    chain, datetime.fromtimestamp(missing_vix[0], tz=timezone.utc), end,
                    set(missing_vix), vix_point)
        if missing_spx:
            # implied SPX: strikes around a known level only (keeps the request small)
            reference = (forwards[0] if forwards else None) or self._reference() \
                or self._forward_at(defs, datetime.fromtimestamp(missing_spx[0], tz=clock.ET))
            spot_chain = build_chain(defs, anchor, reference=reference, vix=False) if reference else None

            def spx_point(chain, at, minute):
                spot = chain.compute_spot(at, self._rate, layer="hist")
                if spot:
                    self._store_point(minute, spot["raw"], "SPX")
                return bool(spot)

            if spot_chain is not None and spot_chain.symbols:
                filled += self._replay_minutes(
                    spot_chain, datetime.fromtimestamp(missing_spx[0], tz=timezone.utc),
                    spot_end, set(missing_spx), spx_point)
        log.info("options: backfilled %d missing minutes for %s", filled, day)
        return filled

    def _forward_at(self, defs: pd.DataFrame, at: datetime) -> float | None:
        """VIX near-term forward at ``at`` (a reference level for spot strikes)."""
        result, _ = self._snapshot_at(defs, at)
        return ((result or {}).get("near") or {}).get("forward")

    def _replay_minutes(self, chain: Chain, start: datetime, end: datetime, want: set[int],
                        on_minute) -> int:
        """Roll historical cbbo-1m snapshots through ``chain`` minute by minute."""
        quotes = historical_quotes(self._client(), self.settings.options_dataset,
                                   chain.symbols, start, end)
        if quotes.empty:
            return 0
        frame = quotes.reset_index()
        frame["t"] = (pd.to_datetime(frame["ts_recv"], utc=True).astype("int64") // 10**9) // 60 * 60
        frame["row"] = [chain.index.get(s, -1) for s in frame["symbol"].astype(str)]
        frame = frame[frame["row"] >= 0]
        done = 0
        for minute, group in frame.groupby("t", sort=True):
            for row, b, a in zip(group["row"], group["bid_px_00"], group["ask_px_00"]):
                chain.set_quote(int(row), float(b) if pd.notna(b) else np.nan,
                                float(a) if pd.notna(a) else np.nan, float(minute), live=False)
            if int(minute) in want:
                at = datetime.fromtimestamp(int(minute), tz=clock.ET)
                done += bool(on_minute(chain, at, int(minute)))
        return done

    def bootstrap(self) -> bool:
        """Prior close, the latest value and missed minutes, from history."""
        if self.disabled or time.monotonic() < self._retry_at:
            return False
        try:
            now = clock.now_et()
            today = now.date()
            defs = self._definitions(today)
            if defs.empty:
                raise RuntimeError("no SPX option definitions available")

            info = clock.session(now)
            current_day = today if (info["is_trading_day"] and info["state"] != "pre") \
                else clock.previous_trading_day(today)
            prior_day = clock.previous_trading_day(current_day)

            prev = self._close_for(defs, prior_day, "vix")
            spx_prev = self._close_for(defs, prior_day, "spx")
            with self._lock:
                self.state.prev_close = prev
                self.state.prev_day = prior_day.isoformat()
                self.spx.prev_close = spx_prev
                self.spx.prev_day = prior_day.isoformat()
                self.state.version += 1

            close_at = vix_close_at(current_day)
            spx_close_at = clock.session_close(current_day)
            if now >= spx_close_at + timedelta(minutes=1) or current_day != today:
                spx_close = self._close_for(defs, current_day, "spx")
                if spx_close is not None:
                    self._publish_spx({"value": round(spx_close, 2), "raw": spx_close},
                                      spx_close_at.timestamp(), live=False,
                                      message="Close · implied from SPX options")
            if current_day != today or now >= close_at + timedelta(minutes=1):
                # session over: official-method close + any minutes we missed
                value = self._close_for(defs, current_day, "vix")
                if value is not None:
                    self._publish({"value": round(value, 2), "raw": value}, close_at.timestamp(),
                                  live=False, message="Close · Cboe method on SPX options")
                self.backfill_series(defs, current_day, close_at + timedelta(minutes=1))
            elif now >= clock.session_open(today):
                # in session: latest released snapshot until the live stream catches up.
                # Historical OPRA runs 10-25 min behind, so right after the open the
                # newest released minute is still pre-market (no quotes): skip it,
                # the live stream publishes within seconds anyway.
                at = min(now, self._range_end("cbbo-1m") - timedelta(minutes=1))
                if at >= clock.session_open(today):
                    minute = at.replace(second=0, microsecond=0).timestamp()
                    result, spot = self._snapshot_at(defs, at)
                    if result:
                        self._publish(result, minute, live=False)
                    if spot and minute < spx_close_at.timestamp():
                        self._publish_spx(spot, minute, live=False,
                                          message="Implied from SPX options (last quotes)")
            return True
        except Exception as exc:  # pragma: no cover - network
            from .feed import _is_permanent, friendly_error

            message = friendly_error(exc, self.settings)
            log.warning("VIX bootstrap failed: %s", message)
            self._set("error", f"VIX unavailable: {message}")
            self._retry_at = time.monotonic() + (1800 if _is_permanent(exc) else 120)
            if _is_permanent(exc):
                self.disabled = True
            return False

    # ------------------------------------------------------------- live path
    @property
    def running(self) -> bool:
        return self.connection.running

    def start(self) -> None:
        if self.disabled or not self.settings.vix_enabled:
            return
        self.connection.start()

    def stop(self) -> None:
        self.connection.stop()
        with self._lock:
            self.state.live = self.spx.live = False

    def _reference(self) -> float | None:
        """Last known SPX level, to keep the spot strike window small."""
        with self._lock:
            if self.spx.value:
                return self.spx.value
            if self.spx.prev_close:
                return self.spx.prev_close
            near = (self.state.detail or {}).get("near") or {}
            if near.get("forward"):
                return near["forward"]   # VIX near-term forward: within ~15 pt
        return None

    def _plan(self):  # pragma: no cover - network (called on every (re)connect)
        from .pipeline import Subscription

        now = clock.now_et()
        today = now.date()
        open_at = clock.session_open(today)
        if now < open_at:
            return None
        if self._live_chain is None or self._live_day != today:
            chain = build_chain(self._definitions(today), now, reference=self._reference())
            if chain is None:
                raise RuntimeError("could not select VIX expirations")
            self._live_chain, self._live_day, self._rows = chain, today, {}
            self._minute, self._minute_dirty = None, False
        chain = self._live_chain
        # minute snapshots replay from the newest stored minute: no gaps after
        # a restart or a disconnect (live replay covers the last 24 hours)
        series = self.store.bars(SERIES_DATASET, ("VIX",), int(open_at.timestamp()),
                                 int(now.timestamp()) + 60)
        last = int(series["ts"].max()) if not series.empty else None
        replay_from = datetime.fromtimestamp(last, tz=timezone.utc) if last else open_at
        replay_from = max(replay_from, open_at).astimezone(timezone.utc)
        self._set("ok", f"Live · {len(chain.symbols)} SPX options "
                        f"({' / '.join(e.label for e in chain.expiries)})")
        log.info("VIX live: %d contracts, minute replay from %s", len(chain.symbols),
                 replay_from.astimezone(clock.ET).strftime("%H:%M"))
        return self.settings.options_dataset, [
            Subscription("cbbo-1m", chain.symbols, replay_from),
            Subscription("cbbo-1s", chain.symbols, None),
        ]

    def _finish_minute(self) -> None:
        """Compute the assembled minute snapshot: series point (+ exact close)."""
        chain, minute = self._live_chain, self._minute
        if chain is None or minute is None or not self._minute_dirty:
            return
        self._minute_dirty = False
        at = datetime.fromtimestamp(minute, tz=clock.ET)
        spx_close_at = clock.session_close(at.date())
        if minute <= spx_close_at.timestamp():
            spot = chain.compute_spot(at, self._rate, layer="hist")
            if spot:
                self._store_point(minute, spot["raw"], "SPX")
                if abs(minute - spx_close_at.timestamp()) < 1:
                    self.store.meta_set(f"spx:close:{at.date().isoformat()}", f"{spot['raw']:.4f}")
                    self._publish_spx(spot, minute, live=False,
                                      message="Close · implied from SPX options")
                elif self._newest_live < minute:
                    self._publish_spx(spot, minute, live=False,
                                      message="Implied from SPX options (last quotes)")
        result = chain.compute(at, self._rate, layer="hist")
        if not result:
            return
        self._store_point(minute, result["raw"])
        close_at = vix_close_at(at.date())
        if abs(minute - close_at.timestamp()) < 1:
            # the 16:15:00 snapshot is the official-method close
            self.store.meta_set(f"vix:close:{at.date().isoformat()}", f"{result['raw']:.4f}")
            self._publish(result, minute, live=False, message="Close · Cboe method on SPX options")
        elif self._newest_live < minute:
            # no fresher live quotes yet (replay / before the first 1s quote)
            self._publish(result, minute, live=False)

    def _process(self, records: list) -> None:
        """Worker thread: apply a batch of quotes (conflated by instrument)."""
        chain = self._live_chain
        if chain is None:
            return
        rows = self._rows
        for record in records:
            rtype = int(getattr(record, "rtype", 0))
            if rtype not in (RTYPE_CBBO_1S, RTYPE_CBBO_1M):
                symbol = getattr(record, "stype_in_symbol", None)
                if symbol:  # SymbolMappingMsg
                    row = chain.index.get(str(symbol))
                    if row is not None:
                        rows[int(record.instrument_id)] = row
                continue
            row = rows.get(int(record.instrument_id))
            if row is None:
                continue
            ts = int(record.ts_recv) / 1e9   # interval boundary (ts_event = last change)
            bid_raw, ask_raw = record.bid_px_00, record.ask_px_00
            bid = np.nan if bid_raw >= UNDEF_PRICE else bid_raw / PRICE_SCALE
            ask = np.nan if ask_raw >= UNDEF_PRICE else ask_raw / PRICE_SCALE
            if rtype == RTYPE_CBBO_1M:
                if self._minute is not None and ts > self._minute:
                    self._finish_minute()          # previous minute is complete
                self._minute = ts
                self._minute_dirty = True
                self._minute_seen = time.monotonic()
                chain.set_quote(row, bid, ask, ts, live=False)
            else:
                chain.set_quote(row, bid, ask, ts, live=True)
                if ts > self._newest_live:
                    self._newest_live = ts

    def _tick(self) -> None:
        """Worker tick: finish an idle minute snapshot, recompute the live value."""
        chain = self._live_chain
        if chain is None:
            return
        # a minute's snapshot arrives as a burst; 2 s of silence means complete
        if self._minute_dirty and time.monotonic() - self._minute_seen > 2.0:
            self._finish_minute()
        now = time.monotonic()
        if not self._newest_live or now - self._last_live_calc < self.LIVE_EVERY:
            return
        self._last_live_calc = now
        at_ts = self._newest_live
        at = datetime.fromtimestamp(at_ts, tz=clock.ET)
        if at < clock.session_open(at.date()):
            return
        fresh = (clock.true_time() - at_ts) < 15
        if at < clock.session_close(at.date()):
            spot = chain.compute_spot(at, self._rate, layer="merged")
            if spot and self._publish_spx(spot, at_ts, live=fresh,
                                          message="Live · implied from SPX options"):
                self._store_point(at_ts, spot["raw"], "SPX")
        if at >= vix_close_at(at.date()):
            return  # after 16:15 (13:15) the close snapshot is authoritative
        result = chain.compute(at, self._rate, layer="merged")
        if result:
            if self._publish(result, at_ts, live=fresh):
                self._store_point(at_ts, result["raw"])
