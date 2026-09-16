"""python app/test_netguard.py -- guard + redirect handling, no network needed."""

import asyncio
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).parent))
import fast_tier  # noqa: E402
from netguard import BlockedTarget, assert_public_url, is_blocked_ip  # noqa: E402

fails = 0


def check(ok, msg):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {msg}")
    if not ok:
        fails += 1


for ip in ["127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1",
           "0.0.0.0", "::1", "fd12:3456::1", "fe80::1", "::ffff:10.0.0.1"]:
    check(is_blocked_ip(ip), f"blocks {ip}")
for ip in ["8.8.8.8", "1.1.1.1", "2606:4700::1111", "100.128.0.1"]:
    check(not is_blocked_ip(ip), f"allows {ip}")


async def dns(mapping):
    async def resolve(host):
        return mapping.get(host, [])
    return resolve


async def main():
    resolve = await dns({"public.example": ["93.184.216.34"], "sneaky.example": ["93.184.216.34", "fd12::7"]})

    async def blocked(url):
        try:
            await assert_public_url(url, resolve=resolve)
            return False
        except BlockedTarget:
            return True

    check(not await blocked("https://public.example/x"), "public name allowed")
    check(await blocked("https://sneaky.example/"), "name with any private address (Railway IPv6) blocked")
    check(await blocked("http://postgres.railway.internal/"), "*.railway.internal blocked")
    check(await blocked("http://169.254.169.254/latest/meta-data"), "metadata IP blocked")
    check(await blocked("file:///etc/passwd"), "non-http scheme blocked")

    # A public page that redirects into the private network.
    hits = {"internal": 0}

    def handler(request: httpx.Request):
        if request.url.host == "public.example":
            return httpx.Response(302, headers={"location": "http://10.0.0.5/admin"})
        hits["internal"] += 1
        return httpx.Response(200, text="secret")

    res = await fast_tier.fetch("https://public.example/start", transport=httpx.MockTransport(handler), resolve=resolve)
    check(res.get("blocked") and hits["internal"] == 0, f"redirect into private network stopped before the request ({res.get('error')})")

    def ok_handler(request: httpx.Request):
        if request.url.path == "/start":
            return httpx.Response(301, headers={"location": "/landing"})
        html = "<html><head><title>Landing</title></head><body>" + ("<p>Real content here. </p>" * 60) + \
               "".join(f'<a href="/p{i}">Page {i}</a>' for i in range(10)) + "</body></html>"
        return httpx.Response(200, text=html, headers={"content-type": "text/html"})

    res = await fast_tier.fetch("https://public.example/start", transport=httpx.MockTransport(ok_handler), resolve=resolve)
    check(res["verdict"] == "T0_USABLE" and res["snapshot"]["url"].endswith("/landing"), "public redirect followed, page usable")

    def loop_handler(request: httpx.Request):
        return httpx.Response(302, headers={"location": "/again"})

    res = await fast_tier.fetch("https://public.example/", transport=httpx.MockTransport(loop_handler), resolve=resolve)
    check(res.get("error") == "Too many redirects", "redirect loop capped")

    def huge_handler(request: httpx.Request):
        async def endless():  # async: the client is async
            chunk = b"<p>" + b"x" * 65_530 + b"</p>"
            while True:
                yield chunk
        return httpx.Response(200, headers={"content-type": "text/html"}, content=endless())

    res = await fast_tier.fetch("https://public.example/", transport=httpx.MockTransport(huge_handler), resolve=resolve)
    check(res.get("truncated") is True and res.get("bytes") == fast_tier.MAX_BODY_BYTES, f"endless body capped at {fast_tier.MAX_BODY_BYTES} bytes")


asyncio.run(main())
print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
