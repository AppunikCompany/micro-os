"""Distributed worker mesh + autoscale.

One MicroOS box fits a few hundred spawns but a bounded number of live Chromium
contexts. To go wider you run several worker boxes and put a coordinator in
front. The coordinator polls each worker's /healthz for free slots and hands the
next lease to the least-loaded healthy one -- it routes, it does not proxy: the
client connects straight to the chosen worker's CDP gateway, so no browser
traffic flows through the coordinator and it stays tiny.

Workers are listed in MICROOS_URLS (comma/newline separated). Each entry is a
base URL with an optional token:  https://w1.example  or  https://w1.example|TOKEN

Autoscale is pluggable, for the same reason vision and the agent decider are:
MicroOS can't know whether you're on Railway, Fly, k8s or bare metal, so it
doesn't provision. When every worker is saturated it asks a provisioner you
configure (MICROOS_PROVISION_URL) to add capacity, and when the mesh sits idle it
asks to remove some. The provisioner returns the desired worker set.
"""

from __future__ import annotations

import os
import time

import httpx


class Worker:
    def __init__(self, url: str, token: str = "") -> None:
        self.url = url.rstrip("/")
        self.token = token
        self.slots = 0
        self.used = 0
        self.healthy = False
        self.last_seen = 0.0
        self.error = ""

    @property
    def free(self) -> int:
        return max(0, self.slots - self.used) if self.healthy else 0

    def info(self) -> dict:
        return {"url": self.url, "healthy": self.healthy, "slots": self.slots,
                "used": self.used, "free": self.free, "last_seen": self.last_seen,
                "error": self.error}


def parse_workers(raw: str) -> list[Worker]:
    out = []
    for line in raw.replace(",", "\n").splitlines():
        entry = line.strip()
        if not entry:
            continue
        url, _, token = entry.partition("|")
        out.append(Worker(url.strip(), token.strip()))
    return out


async def _http_probe(w: Worker, *, transport=None) -> dict:
    headers = {"Authorization": f"Bearer {w.token}"} if w.token else {}
    async with httpx.AsyncClient(timeout=5.0, transport=transport) as c:
        r = await c.get(f"{w.url}/healthz", headers=headers)
        return r.json()


class Mesh:
    def __init__(self, workers: list[Worker] | None = None, probe=None, provision=None) -> None:
        self.workers = workers or []
        self._probe = probe or _http_probe
        self._provision = provision  # async fn(payload)->{"urls":[...]} or None
        self.now = time.time

    @classmethod
    def from_env(cls) -> "Mesh":
        return cls(parse_workers(os.getenv("MICROOS_URLS", "")))

    @property
    def enabled(self) -> bool:
        return bool(self.workers)

    async def refresh(self) -> None:
        for w in self.workers:
            try:
                data = await self._probe(w)
                w.slots = int(data.get("slots", 0))
                w.used = int(data.get("used", 0))
                w.healthy = bool(data.get("ok", True))
                w.error = "" if w.healthy else str(data.get("error", "unhealthy"))
                w.last_seen = self.now()
            except Exception as e:  # noqa: BLE001 - an unreachable worker is just unhealthy
                w.healthy = False
                w.error = f"{type(e).__name__}: {e}"[:160]

    def pick(self) -> Worker | None:
        """The healthy worker with the most free slots (least loaded)."""
        candidates = [w for w in self.workers if w.free > 0]
        if not candidates:
            return None
        return max(candidates, key=lambda w: w.free)

    def capacity(self) -> dict:
        healthy = [w for w in self.workers if w.healthy]
        total = sum(w.slots for w in healthy)
        used = sum(w.used for w in healthy)
        return {"workers": len(self.workers), "healthy": len(healthy),
                "total_slots": total, "used": used, "free": max(0, total - used),
                "utilization": round(used / total, 3) if total else 0.0}

    def stats(self) -> dict:
        return {"enabled": self.enabled, **self.capacity(),
                "nodes": [w.info() for w in self.workers]}

    # ---- autoscale ----
    def set_provisioner(self, fn) -> None:
        self._provision = fn

    def _provisioner(self):
        if self._provision is not None:
            return self._provision
        url = os.getenv("MICROOS_PROVISION_URL", "").strip()
        if not url:
            return None

        async def http_provision(payload):
            async with httpx.AsyncClient(timeout=30.0) as c:
                r = await c.post(url, json=payload)
                return r.json()
        return http_provision

    async def autoscale(self, *, scale_up_at: float = 0.85, scale_down_at: float = 0.2,
                        min_workers: int = 1) -> dict:
        """Ask the provisioner to add capacity when saturated, remove it when idle.

        Returns what it decided. A no-op (no provisioner, or utilization in the
        comfortable band) is reported honestly rather than pretending to scale."""
        prov = self._provisioner()
        if prov is None:
            return {"scaled": False, "reason": "no provisioner configured"}
        cap = self.capacity()
        util = cap["utilization"]
        n = cap["healthy"]
        action = None
        if cap["free"] == 0 or util >= scale_up_at:
            action = "scale_up"
        elif util <= scale_down_at and n > min_workers:
            action = "scale_down"
        if not action:
            return {"scaled": False, "reason": f"utilization {util} within band", "utilization": util}
        try:
            result = await prov({"action": action, "current": n, "utilization": util,
                                 "reason": "mesh autoscale"})
        except Exception as e:  # noqa: BLE001
            return {"scaled": False, "action": action, "error": f"{type(e).__name__}: {e}"[:160]}
        urls = result.get("urls")
        if isinstance(urls, list):
            # Adopt the provisioner's desired set, preserving tokens we already know.
            known = {w.url: w.token for w in self.workers}
            self.workers = [Worker(u.rstrip("/"), known.get(u.rstrip("/"), "")) for u in urls]
        return {"scaled": True, "action": action, "utilization": util,
                "workers": [w.url for w in self.workers]}
