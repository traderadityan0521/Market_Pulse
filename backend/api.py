"""FastAPI application: shared SSE stream, REST snapshot, health, dashboard.

Endpoints
* ``GET /``             dashboard (static files)
* ``GET /api/stream``   server-sent events: one ``full`` payload, then ``tick``s
* ``GET /api/snapshot`` latest full snapshot (JSON)
* ``GET /api/health``   readiness: 200 healthy / 503 with the problems listed
* ``GET /healthz``      liveness for process supervisors (no login required)

Access control: with ``DASHBOARD_USERS`` set, every route except ``/healthz``
requires HTTP Basic credentials (browsers prompt once and reuse them for the
stream). Implemented as a pure ASGI middleware so the event stream is never
buffered.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .config import Settings, settings as default_settings
from .service import DashboardService

log = logging.getLogger("equistar.api")

NO_STORE = {"Cache-Control": "no-store"}
SECURITY_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
]
OPEN_PATHS = {"/healthz"}


class RevalidatedStatic(StaticFiles):
    """Static files the browser must revalidate (ETag) before reuse: an updated
    dashboard is picked up on the next load instead of a stale cached copy."""

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


class BasicAuth:
    """Pure-ASGI HTTP Basic auth (constant-time compare) + security headers."""

    def __init__(self, app, users: dict[str, str]) -> None:
        self.app = app
        self.users = {u: p.encode() for u, p in users.items()}

    def _allowed(self, scope) -> bool:
        if not self.users or scope.get("path") in OPEN_PATHS:
            return True
        header = dict(scope.get("headers") or []).get(b"authorization", b"")
        if not header.lower().startswith(b"basic "):
            return False
        try:
            user, _, password = base64.b64decode(header[6:]).decode().partition(":")
        except (binascii.Error, UnicodeDecodeError):
            return False
        expected = self.users.get(user)
        return expected is not None and hmac.compare_digest(expected, password.encode())

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if not self._allowed(scope):
            await send({"type": "http.response.start", "status": 401, "headers": [
                (b"www-authenticate", b'Basic realm="Equistar", charset="UTF-8"'),
                (b"content-type", b"text/plain"), *SECURITY_HEADERS]})
            await send({"type": "http.response.body", "body": b"Authentication required"})
            return

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []), *SECURITY_HEADERS]}
            await send(message)

        await self.app(scope, receive, send_with_headers)


def create_app(settings: Settings | None = None) -> FastAPI:
    config = settings or default_settings
    service = DashboardService(config)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await service.start()
        log.info("Equistar listening on http://%s:%s (dataset=%s, live=%s, key=%s, login=%s)",
                 config.host, config.port, config.dataset, config.live,
                 "set" if config.has_key else "missing",
                 f"{len(config.users)} user(s)" if config.users else "off")
        if not config.users and config.host not in {"127.0.0.1", "localhost", "::1"}:
            log.warning("HOST=%s exposes the dashboard on the network without a login; "
                        "set DASHBOARD_USERS=user:password,...", config.host)
        try:
            yield
        finally:
            await service.stop()

    app = FastAPI(title="Equistar Sentiment Tracker", version="2.0", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.service = service

    @app.get("/api/snapshot")
    async def snapshot():
        return JSONResponse(await service.latest(), headers=NO_STORE)

    @app.get("/api/stream")
    async def stream(request: Request):
        """One full payload, then a small tick per change; repainted in place."""
        broadcaster = service.broadcaster
        server = getattr(request.app.state, "server", None)

        def stopping() -> bool:
            return service.closing or (server is not None and server.should_exit)

        async def events():
            broadcaster.clients += 1
            service.touch()
            try:
                yield b"retry: 2000\n\n"
                for _ in range(100):                 # first payload (startup race)
                    if broadcaster.full is not None or stopping():
                        break
                    await asyncio.sleep(0.1)
                sent_full = -1
                seen = -1
                quiet_since = asyncio.get_running_loop().time()
                while not stopping():
                    if await request.is_disconnected():
                        break
                    if broadcaster.full is not None and broadcaster.seq != seen:
                        seen = broadcaster.seq
                        if broadcaster.full_seq != sent_full:
                            sent_full = broadcaster.full_seq
                            yield broadcaster.full
                        elif broadcaster.tick is not None:
                            yield broadcaster.tick
                        service.touch()
                        quiet_since = asyncio.get_running_loop().time()
                    # short waits: notices Ctrl+C / shutdown within half a second
                    await broadcaster.wait(seen, timeout=0.5)
                    if asyncio.get_running_loop().time() - quiet_since >= 10 and not stopping():
                        quiet_since = asyncio.get_running_loop().time()
                        yield b": keep-alive\n\n"
            finally:
                broadcaster.clients -= 1

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={**NO_STORE, "X-Accel-Buffering": "no"})

    @app.get("/api/health")
    async def health():
        report = await asyncio.to_thread(service.health)
        report.update({
            "dataset": config.dataset,
            "live_enabled": config.live,
            "key": config.key_fingerprint,
            "key_source": config.api_key_source,
        })
        return JSONResponse(report, status_code=200 if report["ok"] else 503, headers=NO_STORE)

    @app.get("/healthz")
    async def healthz():
        alive = not service.closing
        return JSONResponse({"alive": alive}, status_code=200 if alive else 503, headers=NO_STORE)

    @app.get("/")
    async def index():
        # Asset URLs carry the file's modification time, so a browser never runs an
        # old app.js / styles.css after an update (no manual hard-refresh needed).
        html = (config.static_dir / "index.html").read_text(encoding="utf-8")
        for name in ("app.js", "styles.css"):
            path = config.static_dir / name
            if path.exists():
                html = html.replace(f"/static/{name}\"",
                                    f"/static/{name}?v={int(path.stat().st_mtime)}\"")
        return HTMLResponse(html, headers=NO_STORE)

    app.mount("/static", RevalidatedStatic(directory=str(config.static_dir)), name="static")
    wrapped = BasicAuth(app, config.users)   # no users = open, headers only
    wrapped.state = app.state  # type: ignore[attr-defined]  (shared with app.py)
    return wrapped
