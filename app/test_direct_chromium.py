"""python app/test_direct_chromium.py -- worker mode runs Chromium without Playwright.

Starts the pool the way MicroOS worker mode does: Chromium launched directly
(no Playwright driver process), DevTools answering, relaunch after a crash,
external leases, egress proxy wired in, and no process left behind on stop.
"""

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ["MICROOS_MODE"] = "worker"
os.environ["MICROOS_CDP_PORT"] = "9477"
sys.path.insert(0, str(Path(__file__).parent))

import httpx  # noqa: E402

from browser_pool import BrowserPool  # noqa: E402
from registry import Registry  # noqa: E402

fails = 0


def check(ok, msg):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {msg}")
    if not ok:
        fails += 1


def cmdline(pid: int) -> str:
    return subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout


async def version() -> int:
    try:
        async with httpx.AsyncClient(timeout=2) as c:
            return (await c.get("http://127.0.0.1:9477/json/version")).status_code
    except httpx.HTTPError:
        return 0


async def main():
    pool = BrowserPool(Registry(Path(tempfile.mkdtemp()) / "t.db"), max_contexts=1)
    check(pool.direct, "worker mode selects the direct driver")
    await pool.start()
    check("playwright" not in sys.modules, "Playwright is never imported in worker mode")
    check(pool.healthy and await version() == 200, "Chromium is up with DevTools answering")
    pid = pool._direct.proc.pid  # noqa: SLF001
    line = cmdline(pid)
    check("--remote-debugging-address=127.0.0.1" in line, "DevTools bound to loopback")
    check(("--proxy-server=http://127.0.0.1:" in line and "--proxy-bypass-list=<-loopback>" in line) or not pool.egress, "egress proxy wired in, loopback included")
    drivers = subprocess.run(["pgrep", "-f", "run-driver"], capture_output=True, text=True).stdout.split()
    check(not any(str(os.getpid()) in subprocess.run(["ps", "-o", "ppid=", "-p", d], capture_output=True, text=True).stdout for d in drivers), "no Playwright driver process under MicroOS")
    check(pool.stats()["driver"] == "direct", "stats report the direct driver")

    await pool.acquire_external("ext-1", wait_s=5)
    check("ext-1" in pool._external, "external lease granted")  # noqa: SLF001
    await pool.release_external("ext-1")

    pool._direct.crash_for_test()  # noqa: SLF001
    for _ in range(100):
        if pool.restarts >= 1 and pool.healthy:
            break
        await asyncio.sleep(0.1)
    check(pool.healthy and pool.restarts == 1 and await version() == 200, f"relaunched after a crash (restarts={pool.restarts})")
    new_pid = pool._direct.proc.pid  # noqa: SLF001

    # An orphan from a hard-killed MicroOS (re-parented to init) is reaped on the next start.
    import direct_chromium  # noqa: PLC0415

    orphan = subprocess.Popen(
        ["/bin/sh", "-c", f"'{sys.executable}' -c 'import time; time.sleep(60)' --user-data-dir=/tmp/microos-chromium-orphan &"],
    )
    orphan.wait()
    await asyncio.sleep(0.5)
    reaped = direct_chromium.reap_orphans()
    check(reaped >= 1, f"orphaned Chromium from an earlier run is reaped ({reaped})")

    await pool.stop()
    await asyncio.sleep(0.5)
    gone = subprocess.run(["ps", "-p", str(new_pid)], capture_output=True).returncode != 0
    check(gone and await version() == 0, "stop leaves no Chromium behind")


asyncio.run(main())
print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
