"""Measure this box, don't trust my estimates.

Run it on the machine you actually plan to deploy on -- macOS `ps` RSS
double-counts Chromium's shared pages, so Mac numbers read high.

    python bench.py                      # against a running service
    python bench.py --contexts 4 --heavy
"""

from __future__ import annotations

import argparse
import asyncio
import subprocess
import sys

import httpx

LIGHT = "https://example.com"
HEAVY = "https://www.theverge.com/"


def tree_rss_mb(root: int) -> int:
    """Total RSS of the service plus every Chromium child."""
    out = subprocess.run(
        ["ps", "-Ao", "pid,ppid,rss"], capture_output=True, text=True
    ).stdout.splitlines()[1:]
    procs = {}
    for line in out:
        parts = line.split()
        if len(parts) >= 3:
            procs[int(parts[0])] = (int(parts[1]), int(parts[2]))
    kids = {root}
    for _ in range(6):
        kids |= {p for p, (ppid, _) in procs.items() if ppid in kids}
    return sum(procs[p][1] for p in kids if p in procs) // 1024


def service_pid() -> int:
    out = subprocess.run(
        ["pgrep", "-f", "uvicorn main:app"], capture_output=True, text=True
    ).stdout.split()
    if not out:
        sys.exit("service not running")
    return int(out[0])


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8099")
    ap.add_argument("--contexts", type=int, default=4)
    ap.add_argument("--heavy", action="store_true", help="use a heavy page, not example.com")
    args = ap.parse_args()
    url = HEAVY if args.heavy else LIGHT
    pid = service_pid()

    async with httpx.AsyncClient(base_url=args.base, timeout=120) as c:
        ids = (await c.post("/api/spawns", json={"count": args.contexts, "prefix": "bench"})).json()["ids"]
        for sid in ids:
            await c.post(f"/api/spawns/{sid}/release")
        await asyncio.sleep(2)

        base = tree_rss_mb(pid)
        print(f"\npage: {url}")
        print(f"base (0 contexts):            {base:>5} MB")

        marks = []
        for i, sid in enumerate(ids, 1):
            await c.post(f"/api/spawns/{sid}/goto", json={"url": url, "browser": True})
            m = tree_rss_mb(pid)
            marks.append(m)
            print(f"  + context {i}:               {m:>5} MB   (+{m - (marks[-2] if i > 1 else base)})")

        per = (marks[-1] - base) / len(marks)
        print(f"\nper-context cost:             {per:>5.0f} MB")
        for budget in (2048, 4096, 8192):
            fits = max(0, int((budget - base) // per)) if per > 0 else 0
            print(f"  contexts that fit in {budget // 1024} GB:  {fits}")

        # Fast tier: the actions that never touch Chromium.
        t0 = asyncio.get_event_loop().time()
        r = await asyncio.gather(
            *[
                c.post(f"/api/spawns/{s}/goto", json={"url": "https://en.wikipedia.org/wiki/Operating_system"})
                for s in ids
            ]
        )
        dt = asyncio.get_event_loop().time() - t0
        tiers = [x.json().get("tier") for x in r if x.status_code == 200]
        print(f"\nfast tier: {len(tiers)} actions in {dt:.2f}s, tiers={ {t: tiers.count(t) for t in set(tiers)} }")
        print(f"rss during fast actions:      {tree_rss_mb(pid):>5} MB")

        for sid in ids:
            await c.delete(f"/api/spawns/{sid}")


if __name__ == "__main__":
    asyncio.run(main())
