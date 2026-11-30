"""Entry point: ``python app.py`` (or the service wrappers in ``deploy/``).

Market data comes from Databento only: EQUS.MINI (live 1-second bars),
EQUS.SUMMARY (official prior-session reference) and OPRA.PILLAR (SPX options
for the VIX and the implied SPX level).
"""

from __future__ import annotations

import argparse
import dataclasses
import logging
import logging.handlers
import os
import sys

import uvicorn

from backend.api import create_app
from backend.config import settings

LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"


def setup_logging(level: str, log_dir) -> None:
    """Console + rotating file (10 MB x 5) so unattended runs never fill the disk."""
    root = logging.getLogger()
    root.setLevel(getattr(logging, level, logging.INFO))
    formatter = logging.Formatter(LOG_FORMAT)
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    root.handlers[:] = [console]
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            log_dir / "equistar.log", maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8")
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
    except OSError as exc:
        logging.warning("file logging disabled (%s)", exc)
    # third-party noise: the SDK logs every symbol mapping at INFO
    logging.getLogger("databento").setLevel(logging.WARNING)
    for name in ("uvicorn", "uvicorn.error"):
        logging.getLogger(name).handlers[:] = []
        logging.getLogger(name).propagate = True


def main() -> None:
    parser = argparse.ArgumentParser(description="Equistar Sentiment Tracker")
    parser.add_argument("--host", default=settings.host)
    parser.add_argument("--port", type=int, default=settings.port)
    args = parser.parse_args()

    config = dataclasses.replace(settings, host=args.host, port=args.port)
    setup_logging(config.log_level, config.log_dir)

    if not config.has_key:
        logging.warning("DATABENTO_API_KEY is missing or not loaded - add a valid key to .env.")
    else:
        logging.info("Databento key: %s", config.key_report())
        if config.key_problems:
            logging.warning("The API key does not look like a Databento key (%s). Re-copy it "
                            "into .env as DATABENTO_API_KEY=db-... (no quotes).",
                            "; ".join(config.key_problems))
    if config.api_key_note:
        logging.warning("Key note: %s", config.api_key_note)

    app = create_app(config)
    server = uvicorn.Server(uvicorn.Config(
        app, host=config.host, port=config.port, log_level=config.log_level.lower(),
        log_config=None,          # use the handlers configured above
        access_log=False,         # one line per request would flood the log
        # open live streams end themselves on shutdown; anything still open
        # after 3 s is cancelled instead of blocking Ctrl+C forever
        timeout_graceful_shutdown=3,
    ))
    app.state.server = server  # lets the SSE stream see that shutdown began
    exit_code = 1
    try:
        server.run()
        exit_code = 0 if server.started else 1
    except KeyboardInterrupt:
        exit_code = 0
    finally:
        logging.info("Equistar stopped (exit code %d).", exit_code)
        logging.shutdown()
        # Background network calls (historical downloads) run in worker
        # threads the interpreter would otherwise wait for at exit. Everything
        # is already flushed and closed: leave immediately. A non-zero code
        # tells the supervisor (deploy/) to restart the process.
        os._exit(exit_code)


if __name__ == "__main__":
    main()
