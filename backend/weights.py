"""Actual S&P 500 sector weights, computed daily from SSGA holdings files.

SPY's daily holdings give every S&P 500 member's index weight; each Select
Sector SPDR (XLK, XLF, ...) holds exactly the S&P 500 members of one GICS
sector. Summing SPY weights by sector-fund membership gives the sector
weights, matching what State Street / S&P publish.

The result is cached in the store (one download set per day). If a download
fails, the last good weights are kept; before the first success the
approximate defaults from ``config`` are used and labelled as such.
"""

from __future__ import annotations

import io
import logging
import threading
import urllib.request
from datetime import datetime

import pandas as pd

from . import clock
from .config import SECTORS, Settings
from .store import Store

log = logging.getLogger("equistar.weights")

HOLDINGS_URL = ("https://www.ssga.com/us/en/intermediary/library-content/products/"
                "fund-data/etfs/us/holdings-daily-us-en-{}.xlsx")
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Equistar/1.0"
CACHE_KEY = "sector_weights:v1"


def _holdings(ticker: str, timeout: float = 30.0) -> tuple[pd.DataFrame, str | None]:
    request = urllib.request.Request(HOLDINGS_URL.format(ticker.lower()),
                                     headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read()
    raw = pd.read_excel(io.BytesIO(data), header=None)
    first = raw.iloc[:, 0].astype(str).str.strip()
    header_rows = raw.index[first.eq("Name")]
    if not len(header_rows):
        raise ValueError(f"unexpected holdings layout for {ticker}")
    hdr = header_rows[0]
    as_of = None
    for i in range(hdr):
        cell = str(raw.iloc[i, 1]) if raw.shape[1] > 1 else ""
        if str(raw.iloc[i, 0]).strip().startswith("Holdings") and "As of" in cell:
            as_of = cell.replace("As of", "").strip()
    df = raw.iloc[hdr + 1:].copy()
    df.columns = [str(c).strip() for c in raw.iloc[hdr]]
    df["Weight"] = pd.to_numeric(df["Weight"], errors="coerce")
    df = df.dropna(subset=["Weight"])
    df["Ticker"] = df["Ticker"].astype(str).str.strip()
    return df, as_of


def compute_sector_weights(fetch=_holdings) -> dict:
    """{'weights': {XLK: 34.95, ...}, 'as_of': '24-Nov-2026', 'coverage': 99.92}."""
    spy, as_of = fetch("SPY")
    sector_of: dict[str, str] = {}
    for ticker, _ in SECTORS:
        members, _ = fetch(ticker)
        for symbol in members["Ticker"]:
            sector_of.setdefault(symbol, ticker)
    spy = spy.assign(sector=spy["Ticker"].map(sector_of))
    unmapped = float(spy.loc[spy["sector"].isna(), "Weight"].sum())
    weights = spy.groupby("sector")["Weight"].sum()
    result = {t: round(float(weights.get(t, 0.0)), 2) for t, _ in SECTORS}
    coverage = round(sum(result.values()), 2)
    # SPY holds ~0.1% cash; anything materially unmapped means a layout change
    if coverage < 95.0 or unmapped > 1.0:
        raise ValueError(f"sector mapping incomplete (coverage {coverage}%, unmapped {unmapped:.2f}%)")
    # S&P 500 members ranked by index weight (source of the internals basket)
    members = spy[spy["sector"].notna()].sort_values("Weight", ascending=False)
    top = [[str(t), round(float(w), 4), str(s)]
           for t, w, s in zip(members["Ticker"], members["Weight"], members["sector"])][:200]
    return {"weights": result, "as_of": as_of, "coverage": coverage, "top": top}


class SectorWeights:
    """Daily-refreshed weights with cache + fallback; thread-safe."""

    def __init__(self, settings: Settings, store: Store) -> None:
        self.settings = settings
        self.store = store
        self._lock = threading.Lock()
        self._data = store.get_json(CACHE_KEY)
        self.error: str | None = None
        self.version = 0

    @property
    def explicit_override(self) -> bool:
        return bool(self.settings.sector_weights_override)

    def current(self) -> dict:
        """{'weights', 'source', 'as_of'} used by the snapshot."""
        if self.explicit_override:
            return {"weights": self.settings.sector_weights, "source": "SECTOR_WEIGHTS (.env)",
                    "as_of": None}
        with self._lock:
            data = self._data
        if data and data.get("weights"):
            return {"weights": data["weights"], "source": "SSGA SPY holdings",
                    "as_of": data.get("as_of")}
        return {"weights": self.settings.sector_weights, "source": "approximate defaults",
                "as_of": None}

    def holdings(self) -> tuple[list[list], str | None]:
        """S&P 500 members ranked by weight ([ticker, weight, sector]), as-of."""
        with self._lock:
            data = self._data
        if not data:
            return [], None
        return list(data.get("top") or []), data.get("as_of")

    def due(self) -> bool:
        """Daily, even with pinned weights: the holdings also drive the basket."""
        with self._lock:
            data = self._data
        return (not data or not data.get("top")
                or data.get("fetched_day") != clock.now_et().date().isoformat())

    def refresh(self) -> bool:
        try:
            result = compute_sector_weights()
        except Exception as exc:  # network / layout: keep the last good weights
            self.error = f"{type(exc).__name__}: {exc}"[:200]
            log.warning("sector weights refresh failed: %s", self.error)
            return False
        result["fetched_day"] = clock.now_et().date().isoformat()
        result["fetched_at"] = datetime.now(clock.ET).isoformat(timespec="seconds")
        with self._lock:
            self._data = result
        self.store.set_json(CACHE_KEY, result)
        self.error = None
        self.version += 1
        log.info("sector weights updated (as of %s, coverage %.2f%%)",
                 result.get("as_of"), result["coverage"])
        return True
