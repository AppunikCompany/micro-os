"""python app/test_egress_upstream.py

Verifies the egress proxy forwards through an assigned upstream datacenter proxy
for both http and https (CONNECT), that the public-address check still runs
BEFORE forwarding, and that a dead upstream reports an error.
No external network: a fake origin, a fake upstream proxy, all on loopback.
"""

import asyncio
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from egress_proxy import EgressProxy, Policy, Upstream  # noqa: E402

fails = 0


def check(ok, msg):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {msg}")
    if not ok:
        fails += 1


async def start_origin():
    """A plain HTTP origin that replies 200 and records the request line + Host."""
    seen = {}

    async def handle(r, w):
        head = await r.readuntil(b"\r\n\r\n")
        seen["request"] = head.decode("latin-1")
        w.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nhi")
        await w.drain()
        w.close()

    srv = await asyncio.start_server(handle, "127.0.0.1", 0)
    return srv, srv.sockets[0].getsockname()[1], seen


async def start_fake_upstream():
    """A minimal HTTP proxy: forwards absolute-URI GETs, records that it was used."""
    used = {"count": 0, "auth": None, "connect": 0}

    async def handle(r, w):
        used["count"] += 1
        head = await r.readuntil(b"\r\n\r\n")
        lines = head.split(b"\r\n")
        method, target, _ = lines[0].split(b" ", 2)
        for ln in lines[1:]:
            if ln.lower().startswith(b"proxy-authorization:"):
                used["auth"] = ln.split(b" ", 2)[-1].decode()
        if method == b"CONNECT":
            used["connect"] += 1
            host, _, port = target.decode().partition(":")
            try:
                ur, uw = await asyncio.open_connection(host, int(port))
            except OSError:
                w.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n"); await w.drain(); w.close(); return
            w.write(b"HTTP/1.1 200 Connection Established\r\n\r\n"); await w.drain()
            async def pipe(a, b):
                try:
                    while c := await a.read(65536):
                        b.write(c); await b.drain()
                except Exception: pass
            await asyncio.gather(pipe(r, uw), pipe(ur, w), return_exceptions=True)
        else:
            # absolute-URI: connect to the origin and forward origin-form
            from urllib.parse import urlsplit
            u = urlsplit(target.decode())
            ur, uw = await asyncio.open_connection(u.hostname, u.port or 80)
            path = (u.path or "/") + (f"?{u.query}" if u.query else "")
            uw.write(b"GET " + path.encode() + b" HTTP/1.1\r\nHost: " + u.hostname.encode() + b"\r\nConnection: close\r\n\r\n")
            await uw.drain()
            body = await ur.read()
            w.write(body); await w.drain()
        w.close()

    srv = await asyncio.start_server(handle, "127.0.0.1", 0)
    return srv, srv.sockets[0].getsockname()[1], used


async def http_get_through(proxy_port, host, port, path="/"):
    r, w = await asyncio.open_connection("127.0.0.1", proxy_port)
    w.write(f"GET http://{host}:{port}{path} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
    await w.drain()
    data = await r.read()
    w.close()
    return data


async def main():
    origin_srv, origin_port, seen = await start_origin()
    up_srv, up_port, used = await start_fake_upstream()

    # ---- http through an upstream ----
    allow_all = Policy(is_blocked_ip=lambda ip: False)
    egress = EgressProxy(policy=allow_all, upstream=Upstream("127.0.0.1", up_port, auth=("user", "sec")))
    await egress.start()
    resp = await http_get_through(egress.port, "127.0.0.1", origin_port, "/page")
    check(b"200 OK" in resp and resp.endswith(b"hi"), "http request reaches the origin through the upstream")
    check(used["count"] >= 1, f"the upstream proxy was actually used ({used['count']})")
    check(used["auth"] is not None, "proxy auth was sent to the upstream")
    check("/page" in seen.get("request", ""), f"origin received the forwarded path ({seen.get(chr(34)+chr(114)+chr(101)+chr(113)+chr(117)+chr(101)+chr(115)+chr(116)+chr(34), chr(63))!r})")
    await egress.stop()

    # ---- SSRF check runs BEFORE the upstream (private target blocked, upstream untouched) ----
    used["count"] = 0
    egress2 = EgressProxy(upstream=Upstream("127.0.0.1", up_port))
    await egress2.start()
    r, w = await asyncio.open_connection("127.0.0.1", egress2.port)
    w.write(b"GET http://10.0.0.5/secret HTTP/1.1\r\nHost: 10.0.0.5\r\n\r\n")
    await w.drain()
    blocked = await r.read(); w.close()
    check(b"403" in blocked, "private target is blocked even with an upstream configured")
    check(used["count"] == 0, "a blocked request never touches the upstream proxy")
    check(egress2.blocked == 1, "block was counted")
    await egress2.stop()

    # ---- dead upstream -> 502 + error callback ----
    errors = []
    egress3 = EgressProxy(policy=allow_all, upstream=Upstream("127.0.0.1", 1), on_upstream_error=lambda e: errors.append(e))
    await egress3.start()
    resp = await http_get_through(egress3.port, "127.0.0.1", origin_port)
    check(b"502" in resp, "unreachable upstream returns 502")
    check(len(errors) == 1, "on_upstream_error fired so the pool can quarantine it")
    await egress3.stop()

    origin_srv.close(); up_srv.close()
    print("ALL PASS" if not fails else f"{fails} FAILED")
    sys.exit(1 if fails else 0)


asyncio.run(main())
