"""python app/test_pool_recovery.py -- Chromium crash: pool relaunches, leases work again.

Crashes the real shared Chromium through its loopback CDP port (Browser.crash),
then checks: the pool reports unhealthy, an external lease waits instead of
failing, Chromium comes back, and internal + external leases succeed.
"""

import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

os.environ["MICROOS_CDP_PORT"] = "9444"
os.environ["MICROOS_ALLOW_PRIVATE"] = "1"  # no network needed; the proxy has its own test
sys.path.insert(0, str(Path(__file__).parent))

import httpx  # noqa: E402
import websockets  # noqa: E402

from browser_pool import CDP_PORT, BrowserPool, PoolFull  # noqa: E402
from registry import PROFILES, Registry  # noqa: E402

fails = 0


def check(ok, msg):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {msg}")
    if not ok:
        fails += 1


async def crash_chromium() -> None:
    async with httpx.AsyncClient() as c:
        ws_url = (await c.get(f"http://127.0.0.1:{CDP_PORT}/json/version")).json()["webSocketDebuggerUrl"]
    async with websockets.connect(ws_url) as ws:
        await ws.send(json.dumps({"id": 1, "method": "Browser.crash"}))
        try:
            await asyncio.wait_for(ws.recv(), timeout=5)
        except Exception:  # noqa: BLE001 - the connection dies with the browser
            pass


async def main():
    tmp = Path(tempfile.mkdtemp())
    reg = Registry(tmp / "t.db")
    sid = reg.create("t")
    pool = BrowserPool(reg, max_contexts=2)
    await pool.start()
    check(pool.healthy, "pool healthy after start")

    lease = await pool.lease(sid)
    await lease.page.goto("about:blank")
    check(sid in pool.active(), "internal lease before crash")

    await crash_chromium()
    for _ in range(50):
        if not pool.healthy:
            break
        await asyncio.sleep(0.1)
    check(not pool.healthy or pool.restarts > 0, "crash noticed")

    # An external lease requested during the outage waits for the relaunch.
    ext = asyncio.create_task(pool.acquire_external("ext-1", wait_s=30))
    for _ in range(300):
        if pool.healthy:
            break
        await asyncio.sleep(0.1)
    check(pool.healthy and pool.restarts == 1, f"Chromium relaunched (restarts={pool.restarts})")
    await asyncio.wait_for(ext, timeout=30)
    check("ext-1" in pool._external, "external lease granted after relaunch")  # noqa: SLF001
    check(sid not in pool.active(), "dead internal context was dropped")

    lease = await pool.lease(sid)
    await lease.page.goto("about:blank")
    check(lease.page.url == "about:blank", "internal lease works on the new browser")

    async with httpx.AsyncClient() as c:
        r = await c.get(f"http://127.0.0.1:{CDP_PORT}/json/version")
    check(r.status_code == 200, "CDP port is back for the gateway")

    await pool.release_external("ext-1")
    await pool.stop()
    shutil.rmtree(PROFILES / sid, ignore_errors=True)  # lease saved storage_state here


asyncio.run(main())
print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
