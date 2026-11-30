"""SQLite cache: every bar, reference value and computed series.

Concurrency model (WAL mode):
* one **writer** connection, serialised by a lock (live workers, bootstrap);
* one **reader** connection per thread, lock-free: readers never block the
  live writers and writers never block readers, so many traders' requests do
  not slow down ingestion.

Change tracking: every bar write records the oldest timestamp it touched per
dataset, so the analytics layer can refresh its in-memory day frame
incrementally instead of re-reading the whole session every second.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

SCHEMA = """
CREATE TABLE IF NOT EXISTS bars (
    dataset TEXT NOT NULL,
    symbol  TEXT NOT NULL,
    ts      INTEGER NOT NULL,   -- epoch seconds, UTC
    open    REAL, high REAL, low REAL, close REAL, volume REAL,
    PRIMARY KEY (dataset, symbol, ts)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS bars_ts ON bars (dataset, ts);

CREATE TABLE IF NOT EXISTS daily (
    dataset TEXT NOT NULL,
    symbol  TEXT NOT NULL,
    day     TEXT NOT NULL,      -- ET session date, YYYY-MM-DD
    open REAL, high REAL, low REAL, close REAL, volume REAL,
    PRIMARY KEY (dataset, symbol, day)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS usage (
    day TEXT PRIMARY KEY,
    requests INTEGER NOT NULL DEFAULT 0,
    bytes INTEGER NOT NULL DEFAULT 0,
    cost REAL NOT NULL DEFAULT 0
);
"""


def _in(symbols) -> str:
    return ",".join("?" * len(symbols))


class Store:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()          # writer only
        self._local = threading.local()          # per-thread reader
        self._readers: list[sqlite3.Connection] = []
        self._readers_lock = threading.Lock()
        self._closed = False
        # bumped on every bar write; the publisher uses it to detect changes
        self.version = 0
        self.daily_version = 0
        self._dirty: dict[str, int] = {}
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=10)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=10000")
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    # ----------------------------------------------------------- connections
    def _reader(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(str(self.path), timeout=10)
            conn.execute("PRAGMA busy_timeout=10000")
            self._local.conn = conn
            with self._readers_lock:
                self._readers.append(conn)
        return conn

    def _read_df(self, sql: str, args) -> pd.DataFrame:
        return pd.read_sql_query(sql, self._reader(), params=args)

    def _read_one(self, sql: str, args=()):
        return self._reader().execute(sql, args).fetchone()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            self._conn.close()
        with self._readers_lock:
            for conn in self._readers:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            self._readers.clear()

    def _write(self, fn) -> bool:
        with self._lock:
            if self._closed:
                return False  # shutting down: late writes are dropped quietly
            fn(self._conn)
            self._conn.commit()
            return True

    def _mark(self, dataset: str, ts: int) -> None:
        current = self._dirty.get(dataset)
        if current is None or ts < current:
            self._dirty[dataset] = ts
        self.version += 1

    def take_dirty(self, dataset: str) -> int | None:
        """Oldest bar timestamp written for ``dataset`` since the last call."""
        with self._lock:
            return self._dirty.pop(dataset, None)

    # ------------------------------------------------------------------ bars
    def upsert_bars(self, rows: list[tuple]) -> int:
        """rows: (dataset, symbol, ts, open, high, low, close, volume)."""
        if not rows:
            return 0

        def run(conn):
            conn.executemany("INSERT OR REPLACE INTO bars VALUES (?,?,?,?,?,?,?,?)", rows)
            oldest: dict[str, int] = {}
            for row in rows:
                ts = int(row[2])
                if row[0] not in oldest or ts < oldest[row[0]]:
                    oldest[row[0]] = ts
            for dataset, ts in oldest.items():
                self._mark(dataset, ts)

        return len(rows) if self._write(run) else 0

    def merge_minute(self, dataset: str, symbol: str, ts: int, price: float) -> None:
        """Fold one observation into a 1-minute OHLC row (computed series)."""
        def run(conn):
            conn.execute(
                "INSERT INTO bars VALUES (?,?,?,?,?,?,?,0) "
                "ON CONFLICT(dataset, symbol, ts) DO UPDATE SET "
                "high=MAX(high, excluded.high), low=MIN(low, excluded.low), close=excluded.close",
                (dataset, symbol, int(ts), price, price, price, price),
            )
            self._mark(dataset, int(ts))

        self._write(run)

    def merge_minutes(self, dataset: str, ts: int, values: dict[str, float]) -> None:
        """Several computed series at one minute, in a single transaction."""
        rows = [(dataset, symbol, int(ts), v, v, v, v) for symbol, v in values.items()
                if v is not None]
        if not rows:
            return

        def run(conn):
            conn.executemany(
                "INSERT INTO bars VALUES (?,?,?,?,?,?,?,0) "
                "ON CONFLICT(dataset, symbol, ts) DO UPDATE SET "
                "high=MAX(high, excluded.high), low=MIN(low, excluded.low), close=excluded.close",
                rows)
            self._mark(dataset, int(ts))

        self._write(run)

    def bars(self, dataset: str, symbols, start_ts: int | None = None,
             end_ts: int | None = None) -> pd.DataFrame:
        sql = "SELECT symbol, ts, open, high, low, close, volume FROM bars WHERE dataset=?"
        args: list = [dataset]
        if symbols:
            sql += f" AND symbol IN ({_in(symbols)})"
            args.extend(symbols)
        if start_ts is not None:
            sql += " AND ts >= ?"
            args.append(int(start_ts))
        if end_ts is not None:
            sql += " AND ts < ?"
            args.append(int(end_ts))
        sql += " ORDER BY ts"
        return self._read_df(sql, args)

    def last_ts(self, dataset: str, symbols) -> int | None:
        """Earliest newest-bar across the symbols, so nothing is left behind."""
        if not symbols:
            return None
        rows = self._reader().execute(
            f"SELECT symbol, MAX(ts) FROM bars WHERE dataset=? AND symbol IN ({_in(symbols)}) "
            f"GROUP BY symbol", [dataset, *symbols]).fetchall()
        found = {row[0]: row[1] for row in rows}
        return min(found.values()) if found else None

    def newest_by_symbol(self, dataset: str, symbols, since_ts: int) -> dict[str, int]:
        """Newest bar per symbol at or after ``since_ts`` (missing = no bars)."""
        if not symbols:
            return {}
        rows = self._reader().execute(
            f"SELECT symbol, MAX(ts) FROM bars WHERE dataset=? AND ts>=? "
            f"AND symbol IN ({_in(symbols)}) GROUP BY symbol",
            [dataset, int(since_ts), *symbols]).fetchall()
        return {row[0]: int(row[1]) for row in rows}

    def has_bars(self, dataset: str, start_ts: int, end_ts: int, symbols=None) -> bool:
        sql = "SELECT 1 FROM bars WHERE dataset=? AND ts>=? AND ts<?"
        args: list = [dataset, int(start_ts), int(end_ts)]
        if symbols:
            sql += f" AND symbol IN ({_in(symbols)})"
            args.extend(symbols)
        return self._read_one(sql + " LIMIT 1", args) is not None

    def latest_bar(self, dataset: str) -> int | None:
        row = self._read_one("SELECT MAX(ts) FROM bars WHERE dataset=?", (dataset,))
        return row[0] if row and row[0] is not None else None

    def prune_bars(self, keep_days: int = 45, *, bars_before: datetime | None = None,
                   daily_before: date | None = None) -> None:
        """Drop cached history the dashboard no longer shows."""
        if bars_before is None:
            bars_before = datetime.now(timezone.utc) - timedelta(days=keep_days)
        if daily_before is None:
            daily_before = date.today() - timedelta(days=400)

        def run(conn):
            conn.execute("DELETE FROM bars WHERE ts < ?", (int(bars_before.timestamp()),))
            conn.execute("DELETE FROM daily WHERE day < ?", (daily_before.isoformat(),))
            self.version += 1
            self.daily_version += 1

        self._write(run)

    # ----------------------------------------------------------------- daily
    def upsert_daily(self, rows: list[tuple]) -> int:
        """rows: (dataset, symbol, day, open, high, low, close, volume)."""
        if not rows:
            return 0

        def run(conn):
            conn.executemany("INSERT OR REPLACE INTO daily VALUES (?,?,?,?,?,?,?,?)", rows)
            self.version += 1
            self.daily_version += 1

        return len(rows) if self._write(run) else 0

    def daily(self, dataset: str, symbols) -> pd.DataFrame:
        sql = "SELECT symbol, day, open, high, low, close, volume FROM daily WHERE dataset=?"
        args: list = [dataset]
        if symbols:
            sql += f" AND symbol IN ({_in(symbols)})"
            args.extend(symbols)
        sql += " ORDER BY day"
        return self._read_df(sql, args)

    # ------------------------------------------------------------------ meta
    def meta_get(self, key: str) -> str | None:
        row = self._read_one("SELECT value FROM meta WHERE key=?", (key,))
        return row[0] if row else None

    def meta_set(self, key: str, value: str) -> None:
        self._write(lambda conn: conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)", (key, value)))

    def meta_prune(self, prefix: str, keep_after: str) -> None:
        """Delete ``prefix<suffix>`` keys whose suffix sorts before ``keep_after``."""
        self._write(lambda conn: conn.execute(
            "DELETE FROM meta WHERE key LIKE ? AND substr(key, ?) < ?",
            (prefix + "%", len(prefix) + 1, keep_after)))

    def set_json(self, key: str, payload) -> None:
        self.meta_set(key, json.dumps(payload))

    def get_json(self, key: str):
        raw = self.meta_get(key)
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return None

    # ----------------------------------------------------------------- usage
    def usage_add(self, day: str, requests: int, nbytes: int, cost: float) -> None:
        self._write(lambda conn: conn.execute(
            "INSERT INTO usage (day, requests, bytes, cost) VALUES (?,?,?,?) "
            "ON CONFLICT(day) DO UPDATE SET requests=requests+excluded.requests, "
            "bytes=bytes+excluded.bytes, cost=cost+excluded.cost",
            (day, int(requests), int(nbytes), float(cost))))

    def usage_get(self, day: str) -> dict:
        row = self._read_one("SELECT requests, bytes, cost FROM usage WHERE day=?", (day,))
        if not row:
            return {"requests": 0, "bytes": 0, "cost": 0.0}
        return {"requests": row[0], "bytes": row[1], "cost": row[2]}
