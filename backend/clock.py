"""U.S. cash-session clock with rule-based NYSE holidays and early closes (ET).

No hard-coded date lists: holidays and 13:00 early closes are derived from the
NYSE rules for any year, so the dashboard keeps working year after year
without maintenance.

Full-day closures
    New Year's Day (Sunday -> Monday; a Saturday holiday is NOT moved to the
    prior Friday, NYSE Rule 7.2), Martin Luther King Jr. Day (3rd Mon Jan),
    Washington's Birthday (3rd Mon Feb), Good Friday, Memorial Day (last Mon
    May), Juneteenth (from 2022), Independence Day, Labor Day (1st Mon Sep),
    Thanksgiving (4th Thu Nov), Christmas. Saturday holidays are observed on
    Friday and Sunday holidays on Monday.
13:00 early closes
    July 3 when it is Mon-Thu (Independence Day on a weekday), the day after
    Thanksgiving, and December 24 when it is Mon-Thu.

Unscheduled closures (e.g. national days of mourning) cannot be predicted by
rule; ``EXTRA_HOLIDAYS`` (env, ``YYYY-MM-DD,...``) covers them without a code
change, and the feed simply shows no new data on such a day.
"""

from __future__ import annotations

import os
import time as _time_module
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
OPEN_TIME = time(9, 30)
CLOSE_TIME = time(16, 0)
EARLY_CLOSE_TIME = time(13, 0)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    last = nxt - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _easter(year: int) -> date:
    """Gregorian Easter Sunday (anonymous / Meeus algorithm)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def _observed(day: date) -> date:
    if day.weekday() == 5:      # Saturday -> Friday
        return day - timedelta(days=1)
    if day.weekday() == 6:      # Sunday -> Monday
        return day + timedelta(days=1)
    return day


def _extra_holidays() -> frozenset[date]:
    out = set()
    for part in os.getenv("EXTRA_HOLIDAYS", "").split(","):
        part = part.strip()
        if part:
            try:
                out.add(date.fromisoformat(part))
            except ValueError:
                pass
    return frozenset(out)


@lru_cache(maxsize=64)
def holidays(year: int) -> frozenset[date]:
    days = set()
    new_year = date(year, 1, 1)
    if new_year.weekday() == 6:
        days.add(new_year + timedelta(days=1))
    elif new_year.weekday() != 5:          # Saturday: no Friday make-up day
        days.add(new_year)
    days.add(_nth_weekday(year, 1, 0, 3))   # MLK Day
    days.add(_nth_weekday(year, 2, 0, 3))   # Washington's Birthday
    days.add(_easter(year) - timedelta(days=2))  # Good Friday
    days.add(_last_weekday(year, 5, 0))     # Memorial Day
    if year >= 2022:
        days.add(_observed(date(year, 6, 19)))  # Juneteenth
    days.add(_observed(date(year, 7, 4)))   # Independence Day
    days.add(_nth_weekday(year, 9, 0, 1))   # Labor Day
    days.add(_nth_weekday(year, 11, 3, 4))  # Thanksgiving
    days.add(_observed(date(year, 12, 25)))  # Christmas
    # a Saturday Jan 1 of NEXT year is not observed on this Dec 31 (Rule 7.2)
    return frozenset(d for d in days if d.year == year) | {
        d for d in _extra_holidays() if d.year == year}


@lru_cache(maxsize=64)
def early_closes(year: int) -> frozenset[date]:
    days = set()
    july3 = date(year, 7, 3)
    if july3.weekday() <= 3:                # Mon-Thu
        days.add(july3)
    days.add(_nth_weekday(year, 11, 3, 4) + timedelta(days=1))  # day after Thanksgiving
    dec24 = date(year, 12, 24)
    if dec24.weekday() <= 3:
        days.add(dec24)
    return frozenset(d for d in days if d not in holidays(year))


# --------------------------------------------------------------------------- #
# Exchange-aligned time
# --------------------------------------------------------------------------- #
# The machine clock may be off (an unsynced Windows PC drifted 6.3 s in
# testing). Live records carry Databento's send timestamp; the pipelines
# measure local-minus-gateway time and publish it here, so every age, lag and
# session decision uses the exchange's clock, not the PC's.
_offset_seconds = 0.0


def set_offset(seconds: float) -> None:
    global _offset_seconds
    _offset_seconds = float(seconds)


def offset() -> float:
    """Local clock minus exchange clock, in seconds (positive = PC is fast)."""
    return _offset_seconds


def true_time() -> float:
    """Epoch seconds on the exchange's clock."""
    return _time_module.time() - _offset_seconds


NTP_SERVERS = ("time.windows.com", "time.google.com", "time.cloudflare.com", "pool.ntp.org")
_NTP_EPOCH = 2_208_988_800          # 1900-01-01 -> 1970-01-01, seconds


def _ntp_query(host: str, timeout: float) -> float | None:
    """One SNTP (RFC 4330) exchange: local minus server clock, in seconds."""
    import socket
    import struct

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        t0 = _time_module.time()
        sock.sendto(b"\x23" + 47 * b"\0", (host, 123))      # LI 0, version 4, client
        data, _ = sock.recvfrom(512)
        t3 = _time_module.time()
    if len(data) < 48 or not 1 <= data[1] <= 15:            # stratum 0 = kiss-o'-death
        return None
    rx_s, rx_f, tx_s, tx_f = struct.unpack("!IIII", data[32:48])
    t1 = rx_s - _NTP_EPOCH + rx_f / 2**32                   # server receive
    t2 = tx_s - _NTP_EPOCH + tx_f / 2**32                   # server transmit
    server_minus_local = ((t1 - t0) + (t2 - t3)) / 2
    return -server_minus_local


def ntp_offset(servers=NTP_SERVERS, timeout: float = 2.0) -> float | None:
    """Local clock minus true UTC (s): median over the time servers that answer.

    Used before any live session exists, so the very first connection of the
    day already runs on exchange time (a fast PC clock otherwise asks the
    gateway for a replay "in the future" and the open is missed by seconds).
    """
    results = []
    for host in servers:
        try:
            value = _ntp_query(host, timeout)
        except OSError:
            continue
        if value is not None and abs(value) < 3600:
            results.append(value)
    if not results:
        return None
    results.sort()
    return results[len(results) // 2]


def utc_now() -> datetime:
    from datetime import timezone

    return datetime.fromtimestamp(true_time(), tz=timezone.utc)


def now_et() -> datetime:
    return datetime.fromtimestamp(true_time(), tz=ET)


def is_trading_day(day: date) -> bool:
    return day.weekday() < 5 and day not in holidays(day.year)


def close_time(day: date) -> time:
    return EARLY_CLOSE_TIME if day in early_closes(day.year) else CLOSE_TIME


def previous_trading_day(day: date) -> date:
    probe = day - timedelta(days=1)
    while not is_trading_day(probe):
        probe -= timedelta(days=1)
    return probe


def next_trading_day(day: date) -> date:
    probe = day + timedelta(days=1)
    while not is_trading_day(probe):
        probe += timedelta(days=1)
    return probe


def session(now: datetime | None = None) -> dict:
    """Describe the current cash session.

    ``state`` is one of ``open``, ``pre``, ``post`` or ``closed`` (weekend /
    holiday). The dates are timezone-aware ET datetimes.
    """
    now = now or now_et()
    day = now.date()
    open_at = datetime.combine(day, OPEN_TIME, tzinfo=ET)
    close_at = datetime.combine(day, close_time(day), tzinfo=ET)

    if not is_trading_day(day):
        return {
            "state": "closed",
            "label": "Weekend / exchange holiday",
            "trading_day": day.isoformat(),
            "open_at": open_at,
            "close_at": close_at,
            "is_trading_day": False,
        }

    if now < open_at:
        state, label = "pre", "Pre-market"
    elif now < close_at:
        state, label = "open", "U.S. cash session" + (" (early close 13:00)" if close_at.hour == 13 else "")
    else:
        state, label = "post", "After hours"

    return {
        "state": state,
        "label": label,
        "trading_day": day.isoformat(),
        "open_at": open_at,
        "close_at": close_at,
        "is_trading_day": True,
    }


def market_clock(now: datetime | None = None) -> dict:
    """The current or next cash session, for the open / close countdown.

    Before the close of a trading day this is that day's session; after it (or
    on a weekend / holiday) it is the next trading day's. ``prev_close_ts`` is
    the close of the session before it (the start of the "closed" stretch).
    """
    now = now or now_et()
    day = now.date()
    if not (is_trading_day(day) and now < session_close(day)):
        day = next_trading_day(day)
    prev = previous_trading_day(day)
    return {
        "day": day.isoformat(),
        "open_ts": int(session_open(day).timestamp()),
        "close_ts": int(session_close(day).timestamp()),
        "early_close": close_time(day) != CLOSE_TIME,
        "prev_close_ts": int(session_close(prev).timestamp()),
    }


def session_open(day: date) -> datetime:
    return datetime.combine(day, OPEN_TIME, tzinfo=ET)


def session_close(day: date) -> datetime:
    return datetime.combine(day, close_time(day), tzinfo=ET)


def elapsed_minutes(now: datetime | None = None) -> int:
    """Minutes elapsed since the cash open, clamped to the session length."""
    now = now or now_et()
    info = session(now)
    if not info["is_trading_day"]:
        return 0
    open_at: datetime = info["open_at"]
    close_at: datetime = info["close_at"]
    if now <= open_at:
        return 0
    if now >= close_at:
        return int((close_at - open_at).total_seconds() // 60)
    return int((now - open_at).total_seconds() // 60)


def et_day(ts) -> date:
    """ET calendar date for a pandas/numpy timestamp in UTC."""
    if hasattr(ts, "to_pydatetime"):
        ts = ts.to_pydatetime()
    if ts.tzinfo is None:
        from datetime import timezone

        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(ET).date()
