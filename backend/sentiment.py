"""Overall SPX sentiment: one score from -100 (bearish) to +100 (bullish).

Every input is live market data already on the dashboard; nothing is assumed.
Each component is scored on [-100, +100] and combined with configurable
weights (``SENTIMENT_WEIGHTS``; default 30/25/20/15/10):

======================  ======================================================
Market breadth          NYSE + Nasdaq (advancers - decliners) / (advancers +
                        decliners), vs prior close
SPX price action        mean of: SPY change vs prior close (+/-1% = +/-100),
                        SPY vs session VWAP (+/-0.25% = +/-100), and SPY's
                        position in the day's range (low = -100, high = +100)
Volume and TICK         mean of: NYSE + Nasdaq up-volume share ((share - 50%)
                        x 2) and the 5-minute average of NYSE TICK + Nasdaq
                        TICK (+/-20 % of the issues = +/-100)
Sector participation    index weight of sectors up minus sectors down vs
                        their prior close, over the total weight
Volatility              VIX change vs prior close, inverted (-5% = +100)
======================  ======================================================

A component without data is left out and the others are re-weighted; the
share of weight that was available is reported as ``coverage``. Below 50 %
coverage no score is shown.

Contribution of a component = its score x its (re-weighted) weight / 100, so
the contributions add up to the overall score exactly.
"""

from __future__ import annotations

PRICE_FULL_PCT = 1.0        # SPY +/-1 % vs prior close -> +/-100
VWAP_FULL_PCT = 0.25        # SPY +/-0.25 % vs VWAP      -> +/-100
TICK_FULL_DEFAULT = 1300.0  # 5-min avg NYSE+Nasdaq TICK -> +/-100 (when no scale is given)
VIX_FULL_PCT = 5.0          # VIX -/+5 % vs prior close  -> +/-100
MIN_COVERAGE = 50.0

NAMES = {
    "breadth": "Market breadth",
    "price": "SPX price action",
    "flow": "Volume and TICK",
    "sectors": "Sector participation",
    "volatility": "Volatility",
}
# label thresholds (also the zones of the gauge): -100 -60 -25 +25 +60 +100
ZONES = ((-60, "Strongly bearish"), (-25, "Bearish"), (25, "Neutral"),
         (60, "Bullish"), (101, "Strongly bullish"))


def _clamp(x: float) -> float:
    return max(-1.0, min(1.0, x))


def _finite(*values) -> bool:
    return all(isinstance(v, (int, float)) and v == v and abs(v) != float("inf") for v in values)


def _mean(parts: list[float]) -> float | None:
    return sum(parts) / len(parts) if parts else None


def label_of(score: float) -> str:
    for limit, name in ZONES:
        if score < limit:
            return name
    return ZONES[-1][1]


# ------------------------------------------------------------------ components
def _combined(internals: dict | None) -> dict:
    return (internals or {}).get("combined") or {}


def breadth(internals: dict | None) -> tuple[float | None, str]:
    """NYSE + Nasdaq: (advancers - decliners) / (advancers + decliners)."""
    c = _combined(internals)
    adv, dec = c.get("advancers") or 0, c.get("decliners") or 0
    if adv + dec <= 0:
        return None, "NYSE / Nasdaq breadth not available"
    return _clamp((adv - dec) / (adv + dec)) * 100, f"NYSE+Nasdaq {adv:,} up · {dec:,} down"


def price_action(spy: dict | None) -> tuple[float | None, str]:
    if not spy:
        return None, "SPY not available"
    parts, notes = [], []
    change, last = spy.get("from_prev_pct"), spy.get("last")
    if _finite(change):
        parts.append(_clamp(change / PRICE_FULL_PCT))
        notes.append(f"{change:+.2f}% vs prev close")
    vwap = spy.get("vwap")
    if _finite(last, vwap) and vwap > 0:
        gap = (last / vwap - 1) * 100
        parts.append(_clamp(gap / VWAP_FULL_PCT))
        notes.append(f"{gap:+.2f}% vs VWAP")
    high, low = spy.get("high"), spy.get("low")
    if _finite(last, high, low) and high > low:
        position = (last - low) / (high - low)
        parts.append(_clamp(position * 2 - 1))
        notes.append(f"{position * 100:.0f}% of day range")
    score = _mean(parts)
    return (score * 100 if score is not None else None), " · ".join(notes) or "no SPY data"


def flow(internals: dict | None) -> tuple[float | None, str]:
    """NYSE + Nasdaq up-volume share and 5-minute average TICK (NYSE + Nasdaq)."""
    parts, notes = [], []
    c = _combined(internals)
    up = c.get("up_volume_pct")
    if _finite(up):
        parts.append(_clamp((up - 50.0) / 50.0))
        notes.append(f"{up:.0f}% up volume")
    avg = c.get("tick_avg")
    if _finite(avg):
        full = c.get("full_scale")
        parts.append(_clamp(avg / (full if _finite(full) and full > 0 else TICK_FULL_DEFAULT)))
        notes.append(f"TICK 5m avg {avg:+.0f}")
    score = _mean(parts)
    return (score * 100 if score is not None else None), " · ".join(notes) or "no volume data"


def sectors(rows: list[dict] | None) -> tuple[float | None, str]:
    rows = [r for r in rows or [] if _finite(r.get("from_prev_pct"))]
    if not rows:
        return None, "sectors not available"
    weighted = [r for r in rows if _finite(r.get("weight")) and r["weight"] > 0]
    up = sum(1 for r in rows if r["from_prev_pct"] > 0)
    down = sum(1 for r in rows if r["from_prev_pct"] < 0)
    if weighted:
        total = sum(r["weight"] for r in weighted)
        net = sum(r["weight"] * ((r["from_prev_pct"] > 0) - (r["from_prev_pct"] < 0))
                  for r in weighted)
        up_w = sum(r["weight"] for r in weighted if r["from_prev_pct"] > 0)
        return _clamp(net / total) * 100, f"{up} of {len(rows)} up · {up_w / total * 100:.0f}% of weight"
    return _clamp((up - down) / len(rows)) * 100, f"{up} of {len(rows)} up"


def volatility(vix: dict | None) -> tuple[float | None, str]:
    change = (vix or {}).get("from_prev_pct")
    if not _finite(change):
        return None, "VIX not available"
    return _clamp(-change / VIX_FULL_PCT) * 100, f"VIX {change:+.1f}% vs prev close"


# ------------------------------------------------------------------- combined
def compute(weights: dict[str, float], *, internals: dict | None, spy: dict | None,
            sector_rows: list[dict] | None, vix: dict | None,
            previous: float | None = None) -> dict:
    """Weighted score; ``previous`` is the score 5 minutes earlier (if known)."""
    raw = {
        "breadth": breadth(internals),
        "price": price_action(spy),
        "flow": flow(internals),
        "sectors": sectors(sector_rows),
        "volatility": volatility(vix),
    }
    total = sum(weights.get(k, 0.0) for k in raw)
    available = sum(weights.get(k, 0.0) for k, (s, _) in raw.items() if s is not None)
    coverage = available / total * 100 if total else 0.0
    components = []
    for key, (score, detail) in raw.items():
        weight = weights.get(key, 0.0)
        effective = weight / available * 100 if score is not None and available else 0.0
        components.append({
            "key": key, "name": NAMES[key], "weight": round(weight, 1),
            "score": None if score is None else round(score, 1),
            "contribution": None if score is None else round(score * effective / 100, 1),
            "detail": detail,
        })
    if coverage < MIN_COVERAGE:
        return {"score": None, "label": "Insufficient data", "coverage": round(coverage),
                "components": components, "change_5m": None}
    value = sum(score * weights.get(key, 0.0) / available
                for key, (score, _) in raw.items() if score is not None)
    value = max(-100.0, min(100.0, value))
    score = int(round(value))
    return {
        "score": score,
        "value": round(value, 2),
        "label": label_of(score),
        "coverage": round(coverage),
        "components": components,
        "change_5m": None if previous is None else round(value - previous, 1),
    }
