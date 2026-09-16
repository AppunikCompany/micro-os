"""CDP gateway: lend a pool slot to an outside app as a real Playwright Browser.

    POST   /api/cdp/leases            reserve a slot  -> {lease_id, ws_path}
    WS     /cdp/{lease_id}            Chrome DevTools Protocol, proxied
    DELETE /api/cdp/leases/{id}       give the slot back (idempotent)
    GET    /api/cdp/leases            what is running
    WS     /ws/cdp/{lease_id}/screen  read-only live view of that lease

The client does `chromium.connectOverCDP(ws_url, {headers})` and gets a normal
Browser: newContext(), recordVideo, page.click() all work unchanged. Verified:
recordVideo over this path produces a real WebM, and the client's
browser.close() disconnects without killing the shared Chromium.

Chromium itself listens on loopback only. This proxy is the one way in, and it
refuses to run without MICROOS_TOKEN.

Isolation: the proxy records every browser context a lease creates and
disposes of them when the lease ends -- a crashed client cannot leak memory
into a 2 GB box. It is NOT a security boundary between leases: a CDP browser
session can enumerate other targets. Lend slots only to apps you trust.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
from dataclasses import dataclass, field

import httpx
import websockets
from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect

import auth
from browser_pool import CDP_PORT, BrowserPool, PoolFull
from egress_proxy import EgressProxy, Policy, Upstream, proxy_enabled
from proxy_pool import Proxy, ProxyPool


async def reject(ws: WebSocket, code: int) -> None:
    """Close with a code the client can read.

    Closing before accept() makes the server answer the upgrade with HTTP 403,
    so the browser only ever sees 1006 and cannot tell "lease finished" from
    "network blip" -- the watch page then retries forever.
    """
    await ws.accept()
    await ws.close(code=code)

LEASE_TTL = float(os.getenv("MICROOS_CDP_LEASE_TTL", "1800"))
CONNECT_GRACE = float(os.getenv("MICROOS_CDP_CONNECT_GRACE", "120"))


@dataclass
class ExtLease:
    id: str
    label: str
    created: float = field(default_factory=time.time)
    connected: bool = False
    ever_connected: bool = False
    contexts: set[str] = field(default_factory=set)
    pending: dict[int, str] = field(default_factory=dict)
    client_ws: WebSocket | None = None
    released: bool = False
    # Datacenter proxy this lease exits through, and the per-lease egress that
    # chains to it. Both None means the lease goes out MicroOS's own IP.
    proxy: Proxy | None = None
    egress: EgressProxy | None = None


class CdpGateway:
    def __init__(self, pool: BrowserPool) -> None:
        self.pool = pool
        self.proxies = ProxyPool.from_env()
        self.leases: dict[str, ExtLease] = {}
        self.router = APIRouter()
        self._reaper: asyncio.Task | None = None
        self._routes()

    # ---- lifecycle ------------------------------------------------------
    def start(self) -> None:
        self._reaper = asyncio.get_running_loop().create_task(self._reap())

    async def stop(self) -> None:
        if self._reaper:
            self._reaper.cancel()
        for lid in list(self.leases):
            await self.end(lid, "shutdown")

    async def _start_lease_egress(self, lease: ExtLease) -> None:
        assert lease.proxy is not None
        proxy = lease.proxy

        def on_error(_exc: object) -> None:
            self.proxies.mark_failed(proxy)

        # In MICROOS_ALLOW_PRIVATE dev mode the SSRF filter is off everywhere;
        # keep the per-lease egress consistent so it still forwards.
        policy = Policy(is_blocked_ip=lambda _ip: False) if not proxy_enabled() else Policy()
        lease.egress = EgressProxy(
            policy=policy,
            upstream=Upstream(proxy.host, proxy.port, auth=proxy.auth),
            on_upstream_error=on_error,
        )
        await lease.egress.start()
        print(f"[proxy] lease {lease.id[:8]} -> {proxy.redacted()}")

    async def _upstream_url(self) -> str:
        async with httpx.AsyncClient(timeout=5) as c:
            r = await c.get(f"http://127.0.0.1:{CDP_PORT}/json/version")
            return r.json()["webSocketDebuggerUrl"]

    async def end(self, lease_id: str, reason: str) -> None:
        """Dispose everything the lease created and return its slot. Idempotent."""
        lease = self.leases.pop(lease_id, None)
        if not lease or lease.released:
            return
        lease.released = True

        if lease.egress is not None:
            await lease.egress.stop()

        if lease.client_ws is not None:
            try:
                await lease.client_ws.close(code=1000, reason=reason[:100])
            except Exception:  # noqa: BLE001
                pass

        if lease.contexts:
            try:
                async with websockets.connect(await self._upstream_url(), max_size=None) as up:
                    for i, ctx_id in enumerate(list(lease.contexts), start=1):
                        await up.send(
                            json.dumps(
                                {
                                    "id": i,
                                    "method": "Target.disposeBrowserContext",
                                    "params": {"browserContextId": ctx_id},
                                }
                            )
                        )
                        try:
                            await asyncio.wait_for(up.recv(), timeout=5)
                        except asyncio.TimeoutError:
                            pass
            except Exception as e:  # noqa: BLE001 - already gone is the common case
                print(f"[cdp] dispose for {lease_id} failed: {e}")

        await self.pool.release_external(lease_id)
        print(f"[cdp] lease {lease_id} ({lease.label}) ended: {reason}")

    def _rewrite_client_message(self, lease: "ExtLease", msg: str) -> str:
        """Rewrite a client->Chromium CDP message before forwarding.

        - Track browser contexts a lease creates/disposes (for cleanup).
        - Proxy policy: a client can't choose its own proxy. Strip anything it
          sent; if the lease has an assigned datacenter proxy, point the new
          context at that lease's egress (which SSRF-checks and forwards through
          the proxy). Without one, the context uses Chromium's launch-level
          egress, so a client still can't route around us.
        """
        try:
            data = json.loads(msg)
        except (ValueError, TypeError):
            return msg
        method = data.get("method")
        if method == "Target.createBrowserContext" and "sessionId" not in data:
            if "id" in data:
                lease.pending[data["id"]] = "create"
            params = data.get("params") or {}
            client_set = "proxyServer" in params or "proxyBypassList" in params
            params.pop("proxyServer", None)
            params.pop("proxyBypassList", None)
            if lease.egress is not None:
                params["proxyServer"] = lease.egress.server_url
            if lease.egress is not None or client_set:
                data["params"] = params
                return json.dumps(data)
        elif method == "Target.disposeBrowserContext":
            lease.contexts.discard((data.get("params") or {}).get("browserContextId", ""))
        return msg

    async def _reap(self) -> None:
        while True:
            await asyncio.sleep(15)
            now = time.time()
            for lease in list(self.leases.values()):
                age = now - lease.created
                if age > LEASE_TTL:
                    await self.end(lease.id, f"ttl {LEASE_TTL:.0f}s exceeded")
                elif not lease.ever_connected and age > CONNECT_GRACE:
                    await self.end(lease.id, "client never connected")

    # ---- routes ---------------------------------------------------------
    def _routes(self) -> None:
        r = self.router

        def require_token() -> None:
            if not auth.token_enabled():
                raise HTTPException(
                    503, "CDP gateway disabled: set MICROOS_TOKEN to lend browser slots"
                )

        @r.post("/api/cdp/leases")
        async def create(req: Request) -> dict:
            require_token()
            body = await req.json() if await req.body() else {}
            label = str(body.get("label", "external"))[:120]
            wait_s = min(float(body.get("wait_s", 60)), 600.0)
            lease = ExtLease(id=secrets.token_hex(16), label=label)
            try:
                await self.pool.acquire_external(lease.id, wait_s)
            except PoolFull as e:
                raise HTTPException(429, str(e)) from e

            # Assign an outbound proxy for this lease. `proxy`: "none" opts out,
            # a label pins a region, absent rotates across the pool.
            want = body.get("proxy")
            if self.proxies.enabled and want != "none":
                lease.proxy = self.proxies.assign(prefer_label=want if isinstance(want, str) else None)
            if lease.proxy is not None:
                try:
                    await self._start_lease_egress(lease)
                except Exception as e:  # noqa: BLE001 - fall back to direct, don't fail the lease
                    print(f"[proxy] lease egress failed ({e}); lease goes direct")
                    lease.proxy = None
                    lease.egress = None

            self.leases[lease.id] = lease
            return {
                "lease_id": lease.id,
                "ws_path": f"/cdp/{lease.id}",
                "watch_path": f"/l/{lease.id}",
                "ttl_s": LEASE_TTL,
                "exit": lease.proxy.label if lease.proxy else "direct",
            }

        @r.delete("/api/cdp/leases/{lease_id}")
        async def delete(lease_id: str) -> dict:
            await self.end(lease_id, "released by client")
            return {"ok": True}

        @r.get("/api/cdp/leases")
        async def listing() -> dict:
            now = time.time()
            return {
                "enabled": auth.token_enabled(),
                "leases": [
                    {
                        "id": l.id,
                        "label": l.label,
                        "age_s": round(now - l.created),
                        "connected": l.connected,
                        "contexts": len(l.contexts),
                        "exit": l.proxy.label if l.proxy else "direct",
                    }
                    for l in self.leases.values()
                ],
                "proxies": self.proxies.stats(),
            }

        @r.websocket("/cdp/{lease_id}")
        async def proxy(ws: WebSocket, lease_id: str) -> None:
            lease = self.leases.get(lease_id)
            if not lease or not auth.token_enabled():
                await reject(ws, 4404)
                return
            if lease.connected:
                await reject(ws, 4409)  # one client per lease
                return
            await ws.accept()
            lease.connected = lease.ever_connected = True
            lease.client_ws = ws
            try:
                async with websockets.connect(await self._upstream_url(), max_size=None) as up:
                    await self._pump(ws, up, lease)
            except Exception as e:  # noqa: BLE001
                print(f"[cdp] proxy {lease_id} closed: {e}")
            finally:
                lease.connected = False
                lease.client_ws = None
                # The client's connection is the lease. When it goes, so does the slot.
                await self.end(lease_id, "client disconnected")

        @r.websocket("/ws/cdp/{lease_id}/screen")
        async def watch(ws: WebSocket, lease_id: str) -> None:
            lease = self.leases.get(lease_id)
            if not lease:
                await reject(ws, 4404)
                return
            await ws.accept()
            try:
                await self._screencast(ws, lease)
            except (WebSocketDisconnect, websockets.ConnectionClosed):
                pass
            except Exception as e:  # noqa: BLE001
                print(f"[cdp] watch {lease_id}: {e}")

    # ---- proxy ------------------------------------------------------------
    async def _pump(self, client: WebSocket, up, lease: ExtLease) -> None:
        async def client_to_up() -> None:
            while True:
                msg = await client.receive_text()
                msg = self._rewrite_client_message(lease, msg)
                await up.send(msg)

        async def up_to_client() -> None:
            async for msg in up:
                if lease.pending:
                    try:
                        data = json.loads(msg)
                        if data.get("id") in lease.pending and "sessionId" not in data:
                            lease.pending.pop(data["id"], None)
                            ctx_id = (data.get("result") or {}).get("browserContextId")
                            if ctx_id:
                                lease.contexts.add(ctx_id)
                    except ValueError:
                        pass
                await client.send_text(msg if isinstance(msg, str) else msg.decode())

        tasks = [asyncio.create_task(client_to_up()), asyncio.create_task(up_to_client())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()

    # ---- live view ----------------------------------------------------------
    async def _screencast(self, ws: WebSocket, lease: ExtLease) -> None:
        """Follow the newest page this lease owns and stream it. Read-only:
        a viewer must never be able to push input into someone's test run."""
        async with websockets.connect(await self._upstream_url(), max_size=None) as up:
            seq = 0
            waiters: dict[int, asyncio.Future] = {}

            async def call(method: str, params: dict | None = None, session: str | None = None):
                nonlocal seq
                seq += 1
                fut = asyncio.get_running_loop().create_future()
                waiters[seq] = fut
                msg = {"id": seq, "method": method, "params": params or {}}
                if session:
                    msg["sessionId"] = session
                await up.send(json.dumps(msg))
                return await asyncio.wait_for(fut, timeout=10)

            async def reader() -> None:
                async for raw in up:
                    data = json.loads(raw)
                    if "id" in data and data["id"] in waiters:
                        waiters.pop(data["id"]).set_result(data.get("result", {}))
                    elif data.get("method") == "Page.screencastFrame":
                        p = data["params"]
                        await ws.send_json({"type": "frame", "data": p["data"]})
                        await up.send(
                            json.dumps(
                                {
                                    "id": 0,
                                    "method": "Page.screencastFrameAck",
                                    "params": {"sessionId": p["sessionId"]},
                                    "sessionId": data["sessionId"],
                                }
                            )
                        )

            read_task = asyncio.create_task(reader())
            current: tuple[str, str] | None = None  # (targetId, sessionId)
            try:
                await ws.send_json({"type": "hello", "label": lease.label})
                while lease.id in self.leases:
                    targets = (await call("Target.getTargets")).get("targetInfos", [])
                    mine = [
                        t for t in targets
                        if t.get("type") == "page" and t.get("browserContextId") in lease.contexts
                    ]
                    newest = mine[-1] if mine else None
                    if newest and (not current or current[0] != newest["targetId"]):
                        if current:
                            try:
                                await call("Target.detachFromTarget", {"sessionId": current[1]})
                            except Exception:  # noqa: BLE001
                                pass
                        att = await call(
                            "Target.attachToTarget",
                            {"targetId": newest["targetId"], "flatten": True},
                        )
                        sid = att["sessionId"]
                        await call(
                            "Page.startScreencast",
                            {"format": "jpeg", "quality": 50, "maxWidth": 1280, "maxHeight": 800},
                            session=sid,
                        )
                        current = (newest["targetId"], sid)
                        await ws.send_json({"type": "target", "url": newest.get("url", "")})
                    elif not newest:
                        await ws.send_json({"type": "waiting"})
                    await asyncio.sleep(2)
                await ws.send_json({"type": "ended"})
            finally:
                read_task.cancel()
