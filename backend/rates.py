"""Risk-free rate for the VIX calculation from the U.S. Treasury yield curve.

Cboe's VIX methodology uses Treasury constant-maturity (CMT) bond-equivalent
yields interpolated to each option expiration and converted to a
continuously compounded rate. This module downloads the daily par yield curve
published by the U.S. Treasury (free, no key), interpolates it to any number
of days and converts it:  r = 2 * ln(1 + BEY / 2).

Refreshed once a day and cached; on failure the last good curve is kept.
``RISK_FREE_RATE`` in .env pins a fixed rate instead (no download).
"""

from __future__ import annotations

import csv
import io
import logging
import math
import threading
import urllib.request
from datetime import datetime

from . import clock
from .store import Store

log = logging.getLogger("equistar.rates")

URL = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
       "daily-treasury-rates.csv/{year}/all?type=daily_treasury_yield_curve"
       "&field_tdr_date_value={year}&page&_format=csv")
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Equistar/1.0"
CACHE_KEY = "rates:treasury:v1"
# Treasury column -> maturity in calendar days
TENORS = {"1 Mo": 30, "1.5 Month": 45, "2 Mo": 60, "3 Mo": 91, "4 Mo": 121, "6 Mo": 182, "1 Yr": 365}


def fetch_curve(year: int, timeout: float = 20.0) -> dict | None:
    """Latest published curve of ``year``: {'date': 'MM/DD/YYYY', 'points': {days: BEY%}}."""
    request = urllib.request.Request(URL.format(year=year), headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        text = response.read().decode("utf-8", errors="replace")
    rows = list(csv.DictReader(io.StringIO(text)))
    for row in rows:  # newest first
        points = {}
        for column, days in TENORS.items():
            value = (row.get(column) or "").strip()
            try:
                points[days] = float(value)
            except ValueError:
                continue
        if len(points) >= 2:
            return {"date": row.get("Date"), "points": points}
    return None


def continuous_rate(points: dict[int, float], days: float) -> float:
    """Linear interpolation of BEY (%) to ``days``, converted to continuous."""
    tenors = sorted((int(d), float(y)) for d, y in points.items())
    if days <= tenors[0][0]:
        bey = tenors[0][1]
    elif days >= tenors[-1][0]:
        bey = tenors[-1][1]
    else:
        for (d0, y0), (d1, y1) in zip(tenors, tenors[1:]):
            if d0 <= days <= d1:
                bey = y0 + (y1 - y0) * (days - d0) / (d1 - d0)
                break
    return 2.0 * math.log(1.0 + bey / 100.0 / 2.0)


class RiskFreeCurve:
    def __init__(self, store: Store, fixed_rate: float | None) -> None:
        self.store = store
        self.fixed_rate = fixed_rate
        self._lock = threading.Lock()
        self._curve = store.get_json(CACHE_KEY)
        self.error: str | None = None

    @property
    def source(self) -> str:
        if self.fixed_rate is not None:
            return "RISK_FREE_RATE (.env)"
        with self._lock:
            curve = self._curve
        return f"U.S. Treasury CMT {curve['date']}" if curve else "no curve yet"

    def rate(self, days: float) -> float:
        """Continuous rate for a maturity in days (Cboe uses one per term)."""
        if self.fixed_rate is not None:
            return self.fixed_rate
        with self._lock:
            curve = self._curve
        if not curve:
            # Before the first successful download only: the VIX moves by less
            # than 0.01 pt per percentage point of rate, so 0 is a safe bound.
            return 0.0
        points = {int(k): v for k, v in curve["points"].items()}
        return continuous_rate(points, days)

    def due(self) -> bool:
        if self.fixed_rate is not None:
            return False
        with self._lock:
            curve = self._curve
        return not curve or curve.get("fetched_day") != clock.now_et().date().isoformat()

    def refresh(self) -> bool:
        year = clock.now_et().year
        try:
            curve = fetch_curve(year) or fetch_curve(year - 1)  # early January
            if not curve:
                raise ValueError("no yield rows published")
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"[:200]
            log.warning("treasury curve refresh failed: %s", self.error)
            return False
        curve["fetched_day"] = clock.now_et().date().isoformat()
        curve["fetched_at"] = datetime.now(clock.ET).isoformat(timespec="seconds")
        with self._lock:
            self._curve = curve
        self.store.set_json(CACHE_KEY, curve)
        self.error = None
        log.info("treasury curve updated (%s): 1M %.2f%%", curve["date"], curve["points"].get(30, float("nan")))
        return True
