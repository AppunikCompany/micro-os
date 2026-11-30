"""Human-in-the-loop takeover.

Some steps an agent just can't do: a CAPTCHA, a one-time SMS code, a payment
confirmation, an unexpected "is this really you?" wall. Instead of failing the
run, the agent pauses the spawn and asks a human to step in. The spawn's live
view (/s/{sid}) is already interactive -- the person drives the real browser,
clears the obstacle, and hits resume; the agent, which was waiting, continues
from exactly where it stopped.

A paused spawn is pinned so the pool won't evict it out from under the person.
An optional webhook fires on pause so a human gets pinged with the link.
"""

from __future__ import annotations

import asyncio
import os
import time

import httpx

import netguard


# Longest any pause may hold a slot, whether or not anyone is waiting on it.
MAX_PAUSE_S = float(os.getenv("MICROOS_PAUSE_MAX_S", "1800") or 1800)


class Pause:
    def __init__(self, sid: str, reason: str, view_url: str, webhook: str = "",
                 tenant: str = "default") -> None:
        self.tenant = tenant
        self.sid = sid
        self.reason = reason
        self.view_url = view_url
        self.webhook = webhook
        self.since = time.time()
        self.resumed_at: float | None = None
        self.note = ""  # a human can leave a note on resume
        self.event = asyncio.Event()

    def info(self) -> dict:
        return {
            "sid": self.sid,
            "paused": not self.event.is_set(),
            "reason": self.reason,
            "view_url": self.view_url,
            "since": self.since,
            "waiting_s": round((self.resumed_at or time.time()) - self.since, 1),
            "resumed_at": self.resumed_at,
            "note": self.note,
        }


class Takeover:
    """In-memory registry of paused spawns awaiting a human."""

    def __init__(self) -> None:
        self._paused: dict[str, Pause] = {}

    def is_paused(self, sid: str) -> bool:
        p = self._paused.get(sid)
        return bool(p) and not p.event.is_set()

    def get(self, sid: str) -> Pause | None:
        return self._paused.get(sid)

    def pause(self, sid: str, reason: str, view_url: str, webhook: str = "",
              tenant: str = "default") -> Pause:
        p = Pause(sid, reason, view_url, webhook, tenant)
        self._paused[sid] = p
        return p

    def resume(self, sid: str, note: str = "") -> Pause | None:
        p = self._paused.get(sid)
        if not p or p.event.is_set():
            return None
        p.note = note
        p.resumed_at = time.time()
        p.event.set()
        return p

    def discard(self, sid: str) -> None:
        self._paused.pop(sid, None)

    async def wait(self, sid: str, timeout: float) -> bool:
        """Block until the spawn is resumed, or the timeout elapses.

        Returns True if a human resumed, False on timeout (the caller decides
        whether to keep waiting or give up)."""
        p = self._paused.get(sid)
        if not p:
            return True
        try:
            await asyncio.wait_for(p.event.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False

    def listing(self, tenant: str | None = None) -> list[dict]:
        return [p.info() for p in self._paused.values()
                if not p.event.is_set() and (tenant is None or p.tenant == tenant)]

    def expired(self, now: float | None = None) -> list[str]:
        """Sids paused longer than MAX_PAUSE_S with nobody having resumed them."""
        now = now if now is not None else time.time()
        return [sid for sid, p in self._paused.items()
                if not p.event.is_set() and now - p.since > MAX_PAUSE_S]


async def notify(webhook: str, payload: dict, *, transport=None) -> dict:
    """Ping a human's webhook with the takeover link, SSRF-guarded like all egress."""
    try:
        if netguard.guard_enabled():
            await netguard.assert_public_url(webhook)
    except netguard.BlockedTarget as e:
        return {"ok": False, "error": f"webhook blocked: {e}"}
    try:
        async with httpx.AsyncClient(timeout=10.0, transport=transport) as c:
            r = await c.post(webhook, json=payload)
        return {"ok": r.status_code < 400, "status": r.status_code}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}"[:200]}
