"""Live ingestion pipeline: receiver -> queue -> worker.

Why
---
Iterating a ``databento.Live`` client goes through the SDK's internal record
queue. When the consumer is slower than the gateway, that queue fills, the SDK
logs ``record queue is full`` and *pauses reading the socket*: latency grows,
prices go stale and the gateway may eventually drop the slow reader.

Design
------
::

    Databento gateway
          │  (SDK socket thread)
          ▼
    receive(record)      ← O(1): stamp + deque.append, nothing else
          │
          ▼
    deque (lock-free in CPython, unbounded, never pauses the socket)
          │
          ▼
    worker thread        ← drains in batches, processes, flushes on a tick
          │
          ▼
    SQLite / engine state → snapshot publisher (SSE)

* The SDK's iteration queue is never enabled (records arrive via
  ``add_callback``), so the socket is always read at full speed.
* Batching amortises per-record overhead (locks, SQLite commits) across
  thousands of records; quote streams are conflated naturally because only
  the latest quote per instrument is kept.
* Metrics (depth, queue latency, throughput) are exposed so backlog is visible
  on the dashboard and in ``/api/health`` instead of being discovered late.
* ``LiveConnection`` owns one gateway session with automatic reconnect; the
  replay start is recomputed from the cache on every (re)connect, so a
  disconnect or restart never leaves a hole in the data.
"""

from __future__ import annotations

import collections
import logging
import threading
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Callable, Iterable

from . import clock

log = logging.getLogger("equistar.pipeline")


class Pipeline:
    """Single-consumer queue between the SDK callback thread and a worker."""

    def __init__(self, name: str, process: Callable[[list], None],
                 on_tick: Callable[[], None] | None = None, tick_seconds: float = 0.25,
                 max_batch: int = 50_000) -> None:
        self.name = name
        self._process = process
        self._on_tick = on_tick
        self._tick_seconds = tick_seconds
        self._max_batch = max_batch
        self._queue: collections.deque = collections.deque()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # metrics (written by the worker, read by the API: plain ints/floats)
        self.received = 0
        self.processed = 0
        self.max_depth = 0
        self.last_latency_ms = 0.0
        self.peak_latency_ms = 0.0
        self.last_batch = 0
        self.last_batch_ms = 0.0
        self.errors = 0
        self.last_receive = 0.0
        self._offsets: collections.deque = collections.deque(maxlen=300)
        self._rate_mark = (time.monotonic(), 0)
        self.rate = 0.0

    # ------------------------------------------------------------- receiver
    def receive(self, record) -> None:
        """SDK callback (socket thread). Must stay O(1) and never raise."""
        now = time.monotonic()
        self._queue.append((now, record))
        self.last_receive = now
        self.received += 1
        if self.received % 20 == 0:
            # clock check: local receive time minus the gateway's send time
            sent = getattr(record, "ts_out", 0)
            if sent:
                self._offsets.append(time.time() - sent / 1e9)
        if not self._wake.is_set():
            self._wake.set()     # worker processes now, not at its next poll

    @property
    def clock_offset(self) -> float | None:
        """Local minus gateway clock (s). The minimum over recent samples
        removes network delay, leaving the machine's clock error (+ a few ms)."""
        samples = list(self._offsets)
        return min(samples) if len(samples) >= 5 else None

    # --------------------------------------------------------------- worker
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name=f"pipe-{self.name}", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def clear(self) -> None:
        """Drop anything still queued (used before a replay re-sends it)."""
        self._queue.clear()

    @property
    def depth(self) -> int:
        return len(self._queue)

    def _drain(self) -> list:
        queue, batch = self._queue, []
        pop = queue.popleft
        for _ in range(min(len(queue), self._max_batch)):
            batch.append(pop())
        return batch

    def _run(self) -> None:
        last_tick = 0.0
        while not self._stop.is_set():
            if not self._queue:          # sleep only when there is nothing to do
                self._wake.wait(self._tick_seconds)
                self._wake.clear()
            while True:
                depth = len(self._queue)
                if depth > self.max_depth:
                    self.max_depth = depth
                batch = self._drain()
                if not batch:
                    break
                started = time.monotonic()
                latency = (started - batch[0][0]) * 1000.0
                self.last_latency_ms = latency
                self.peak_latency_ms = max(self.peak_latency_ms * 0.995, latency)
                try:
                    self._process([record for _, record in batch])
                except Exception:
                    self.errors += 1
                    log.exception("%s pipeline: batch processing failed", self.name)
                self.processed += len(batch)
                self.last_batch = len(batch)
                self.last_batch_ms = (time.monotonic() - started) * 1000.0
                if time.monotonic() - last_tick >= self._tick_seconds:
                    break  # keep the tick cadence even under a heavy replay
            now = time.monotonic()
            if now - last_tick >= self._tick_seconds:
                last_tick = now
                if self._on_tick is not None:
                    try:
                        self._on_tick()
                    except Exception:
                        self.errors += 1
                        log.exception("%s pipeline: tick failed", self.name)
                mark_t, mark_n = self._rate_mark
                if now - mark_t >= 2.0:
                    self.rate = (self.processed - mark_n) / (now - mark_t)
                    self._rate_mark = (now, self.processed)
        # final drain so nothing received before stop is lost
        batch = self._drain()
        if batch:
            try:
                self._process([record for _, record in batch])
            except Exception:
                log.exception("%s pipeline: final batch failed", self.name)
        if self._on_tick is not None:
            try:
                self._on_tick()
            except Exception:
                log.exception("%s pipeline: final tick failed", self.name)

    def metrics(self) -> dict:
        idle = len(self._queue) == 0
        return {
            "depth": len(self._queue),
            "max_depth": self.max_depth,
            "latency_ms": 0.0 if idle else round(self.last_latency_ms, 1),
            "peak_latency_ms": round(self.peak_latency_ms, 1),
            "rate_per_s": round(self.rate, 1),
            "received": self.received,
            "processed": self.processed,
            "last_batch": self.last_batch,
            "last_batch_ms": round(self.last_batch_ms, 2),
            "errors": self.errors,
            "clock_offset_s": None if self.clock_offset is None else round(self.clock_offset, 3),
        }


@dataclass
class Subscription:
    schema: str
    symbols: list[str]
    start: object = None          # datetime | None (intraday replay start)
    stype_in: str = "raw_symbol"


class LiveConnection:
    """One Databento live session feeding a Pipeline, with reconnect.

    ``plan()`` is called on every (re)connect and returns the dataset and the
    subscriptions, so replay starts are always recomputed from the cache.
    """

    def __init__(self, name: str, key: str, pipeline: Pipeline,
                 plan: Callable[[], tuple[str, Iterable[Subscription]] | None],
                 on_state: Callable[[str, str], None],
                 is_permanent: Callable[[Exception], bool],
                 describe: Callable[[Exception], str],
                 heartbeat_s: int = 10, stall_seconds: float = 45.0,
                 max_queue: int = 2_000_000) -> None:
        self.name = name
        self._stall_seconds = stall_seconds
        self._max_queue = max_queue
        self._key = key
        self.pipeline = pipeline
        self._plan = plan
        self._on_state = on_state
        self._is_permanent = is_permanent
        self._describe = describe
        self._heartbeat = heartbeat_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._client = None
        self.connected = False
        self.disabled = False
        self.reconnects = 0

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and not self._stop.is_set())

    def start(self) -> None:
        if self.disabled or self.running:
            return
        self._stop.clear()
        self.pipeline.start()
        self._thread = threading.Thread(target=self._run, name=f"live-{self.name}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Non-blocking for the caller beyond a short, bounded join."""
        self._stop.set()
        client, self._client = self._client, None
        if client is not None:
            try:
                client.stop()
            except Exception:
                pass
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(3.0)
        self.pipeline.stop()
        self.connected = False

    def _on_exception(self, exc: Exception) -> None:
        log.error("%s: callback error: %s", self.name, exc)

    @staticmethod
    def _effective_start(start, live_only: bool):
        """Replay start actually sent to the gateway.

        A start at (or after) "now" has nothing to replay and is rejected by
        the gateway as "in the future" when the clocks differ even slightly,
        so it is sent as a plain live subscription instead. After such a
        rejection (``live_only``) the margin widens to a minute: nothing that
        recent can have been missed, because the session never ran.
        """
        if start is None:
            return None
        margin = 60.0 if live_only else 1.0
        if start >= clock.utc_now() - timedelta(seconds=margin):
            return None
        return start

    def _run(self) -> None:  # pragma: no cover - network thread
        delay = 2.0
        live_only = False
        while not self._stop.is_set():
            client = None
            try:
                import databento as db

                plan = self._plan()
                if plan is None:
                    self._on_state("idle", "nothing to subscribe")
                    self._stop.wait(0.5)     # re-plan quickly: the open must not be missed
                    continue
                dataset, subs = plan
                # Records still queued from a dropped session are re-sent by the
                # replay (planned from the cache above), so they can be discarded.
                self.pipeline.clear()
                # ts_out: the gateway stamps its send time on every record, which
                # lets the pipeline measure (and correct) a wrong machine clock
                client = db.Live(key=self._key, heartbeat_interval_s=self._heartbeat, ts_out=True)
                client.add_callback(self.pipeline.receive, self._on_exception)
                for sub in subs:
                    client.subscribe(dataset=dataset, schema=sub.schema, symbols=sub.symbols,
                                     stype_in=sub.stype_in,
                                     start=self._effective_start(sub.start, live_only))
                client.start()
                self._client = client
                self.connected = True
                delay = 2.0
                self._on_state("ok", "connected")
                started = time.monotonic()
                while not self._stop.is_set() and client.is_connected():
                    self._stop.wait(0.5)
                    if live_only and time.monotonic() - started > 5:
                        live_only = False    # session accepted: normal replay next time
                    # watchdog: the gateway heartbeats every few seconds, so
                    # silence means a dead connection the socket has not noticed
                    last = max(self.pipeline.last_receive, started)
                    if time.monotonic() - last > self._stall_seconds:
                        raise ConnectionError(
                            f"no data or heartbeat for {self._stall_seconds:.0f} s (stalled)")
                    if self.pipeline.depth > self._max_queue:
                        # the replay on reconnect re-sends everything not yet stored
                        raise ConnectionError(
                            f"backlog of {self.pipeline.depth} records exceeds {self._max_queue}")
                if not self._stop.is_set():
                    client.block_for_close(timeout=2)   # surfaces the close reason, if any
                    raise ConnectionError("gateway closed the session")
            except Exception as exc:
                self.connected = False
                if self._stop.is_set():
                    break
                if "start time in the future" in str(exc).lower() and not live_only:
                    # machine clock ahead of the gateway: nothing to replay yet,
                    # so reconnect live-only immediately instead of backing off
                    live_only = True
                    log.info("%s: replay start is ahead of the gateway clock; "
                             "reconnecting live-only now", self.name)
                    continue
                message = self._describe(exc)
                self.reconnects += 1
                self._on_state("error", message)
                log.warning("%s live session failed: %s", self.name, message)
                if self._is_permanent(exc):
                    self.disabled = True
                    return
                delay = min(delay * 2, 60.0)
            finally:
                self.connected = False
                self._client = None
                if client is not None:
                    try:
                        client.stop()
                    except Exception:
                        pass
            if not self._stop.is_set():
                self._stop.wait(delay)
        self._on_state("idle", "stopped")
