"""python app/test_cdp_proxy_assumption.py

The single assumption the rotation design rests on: does Chromium honor a
per-context proxy set via CDP Target.createBrowserContext AFTER the browser is
already launched? Tested directly against real Chromium over CDP, no gateway.

If this passes, injecting the per-lease egress into createBrowserContext works.
"""

import asyncio
import json
import os
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
fails = 0


def check(ok, msg):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {msg}")
    if not ok:
        fails += 1


async def recording_proxy(hits):
    """An HTTP proxy (CONNECT + absolute-URI) that records every host it sees."""
    async def handle(r, w):
        try:
            head = await r.readuntil(b"\r\n\r\n")
            method, target, _ = head.split(b"\r\n", 1)[0].split(b" ", 2)
            hits.append(target.decode())
            if method == b"CONNECT":
                w.write(b"HTTP/1.1 200 Connection Established\r\n\r\n"); await w.drain()
                host, _, port = target.decode().partition(":")
                ur, uw = await asyncio.open_connection(host, int(port))
                async def pipe(a, b):
                    try:
                        while c := await a.read(65536):
                            b.write(c); await b.drain()
                    except Exception: pass
                await asyncio.gather(pipe(r, uw), pipe(ur, w), return_exceptions=True)
            else:
                from urllib.parse import urlsplit
                u = urlsplit(target.decode())
                ur, uw = await asyncio.open_connection(u.hostname, u.port or 80)
                uw.write(b"GET " + (u.path or "/").encode() + b" HTTP/1.1\r\nHost: " + u.hostname.encode() + b"\r\nConnection: close\r\n\r\n")
                await uw.drain()
                w.write(await ur.read()); await w.drain()
        except Exception:
            pass
        finally:
            w.close()
    srv = await asyncio.start_server(handle, "127.0.0.1", 0)
    return srv, srv.sockets[0].getsockname()[1]


async def start_origin():
    async def handle(r, w):
        await r.readuntil(b"\r\n\r\n")
        body = b"<html><body>ok</body></html>"
        w.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%b" % (len(body), body))
        await w.drain(); w.close()
    srv = await asyncio.start_server(handle, "127.0.0.1", 0)
    return srv, srv.sockets[0].getsockname()[1]


async def main():
    from playwright.async_api import async_playwright

    hits = []
    proxy_srv, proxy_port = await recording_proxy(hits)
    origin_srv, origin_port = await start_origin()

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(args=["--no-sandbox"])
        # Context WITHOUT a proxy: should NOT hit the recording proxy.
        ctx_direct = await browser.new_context()
        pg = await ctx_direct.new_page()
        await pg.goto(f"http://127.0.0.1:{origin_port}/", timeout=15000)
        check(len(hits) == 0, f"a context with no proxy does not use the proxy ({hits})")
        await ctx_direct.close()

        # Context WITH a per-context proxy set at creation (what CDP injection does):
        ctx_proxied = await browser.new_context(proxy={"server": f"http://127.0.0.1:{proxy_port}"})
        pg2 = await ctx_proxied.new_page()
        await pg2.goto(f"http://127.0.0.1:{origin_port}/", timeout=15000)
        check(any(f":{origin_port}" in h or str(origin_port) in h for h in hits),
              f"a per-context proxy routes that context's traffic through it ({hits})")
        await ctx_proxied.close()

        # A second context on the SAME already-running browser, different proxy port reuse:
        # proves per-context proxy is honored post-launch, per context, not just at launch.
        before = len(hits)
        ctx3 = await browser.new_context(proxy={"server": f"http://127.0.0.1:{proxy_port}"})
        pg3 = await ctx3.new_page()
        await pg3.goto(f"http://127.0.0.1:{origin_port}/", timeout=15000)
        check(len(hits) > before, "a later context on the same live browser also honors its own proxy")
        await ctx3.close()

        await browser.close()

    proxy_srv.close(); origin_srv.close()
    print("ALL PASS" if not fails else f"{fails} FAILED")
    sys.exit(1 if fails else 0)


asyncio.run(main())
