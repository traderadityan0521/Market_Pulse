"""Free U.S. economic calendar (ForexFactory weekly JSON, no API key).

The feed is public and free; it is cached for 30 minutes and persisted so a
restart does not re-download it. Only USD events are used.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

from .config import Settings
from .store import Store

log = logging.getLogger("equistar.calendar")
ET = ZoneInfo("America/New_York")
IMPACT_RANK = {"High": 3, "Medium": 2, "Low": 1, "Holiday": 0}
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Equistar/1.0"


class EconomicCalendar:
    def __init__(self, settings: Settings, store: Store) -> None:
        self.settings = settings
        self.store = store
        self._lock = threading.RLock()
        self._events: list[dict] = []
        self._updated: datetime | None = None
        self._fetched_monotonic = 0.0
        self._error: str | None = None
        self.version = 0
        cached = store.get_json("calendar:cache")
        if cached and cached.get("events"):
            self._events = cached["events"]
            try:
                self._updated = datetime.fromisoformat(cached["updated"])
            except (KeyError, TypeError, ValueError):
                self._updated = None
            if self._updated is not None:
                # Treat the persisted copy as fresh for its remaining lifetime, so
                # restarts do not hammer the free feed (it answers 429 quickly).
                age = (datetime.now(ET) - self._updated).total_seconds()
                self._fetched_monotonic = time.monotonic() - max(age, 0.0)

    # ------------------------------------------------------------------ fetch
    def _download(self, url: str) -> list[dict]:
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=12) as response:
            payload = json.loads(response.read().decode("utf-8"))
        return payload if isinstance(payload, list) else []

    def refresh(self, force: bool = False) -> None:
        with self._lock:
            age = time.monotonic() - self._fetched_monotonic
            if not force and self._events and age < self.settings.calendar_cache_seconds:
                return
            raw: list[dict] = []
            error = None
            retry_in = 120.0
            for url in (self.settings.calendar_url, self.settings.calendar_fallback_url):
                try:
                    raw = self._download(url)
                    if raw:
                        break
                except urllib.error.HTTPError as exc:
                    if exc.code == 429:
                        retry_in = 900.0  # rate limited: back off 15 minutes
                        error = error or "calendar feed rate-limited, retrying later"
                        log.info("calendar feed rate-limited (%s), backing off", url)
                    elif exc.code == 404 and url == self.settings.calendar_fallback_url:
                        log.debug("next-week calendar not published yet (%s)", url)
                    else:
                        error = f"HTTP {exc.code}: {exc.reason}"
                        log.warning("calendar download failed (%s): %s", url, exc)
                except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
                    error = f"{type(exc).__name__}: {exc}"
                    log.warning("calendar download failed (%s): %s", url, exc)
            if not raw:
                self._error = error or "empty calendar response"
                self._fetched_monotonic = time.monotonic() - max(
                    self.settings.calendar_cache_seconds - retry_in, 0.0
                )  # retry later, not in a tight loop
                return

            events: list[dict] = []
            for item in raw:
                if str(item.get("country", "")).upper() != "USD":
                    continue
                try:
                    stamp = datetime.fromisoformat(str(item["date"]))
                except (KeyError, ValueError):
                    continue
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=ET)
                local = stamp.astimezone(ET)
                impact = str(item.get("impact", "Low")).title()
                events.append(
                    {
                        "time": local.isoformat(timespec="minutes"),
                        "title": str(item.get("title", "")).strip(),
                        "impact": impact if impact in IMPACT_RANK else "Low",
                        "forecast": str(item.get("forecast", "") or ""),
                        "previous": str(item.get("previous", "") or ""),
                    }
                )
            events.sort(key=lambda e: e["time"])
            self._events = events
            self._updated = datetime.now(ET)
            self._error = None
            self._fetched_monotonic = time.monotonic()
            self.version += 1
            self.store.set_json(
                "calendar:cache",
                {"updated": self._updated.isoformat(), "events": events},
            )

    # ------------------------------------------------------------------- read
    def payload(self, now: datetime | None = None) -> dict:
        from . import clock

        now = now or clock.now_et()
        today = now.astimezone(ET).date()
        with self._lock:
            events = sorted(
                self._events, key=lambda e: (e["time"], -IMPACT_RANK.get(e["impact"], 0))
            )
            upcoming = [e for e in events if datetime.fromisoformat(e["time"]) >= now]
            important = [e for e in upcoming if IMPACT_RANK.get(e["impact"], 0) >= 2]
            releases = [e for e in upcoming if e["impact"] != "Holiday"]
            # next market-moving release; a holiday only when nothing else is left
            next_event = (important or releases or upcoming or [None])[0]
            # Today's already-released events stay on the board (marked), then
            # everything still to come this week.
            board = []
            for e in events:
                stamp = datetime.fromisoformat(e["time"])
                if stamp.astimezone(ET).date() >= today:   # today (released or not) + rest of week
                    board.append({**e, "released": stamp < now})
            return {
                "updated": self._updated.isoformat(timespec="seconds") if self._updated else None,
                # A cached week of events is still correct: only surface the
                # download error when there is nothing to show.
                "error": None if self._events else self._error,
                "next": next_event,
                "upcoming": board[:20],
                "source": "ForexFactory weekly feed (USD) · times ET",
            }
