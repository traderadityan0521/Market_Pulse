"""Price-feed universe: benchmark ETFs (SPY / QQQ / IWM / DIA) + the 11 sector ETFs.

Market breadth (TICK, advance/decline, up-volume) is no longer measured on a
stock basket: it is computed from every NYSE- and Nasdaq-listed issue by
``backend/internals.py`` on its own live session, so this universe stays
fixed and small (15 symbols).
"""

from __future__ import annotations

import hashlib

from .config import BENCHMARKS, SECTORS, Settings
from .store import Store


class Universe:
    def __init__(self, settings: Settings, store: Store, weights=None) -> None:
        self.settings = settings
        self.store = store
        self.version = 0

    @property
    def symbols(self) -> tuple[str, ...]:
        bench = tuple(s for s, _, _ in BENCHMARKS)
        return tuple(sorted({*bench, *(t for t, _ in SECTORS)}))

    @property
    def digest(self) -> str:
        return hashlib.sha1(",".join(self.symbols).encode()).hexdigest()[:10]

    def describe(self) -> dict:
        return {"size": len(self.symbols), "source": "benchmark + sector ETFs"}

    def due(self) -> bool:
        return False
