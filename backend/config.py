"""Central configuration for the Equistar Sentiment Tracker.

Every value is read from the environment / ``.env`` with a sensible default;
nothing market-related is hard-coded:

* prices: Databento EQUS.MINI (live), EQUS.SUMMARY (official prior session),
  OPRA.PILLAR (SPX options -> VIX and implied SPX);
* sector weights and the internals basket: SSGA SPY holdings, daily;
* risk-free rate: U.S. Treasury curve, daily; data cost: Databento price list;
* market holidays / early closes: NYSE rules (``clock.py``).

What remains here are product definitions (which ETFs stand for ES / NQ / RTY / YM,
the 11 sector SPDRs) and operating parameters, all overridable.

Universe mapping (ETFs stand in for the index futures):
    ES  -> SPY      NQ  -> QQQ      RTY -> IWM      YM  -> DIA
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

try:  # python-dotenv is a declared dependency, but never make it mandatory
    from dotenv import dotenv_values, load_dotenv
except ImportError:  # pragma: no cover
    dotenv_values = load_dotenv = None  # type: ignore[assignment]

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
KEY_VAR = "DATABENTO_API_KEY"


# --------------------------------------------------------------------------- #
# API key resolution
# --------------------------------------------------------------------------- #
# A key that works on one machine but is rejected on another is almost always
# a *different string* reaching the SDK, not a different key. The usual causes:
#   * a stale DATABENTO_API_KEY in the Windows/user environment silently wins,
#     because python-dotenv never overrides variables that already exist;
#   * .env saved as "UTF-8 with BOM" (Notepad), so the first variable name is
#     "﻿DATABENTO_API_KEY" and is never matched;
#   * smart quotes, non-breaking / zero-width spaces, a trailing inline comment
#     or a stray CR picked up when the key was copied from a web page or chat.
# The key is therefore read from .env first (authoritative for this project),
# normalised, and fingerprinted so it can be compared with the working machine.

_INVISIBLE = dict.fromkeys(
    map(ord, "﻿​‌‍⁠   \r\n\t"), " "
)
_QUOTES = "\"'`“”‘’«»"
KEY_PREFIX = "db-"
KEY_LENGTH = 32  # "db-" + 29 alphanumerics


def clean_api_key(raw: str | None) -> str:
    """Normalise a Databento key copied from anywhere into the exact token."""
    if not raw:
        return ""
    key = str(raw).translate(_INVISIBLE).strip()
    # tolerate "DATABENTO_API_KEY=db-..." pasted as the value itself
    head, sep, tail = key.partition("=")
    if sep and head.strip().upper().endswith("API_KEY"):
        key = tail
    # drop an inline comment:  db-xxxx   # my key
    if "#" in key and not key.lstrip(_QUOTES + " ").startswith("#"):
        key = key.split("#", 1)[0]
    key = key.strip().strip(_QUOTES).strip()
    return "".join(key.split())  # a key never contains whitespace


def key_fingerprint(key: str) -> str:
    """Masked form safe for logs/UI, e.g. ``db-…a1B2 (32 chars)``."""
    if not key:
        return "<none>"
    if len(key) <= 8:
        return f"*** ({len(key)} chars)"
    return f"{key[:3]}…{key[-4:]} ({len(key)} chars)"


def key_problems(key: str) -> list[str]:
    """Format checks that explain a gateway rejection before it happens."""
    if not key:
        return ["no key found"]
    problems = []
    if not key.startswith(KEY_PREFIX):
        problems.append(f"does not start with '{KEY_PREFIX}'")
    if len(key) != KEY_LENGTH:
        problems.append(f"is {len(key)} characters long (Databento keys are {KEY_LENGTH})")
    body = key[len(KEY_PREFIX):] if key.startswith(KEY_PREFIX) else key
    if not body.isascii() or not body.isalnum():
        problems.append("contains characters other than letters and digits")
    return problems


def _resolve_api_key() -> tuple[str, str, str | None]:
    """Return ``(key, source, note)``; .env beats the inherited environment."""
    inherited = clean_api_key(os.environ.get(KEY_VAR))
    from_file = ""
    if dotenv_values is not None and ENV_FILE.is_file():
        try:
            values = dotenv_values(ENV_FILE, encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            values = {}
        # match the variable name case-insensitively and ignore stray BOM/spaces
        for name, value in values.items():
            if name and clean_api_key(name).upper() == KEY_VAR:
                from_file = clean_api_key(value)
                break
    if from_file:
        note = None
        if inherited and inherited != from_file:
            note = (
                f"a different {KEY_VAR} ({key_fingerprint(inherited)}) is set in the "
                f"system/user environment; it is ignored in favour of .env"
            )
        return from_file, ".env", note
    if inherited:
        return inherited, "environment", None
    return "", "missing", None


API_KEY, API_KEY_SOURCE, API_KEY_NOTE = _resolve_api_key()

if load_dotenv is not None and ENV_FILE.is_file():
    # .env is the project's source of truth for every other setting too.
    load_dotenv(ENV_FILE, override=True, encoding="utf-8-sig")
os.environ[KEY_VAR] = API_KEY  # child tools / SDK see the same, cleaned key


# --------------------------------------------------------------------------- #
# Universe
# --------------------------------------------------------------------------- #

# Benchmark ETFs. ``BENCHMARKS`` maps the Databento/ETF symbol to the futures
# root a trader thinks in, so labels stay familiar without any futures data.
BENCHMARKS: tuple[tuple[str, str, str], ...] = (
    ("SPY", "SPY", "ES"),
    ("QQQ", "QQQ", "NQ"),
    ("IWM", "IWM", "RTY"),
    ("DIA", "DIA", "YM"),    # Dow Jones Industrial Average
)

# 11 SPDR sector ETFs used for the sector heatmap.
SECTORS: tuple[tuple[str, str], ...] = (
    ("XLK", "Technology"),
    ("XLC", "Communication"),
    ("XLY", "Discretionary"),
    ("XLI", "Industrials"),
    ("XLF", "Financials"),
    ("XLB", "Materials"),
    ("XLV", "Health Care"),
    ("XLE", "Energy"),
    ("XLRE", "Real Estate"),
    ("XLP", "Staples"),
    ("XLU", "Utilities"),
)

# S&P 500 sector weights (%). The dashboard computes the real values daily
# from SSGA holdings (backend/weights.py); these are only the fallback used
# before the first successful download (snapshot of SPY holdings 24-Nov-2026).
# Pin your own instead with  SECTOR_WEIGHTS={"XLK": 34.9, ...}  in .env.
SECTOR_WEIGHTS_DEFAULT: dict[str, float] = {
    "XLK": 34.95,
    "XLF": 12.68,
    "XLV": 10.73,
    "XLY": 9.71,
    "XLC": 8.88,
    "XLI": 8.24,
    "XLP": 5.38,
    "XLE": 3.52,
    "XLU": 2.18,
    "XLRE": 1.90,
    "XLB": 1.74,
}


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


def _path(name: str, default: Path) -> Path:
    raw = os.getenv(name)
    return Path(raw).expanduser() if raw else default


def _sector_weights() -> dict[str, float]:
    weights = dict(SECTOR_WEIGHTS_DEFAULT)
    raw = os.getenv("SECTOR_WEIGHTS")
    if raw:
        try:
            weights.update({str(k).upper(): float(v) for k, v in json.loads(raw).items()
                            if str(k).upper() in weights})
        except (ValueError, AttributeError):
            pass
    return weights


def _costs() -> dict[str, float]:
    """Optional USD/GB override; normally read from Databento's price list."""
    raw = os.getenv("COST_PER_GB")
    if raw:
        try:
            return {str(k): float(v) for k, v in json.loads(raw).items()}
        except (ValueError, AttributeError):
            pass
    return {}


def _optional_float(name: str) -> float | None:
    raw = (os.getenv(name) or "").strip()
    try:
        return float(raw) if raw else None
    except ValueError:
        return None


# Overall SPX sentiment: component weights (%), normalised to 100.
SENTIMENT_WEIGHTS_DEFAULT: dict[str, float] = {
    "breadth": 30.0,      # NYSE + Nasdaq advancers vs decliners
    "price": 25.0,        # SPY vs prior close, vs VWAP, position in the day's range
    "flow": 20.0,         # NYSE + Nasdaq up-volume share + TICK
    "sectors": 15.0,      # index weight of sectors up vs down
    "volatility": 10.0,   # VIX change vs prior close (inverted)
}


def _sentiment_weights() -> dict[str, float]:
    """SENTIMENT_WEIGHTS={"breadth": 30, ...} in .env overrides the defaults."""
    weights = dict(SENTIMENT_WEIGHTS_DEFAULT)
    raw = os.getenv("SENTIMENT_WEIGHTS")
    if raw:
        try:
            weights.update({str(k).lower(): max(float(v), 0.0) for k, v in json.loads(raw).items()
                            if str(k).lower() in weights})
        except (ValueError, AttributeError):
            pass
    total = sum(weights.values())
    if total <= 0:
        return dict(SENTIMENT_WEIGHTS_DEFAULT)
    return {k: v * 100.0 / total for k, v in weights.items()}


def _users() -> dict[str, str]:
    """DASHBOARD_USERS=alice:secret,bob:secret2  (empty = no login required)."""
    users = {}
    for part in (os.getenv("DASHBOARD_USERS") or "").split(","):
        name, sep, password = part.strip().partition(":")
        if sep and name.strip() and password:
            users[name.strip()] = password
    return users


@dataclass(frozen=True)
class Settings:
    api_key: str = API_KEY
    api_key_source: str = API_KEY_SOURCE   # ".env" | "environment" | "missing"
    api_key_note: str | None = API_KEY_NOTE

    host: str = os.getenv("HOST", "127.0.0.1")
    # PORT=0 means "any free port" to some launchers; a desk dashboard always
    # needs a predictable address, so fall back to 8000 instead.
    port: int = _int("PORT", 8000) or 8000

    # The only dataset this app is allowed to touch.
    dataset: str = os.getenv("DATABENTO_DATASET", "EQUS.MINI").strip() or "EQUS.MINI"

    # Live gateway (included in the Standard plan). When it cannot connect the
    # app keeps working on Databento historical intraday (10-minute delayed).
    live: bool = _bool("LIVE", True)
    # Replay the current session from the open when the live socket attaches,
    # so there is no hole between the historical backfill and the live stream.
    live_replay: bool = _bool("LIVE_REPLAY", True)

    # Seconds between historical polls (only used when the live stream is down).
    # The historical delay itself is measured from the gateway, not assumed.
    poll_seconds: float = _float("POLL_SECONDS", 20.0)

    # Stop spending credits when nobody is looking at the dashboard.
    idle_timeout_seconds: int = _int("IDLE_TIMEOUT_SECONDS", 120)
    # Keep the live socket up briefly after the close to catch the final bar.
    close_grace_minutes: int = _int("CLOSE_GRACE_MINUTES", 15)
    # Historical scope: the dashboard only ever shows the current session (live)
    # and the immediately prior session. Daily bars are pulled for the prior
    # sessions only (prior close / high / low), and intraday bars older than
    # the prior session are pruned from the cache.
    prior_sessions: int = max(_int("PRIOR_SESSIONS", 1), 1)

    # Official prior-session open/high/low/close (consolidated, regular hours:
    # the values TradingView shows). EQUS.MINI's own daily bar is a UTC day
    # that includes extended hours, so it is NOT used for prior close.
    reference_dataset: str = os.getenv("REFERENCE_DATASET", "EQUS.SUMMARY").strip() or "EQUS.SUMMARY"

    # VIX computed with the Cboe methodology from SPX options (OPRA).
    vix_enabled: bool = _bool("VIX_ENABLED", True)
    options_dataset: str = os.getenv("OPTIONS_DATASET", "OPRA.PILLAR").strip() or "OPRA.PILLAR"
    # Risk-free rate: U.S. Treasury CMT curve downloaded daily (backend/rates.py).
    # Set RISK_FREE_RATE (e.g. 0.042) only to pin a fixed continuous rate.
    risk_free_rate: float | None = _optional_float("RISK_FREE_RATE")

    # Market internals (NYSE / Nasdaq TICK, ADD, up-volume) computed from every
    # NYSE- and Nasdaq-listed issue on a dedicated live session
    # (backend/internals.py). Universe: Nasdaq Trader symbol directory, daily.
    tick_enabled: bool = _bool("TICK_ENABLED", True)
    tick_listings_url: str = os.getenv(
        "TICK_LISTINGS_URL", "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt")
    tick_nasdaq_url: str = os.getenv(
        "TICK_NASDAQ_URL", "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt")
    # Replayed on (re)connect so each issue's last tick direction is known at once.
    tick_seed_seconds: int = min(max(_int("TICK_SEED_SECONDS", 600), 60), 3600)
    sentiment_weights: dict[str, float] = field(default_factory=_sentiment_weights)

    # Opening range window shown on the chart.
    opening_range_minutes: int = min(max(_int("OPENING_RANGE_MINUTES", 30), 1), 120)

    # Minimum seconds between server pushes. A push is sent as soon as new
    # data lands (checked every 50 ms), never more often than this.
    push_seconds: float = min(max(_float("PUSH_SECONDS", 0.25), 0.1), 5.0)
    # Live sessions connect this many seconds before the 09:30 open, so the
    # first regular-session second is on screen with no connection delay.
    warmup_seconds: int = min(max(_int("WARMUP_SECONDS", 90), 0), 600)

    # Self-healing: reconnect a live session that is silent this long (the
    # gateway sends a heartbeat every 10 s), or whose backlog exceeds this.
    stall_seconds: float = max(_float("STALL_SECONDS", 45.0), 20.0)
    max_queue: int = max(_int("MAX_QUEUE", 2_000_000), 100_000)

    # Access control for a shared desk: DASHBOARD_USERS=alice:pw,bob:pw2
    # (HTTP Basic). Empty = open (only safe on 127.0.0.1).
    users: dict[str, str] = field(default_factory=_users)

    # Logs: rotating files (plus console) for unattended operation.
    log_dir: Path = _path("LOG_DIR", ROOT / "data" / "logs")
    log_level: str = (os.getenv("LOG_LEVEL") or "INFO").upper()

    # Fallback weights only: live weights are computed daily (backend/weights.py).
    # Setting SECTOR_WEIGHTS in .env pins the weights and disables the download.
    sector_weights: dict[str, float] = field(default_factory=_sector_weights)
    sector_weights_override: bool = bool(os.getenv("SECTOR_WEIGHTS", "").strip())

    calendar_url: str = os.getenv(
        "CALENDAR_URL", "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
    )
    calendar_fallback_url: str = os.getenv(
        "CALENDAR_FALLBACK_URL", "https://nfs.faireconomy.media/ff_calendar_nextweek.json"
    )
    calendar_cache_seconds: int = _int("CALENDAR_CACHE_SECONDS", 1800)

    db_path: Path = _path("DB_PATH", ROOT / "data" / "market.db")
    static_dir: Path = _path("STATIC_DIR", ROOT / "static")

    cost_per_gb: dict[str, float] = field(default_factory=_costs)

    # --- derived helpers --------------------------------------------------- #
    @property
    def symbols(self) -> tuple[str, ...]:
        """Price-feed universe: benchmark ETFs + sector ETFs."""
        bench = tuple(symbol for symbol, _, _ in BENCHMARKS)
        return tuple(sorted({*bench, *(t for t, _ in SECTORS)}))

    @property
    def benchmark_symbols(self) -> tuple[str, ...]:
        return tuple(symbol for symbol, _, _ in BENCHMARKS)

    @property
    def sector_names(self) -> dict[str, str]:
        return dict(SECTORS)

    @property
    def has_key(self) -> bool:
        key = clean_api_key(self.api_key)
        placeholder = key.upper().startswith("DB-REPLACE") or "YOUR" in key.upper()[:12]
        return bool(key) and not placeholder

    @property
    def key_fingerprint(self) -> str:
        return key_fingerprint(self.api_key)

    @property
    def key_problems(self) -> list[str]:
        return key_problems(self.api_key)

    def key_report(self) -> str:
        """One line for logs: masked key, where it came from, format issues."""
        text = f"{self.key_fingerprint} from {self.api_key_source}"
        problems = self.key_problems if self.api_key else []
        if problems:
            text += " · format issue: " + "; ".join(problems)
        return text


settings = Settings()
