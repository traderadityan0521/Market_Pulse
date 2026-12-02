# Equistar · Sentiment Tracker
[40 Basket-Stock
#	Stock	Weight	#	Stock	Weight
1	AAPL	8.30%	  21	COST	0.77%
2	MSFT	5.81%	  22	CVX	0.67%
3	NVDA	5.78%	  23	PG	0.64%
4	AMZN	3.96%	  24	PLTR	0.63%
5	GOOGL	2.56%	  25	CSCO	0.61%
6	AVGO	2.36%	  26	KO	0.60%
7	META	2.20%	  27	HD	0.57%
8	GOOG	2.05%	  28	MRK	0.55%
9	TSLA	1.79%	  29	GE	0.53%
10	LLY	1.77%	  30	BAC	0.51%
11	BRK.B	1.72%	31	UNH	0.50%
12	JPM	1.36%	  32	PANW	0.47%
13	V	1.16%	    33	PM	0.46%
14	MU	1.16%	  34	INTC	0.45%
15	AMD	1.10%	  35	RTX	0.42%
16	JNJ	1.05%	  36	CAT	0.41%
17	XOM	1.05%	  37	TXN	0.41%
18	WMT	0.94%	  38	AMGN	0.41%
19	MA	0.86%	  39	AMAT	0.41%
20	ABBV	0.82%	40	NFLX	0.40%
]
A live U.S. market overview for a trading desk: benchmark ETFs (SPY / QQQ / IWM / DIA
for ES / NQ / RTY / YM), a computed VIX and implied SPX, candlestick chart, NYSE /
Nasdaq market internals, a weight-ordered sector heatmap and the U.S. economic calendar.
Built to run unattended and to be shared by many traders at once.

**No hard-coded market data.** Every value comes from a live source and is
refreshed automatically:

| Item | Source | Refresh |
|---|---|---|
| SPY, QQQ, IWM, DIA, sector ETFs | Databento `EQUS.MINI` live `ohlcv-1s` | every second |
| Prior close / high / low (official, regular hours) | Databento `EQUS.SUMMARY` `ohlcv-1d` | daily |
| VIX (Cboe methodology) | Databento `OPRA.PILLAR` SPX/SPXW options | every second |
| SPX (implied, put-call parity on the nearest expiry) | Databento `OPRA.PILLAR` | every second |
| Risk-free rate for the VIX | U.S. Treasury daily par yield curve | daily |
| S&P 500 sector weights | SSGA SPY + Select Sector SPDR holdings | daily |
| NYSE and Nasdaq TICK, ADD (advancers − decliners), up-volume share — every NYSE- and Nasdaq-listed issue | Databento `EQUS.MINI` live `ohlcv-1s` (mid-session restarts rebuild the day from `ohlcv-1m`); universe from the Nasdaq Trader symbol directory; prior official closes (`EQUS.SUMMARY`) | every second (universe, closes daily) |
| Overall SPX sentiment (−100…+100) | Computed from breadth, SPY price action, NYSE + Nasdaq up-volume and TICK, sectors, VIX (`backend/sentiment.py`) | every second |
| Exchange time | NTP at startup, then Databento gateway timestamps (a wrong PC clock is compensated) | continuous |
| Economic calendar | ForexFactory weekly feed (USD) | 30 min |
| Market holidays / early closes | NYSE rules (`backend/clock.py`) | computed for any year |
| Data cost meter | Databento price list | daily |

Accuracy checks against official values: VIX closes 11‑23 / 11‑24 / 11‑25:
26.63 / 26.36 / 28.25 vs Cboe 26.62 / 26.36 / 28.29. Implied SPX tracks the
cash index to within a few points (≈0.05%); at the close it can differ by the
closing-auction move, so it is labelled *implied*.

---

## Deploy

```powershell
python -m pip install -r requirements.txt
copy .env.example .env          # set DATABENTO_API_KEY (and DASHBOARD_USERS for a shared desk)
python app.py                   # http://127.0.0.1:8000 · Ctrl+C stops it within a second
```

**Unattended on Windows** (starts with the machine, restarts on crash or hang):

```powershell
# elevated PowerShell, once
powershell -ExecutionPolicy Bypass -File deploy\windows\install-autostart.ps1
# remove:  ... install-autostart.ps1 -Uninstall
```

`deploy/windows/run-forever.ps1` supervises the process: it restarts it when it
exits and kills/restarts it if `/healthz` stops answering three times in a row,
with exponential back-off.

**Linux / Docker**: `docker compose -f deploy/docker-compose.yml up -d`
(restart policy, health check, `data/` volume). The Dockerfile was written for
this stack but was not built on the development machine.

**Shared desk**: set `HOST=0.0.0.0` and `DASHBOARD_USERS=alice:pw,bob:pw2`;
traders open `http://<server>:8000` and log in once (HTTP Basic). Put it behind
your HTTPS reverse proxy if traffic leaves the office network.

> Market-data licensing: showing exchange data (equities, OPRA) to several
> people may require display/redistribution entitlements under your Databento
> and exchange agreements. Confirm your licence covers the number of users.

---

## Runs without human intervention

* **Live sessions start and stop with the market** (09:30–16:00 ET equities,
  until 16:15 for SPX options; 13:00 / 13:15 on early-close days). They
  connect `WARMUP_SECONDS` (90) before the open on exchange time (NTP-checked
  at startup), so the first second of the session is on screen immediately.
  A replay start the gateway rejects as "in the future" is retried live-only
  at once.
* **No push delay**: a snapshot is pushed as soon as new data lands (checked
  every 50 ms, at most every `PUSH_SECONDS` = 0.25 s); measured data age on
  screen ≈ 0.5–0.7 s after the end of each 1-second bar.
* **No gaps**: every connect or reconnect replays from the newest stored minute;
  minutes missed while the app was down are backfilled from history.
* **Self-healing feeds**: a silent session (no data or heartbeat for
  `STALL_SECONDS`) or a runaway backlog (`MAX_QUEUE`) forces a reconnect;
  transient Databento errors (5xx / timeouts) are retried with back-off; a feed
  disabled by an error is retried automatically the next day.
* **Daily maintenance**: weights, internals listings + prior closes, Treasury curve, prior-session
  reference, option definitions, cache pruning, meta clean-up.
* **Logs**: `data/logs/equistar.log` (rotating 10 MB × 5) and
  `data/logs/supervisor.log`.
* **Health**: `GET /healthz` (liveness, no login) and `GET /api/health`
  (200 healthy / 503 with the list of problems: stalled loop, no live trades in
  session, missing key …) for any monitoring system.

## Efficient for many traders

```
Databento gateway ─► receiver (callback, O(1)) ─► queue ─► worker (batches)
                                                             │
                                                SQLite (WAL: lock-free readers)
                                                             │
                          snapshot built once per second (incremental, ~50 ms)
                                                             │
                     encoded once ─► every trader's stream (full once, then ticks)
```

* The SDK's internal queue is never used, so the socket is always read at full
  speed (no "record queue is full", no back-pressure delay).
* One snapshot build serves every viewer; a new trader receives the latest
  full payload (≈100 KB) immediately, then ≈15 KB ticks.
* Measured: 50 simultaneous traders all served in a median 18 ms, 0.25 s of
  server CPU in total.

---

## Panels

| Block | Content |
|---|---|
| Header | LIVE / SYNCING / DELAYED, age of the last trade, ET clock, **Mini view** button: a small always-on-top window (Document Picture-in-Picture on Chrome / Edge, pop-up elsewhere) with SPX sentiment, TICK NYSE / Nasdaq, VIX and implied SPX plus plain-English hints; it reuses the main page's data |
| Market clock | Countdown to the opening bell (live MM:SS in the final hour) and to the close (power hour, closing cross); session phase and progress with opening-range / power-hour / MOC markers; holidays and early closes from the server; alerts at 60 · 15 · 5 · 1 min, opening / closing bell, opening-range end and MOC imbalances, with optional sound (🔔, remembered per browser) |
| Sentiment (top right) | Overall SPX sentiment score with gauge, 5-minute change, coverage; hover for the component breakdown |
| Cards | SPX (implied), SPY·ES, QQQ·NQ, IWM·RTY, DIA·YM, VIX (computed), TICK NYSE | Nasdaq (session high/low), next U.S. release with countdown |
| Chart | Candles 1m / 5m / 15m / 1h (aligned to 09:30), volume, VWAP, opening range, prior high / low / close, crosshair |
| Market internals | NYSE / Nasdaq toggle: net advance–decline, up / down volume share (both values, the leading side boxed; chart of the net share = up % − down % in 5-minute columns from 0 like ADD / TICK: green above when buyers hold more volume, pink below when sellers do; 30-minute momentum), TICK (value, 5-minute columns from 09:30 (bar close; hover for its high/low), 5-min average, high/low) |
| Heatmap | 11 sectors by actual S&P 500 weight: from open, gap, from prev close, vs SPY, contribution (bps) |
| Calendar | Today's releases (released ones marked) + the rest of the week |

Sector math: `gap = open/prev close − 1`, `from open = last/open − 1`,
`from prev close = last/prev close − 1`, so `(1+gap)(1+from open) = 1+from prev close`;
contribution = weight × from prev close.

The exchanges' own TICK / ADD / UVOL indices are proprietary products Databento
does not redistribute, so the dashboard computes them from the same trades for
every NYSE- and Nasdaq-listed issue (common stocks, ADRs, funds, ETFs; no
preferreds, warrants, rights, units or notes). They track the published values
closely, not to the unit.

---

## Configuration

All settings live in `.env`; see `.env.example` for every option and default.
The only required value is `DATABENTO_API_KEY`. Optional pins
(`RISK_FREE_RATE`, `SECTOR_WEIGHTS`, `COST_PER_GB`) replace the daily downloads;
`EXTRA_HOLIDAYS` covers unscheduled market closures.

## API

* `GET /api/stream` – server-sent events: `full` once, then `tick`s
* `GET /api/snapshot` – latest full snapshot (JSON)
* `GET /api/health` – readiness (200 / 503 + problems), pipelines, sources
* `GET /healthz` – liveness

## Layout

```
app.py                  entry point: logging, server, clean Ctrl+C
backend/config.py       settings from .env (product definitions + parameters)
backend/clock.py        NYSE session clock, rule-based holidays / early closes
backend/store.py        SQLite (WAL) cache, lock-free readers, change tracking
backend/pipeline.py     receiver -> queue -> worker ingestion, reconnect + watchdog
backend/feed.py         EQUS.MINI live + historical, EQUS.SUMMARY reference
backend/vix.py          OPRA option chain: Cboe VIX + implied SPX
backend/rates.py        U.S. Treasury curve -> risk-free rate
backend/weights.py      daily S&P 500 sector weights + ranked holdings
backend/universe.py     price-feed universe (benchmark + sector ETFs)
backend/internals.py    NYSE / Nasdaq TICK, ADD, up-volume from the live tape
backend/analytics.py    snapshot (incremental day cache) + per-second tick view
backend/calendar.py     U.S. economic calendar
backend/service.py      scheduler, broadcaster, health, daily maintenance
backend/api.py          HTTP: stream, snapshot, health, login
static/                 dashboard (HTML / CSS / JS, no build step)
deploy/                 Windows supervisor + autostart, docker-compose
logo.jpeg               original logo (source of static/logo-mark.png, favicon.png)
```
#   M a r k e t _ P u l s e  
 #   M a r k e t _ P u l s e  
 