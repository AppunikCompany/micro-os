"""python app/test_egress_proxy.py -- real Chromium through the egress proxy.

"public" is 127.0.0.1 and "private" is ::1 via an injected policy, so this
needs no network. Checks that redirect hops, literal private IPs, CONNECT
tunnels and mixed DNS answers are refused, and public pages still load.
"""

import asyncio
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import socket
import threading

sys.path.insert(0, str(Path(__file__).parent))
from playwright.async_api import async_playwright  # noqa: E402

from egress_proxy import Blocked, EgressProxy, Policy, public_address  # noqa: E402

fails = 0
internal_hits = 0


def check(ok, msg):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {msg}")
    if not ok:
        fails += 1


class V6Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6


class Internal(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        global internal_hits
        internal_hits += 1
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"SECRET-INTERNAL")

    def log_message(self, *a):
        pass


internal = V6Server(("::1", 0), Internal)
IPORT = internal.server_address[1]


class Public(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        redirects = {
            "/go": f"http://internal.test:{IPORT}/meta",
            "/go-literal": f"http://[::1]:{IPORT}/meta",
            "/ok": "/page",
        }
        if self.path in redirects:
            self.send_response(302)
            self.send_header("Location", redirects[self.path])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = b"<h1>public page</h1>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


public = ThreadingHTTPServer(("127.0.0.1", 0), Public)
PPORT = public.server_address[1]
for srv in (internal, public):
    threading.Thread(target=srv.serve_forever, daemon=True).start()


async def resolve(host):
    return {
        "public.test": ["127.0.0.1"],
        "internal.test": ["::1"],
        "mixed.test": ["127.0.0.1", "::1"],
    }.get(host, [])


policy = Policy(is_blocked_ip=lambda a: a.strip("[]") == "::1", resolve=resolve)


async def connect_status(proxy, authority):
    r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
    w.write(f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n".encode())
    await w.drain()
    line = await r.readline()
    w.close()
    return line.decode()


async def main():
    check(await public_address("public.test", policy) == "127.0.0.1", "public host resolves")
    for host in ("internal.test", "mixed.test", "[::1]", "localhost", "db.railway.internal"):
        try:
            await public_address(host, policy)
            check(False, f"{host} refused")
        except Blocked:
            check(True, f"{host} refused")

    proxy = EgressProxy(policy=policy)
    await proxy.start()
    check("200" in await connect_status(proxy, f"public.test:{PPORT}"), "CONNECT to public host tunnels")
    check("403" in await connect_status(proxy, f"internal.test:{IPORT}"), "CONNECT to private host refused")
    check("403" in await connect_status(proxy, f"[::1]:{IPORT}"), "CONNECT to private literal refused")

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(proxy={"server": proxy.server_url})
        page = await (await browser.new_context()).new_page()
        await page.goto(f"http://public.test:{PPORT}/")
        check("public page" in await page.content(), "public page loads through the proxy")
        await page.goto(f"http://public.test:{PPORT}/ok")
        check("public page" in await page.content(), "public-to-public redirect works")
        for path in ("/go", "/go-literal"):
            try:
                await page.goto(f"http://public.test:{PPORT}{path}")
            except Exception:  # noqa: BLE001
                pass
            check("SECRET-INTERNAL" not in await page.content(), f"redirect {path} into private network blocked")
        await browser.close()
    check(internal_hits == 0, f"private server never reached (hits: {internal_hits})")
    check(proxy.blocked >= 4, f"blocked requests counted ({proxy.blocked})")
    await proxy.stop()


asyncio.run(main())
print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
