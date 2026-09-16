"""Shared-token access control.

MicroOS exposes arbitrary code execution (the REPL) and live control of
logged-in browsers. Binding to loopback protects a laptop; it does not protect
a Docker network or a Railway private network, where every neighbouring
service can reach the port. So when MICROOS_TOKEN is set, every HTTP and
WebSocket request must present it.

Accepted from, in order: `Authorization: Bearer <t>`, `?token=<t>`, or the
`microos_token` cookie. A browser visiting any page with `?token=` gets the
cookie set, so the dashboard keeps working after the first visit.
"""

from __future__ import annotations

import hmac
import os
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlencode

TOKEN = os.getenv("MICROOS_TOKEN", "").strip()
COOKIE = "microos_token"
OPEN_PATHS = ("/static/", "/healthz")


def token_enabled() -> bool:
    return bool(TOKEN)


def require_configured() -> None:
    """Fail closed: without a token the REPL is arbitrary code execution for
    anything that can reach the port, and on Docker or Railway that is every
    neighbouring service. Only an explicit opt-out runs open."""
    if TOKEN:
        return
    if os.getenv("MICROOS_ALLOW_NO_TOKEN", "").strip() in ("1", "true", "yes"):
        print("[microos] MICROOS_ALLOW_NO_TOKEN set: running with NO access control (laptop use only)")
        return
    raise SystemExit(
        "MICROOS_TOKEN is not set. Refusing to start: the REPL and browser control would be open "
        "to anything that can reach this port. Set MICROOS_TOKEN (openssl rand -hex 24), or "
        "MICROOS_ALLOW_NO_TOKEN=1 for a laptop bound to 127.0.0.1."
    )


def _presented(scope) -> tuple[str, bool]:
    """Return (token, came_from_query)."""
    headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
    auth = headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip(), False
    q = parse_qs(scope.get("query_string", b"").decode())
    if q.get("token"):
        return q["token"][0], True
    if "cookie" in headers:
        c = SimpleCookie()
        c.load(headers["cookie"])
        if COOKIE in c:
            return c[COOKIE].value, False
    return "", False


def valid(token: str) -> bool:
    return bool(TOKEN) and hmac.compare_digest(token.encode(), TOKEN.encode())


class TokenMiddleware:
    """Pure ASGI, so it guards WebSockets as well as HTTP."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket") or not TOKEN:
            return await self.app(scope, receive, send)
        if scope["path"].startswith(OPEN_PATHS):
            return await self.app(scope, receive, send)

        token, from_query = _presented(scope)
        if not valid(token):
            if scope["type"] == "websocket":
                # Accept, then close: rejecting the upgrade outright surfaces as
                # a bare 1006 in browsers, indistinguishable from a network drop.
                await receive()  # websocket.connect
                await send({"type": "websocket.accept"})
                await send({"type": "websocket.close", "code": 4401})
                return
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [(b"content-type", b"text/plain")],
                }
            )
            await send({"type": "http.response.body", "body": b"MicroOS: token required"})
            return

        if from_query and scope["type"] == "http":
            cookie = f"{COOKIE}={TOKEN}; Path=/; HttpOnly; SameSite=Strict"
            if scope.get("method") == "GET":
                # Set the cookie and bounce to the same URL without ?token, so
                # the secret doesn't stay in history, bookmarks or Referer.
                q = [(k, v) for k, vs in parse_qs(scope.get("query_string", b"").decode()).items()
                     if k != "token" for v in vs]
                location = scope["path"] + (f"?{urlencode(q)}" if q else "")
                await send({
                    "type": "http.response.start",
                    "status": 303,
                    "headers": [(b"location", location.encode()), (b"set-cookie", cookie.encode())],
                })
                await send({"type": "http.response.body", "body": b""})
                return

            async def send_with_cookie(message):
                if message["type"] == "http.response.start":
                    message.setdefault("headers", []).append((b"set-cookie", cookie.encode()))
                await send(message)

            return await self.app(scope, receive, send_with_cookie)
        return await self.app(scope, receive, send)
