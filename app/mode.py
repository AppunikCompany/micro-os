"""MICROOS_MODE=worker: lend browsers, nothing else.

A MicroOS that lends browsers to other apps should not also host the REPL (code
execution), personal logged-in spawns, or the dashboard: they share one event
loop and one Chromium with production traffic, and a CDP lease can enumerate
every target in that browser. Worker mode answers only the endpoints a
browser-lending worker needs; everything else is 404.
"""

from __future__ import annotations

import os

WORKER_PATHS = (
    "/healthz",
    "/api/cdp/leases",
    "/cdp/",
    "/ws/cdp/",
    "/l/",
    "/api/read",
    "/static/",
)


def worker_mode() -> bool:
    return os.getenv("MICROOS_MODE", "").strip().lower() == "worker"


class WorkerModeMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket") or not worker_mode():
            return await self.app(scope, receive, send)
        if scope["path"].startswith(WORKER_PATHS):
            return await self.app(scope, receive, send)
        if scope["type"] == "websocket":
            await receive()
            await send({"type": "websocket.close", "code": 4404})
            return
        await send({"type": "http.response.start", "status": 404, "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"Not available in MICROOS_MODE=worker"})
