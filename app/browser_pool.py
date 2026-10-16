"""Chromium context pool.

Chromium is the scarce resource, so every consumer shares one capacity:

  internal leases  MicroOS's own spawns (REPL, pixel view). Evictable LRU.
  external leases  outside apps driving Chromium
                   over the CDP gateway. Never evicted: someone is mid-run.

A spawn's identity lives on disk as Playwright storage_state, so internal
logins survive eviction, restart, and redeploy.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import time
from dataclasses import dataclass, field
from pathlib import Path

from typing import TYPE_CHECKING

from direct_chromium import DirectChromium, direct_mode_enabled
from egress_proxy import EgressProxy, proxy_enabled
import stealth as stealth_mod
from cursor import CURSOR_JS, cursor_enabled

if TYPE_CHECKING:  # Playwright is only imported when it's actually used (not in worker mode).
    from playwright.async_api import Browser, BrowserContext, Page
from registry import PROFILES, Registry

VIEWPORT = {"width": 1280, "height": 800}
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
CDP_PORT = int(os.getenv("MICROOS_CDP_PORT", "9333"))


@dataclass
class Lease:
    spawn_id: str
    context: BrowserContext
    page: Page
    leased_at: float = field(default_factory=time.time)
    last_used: float = field(default_factory=time.time)
    pinned: int = 0  # >0 while someone is watching or an agent is mid-step

    def touch(self) -> None:
        self.last_used = time.time()


class PoolFull(RuntimeError):
    pass


class BrowserPool:
    def __init__(self, reg: Registry, max_contexts: int = 4) -> None:
        self.reg = reg
        self.max = max_contexts
        self._pw = None
        self._browser: Browser | None = None
        self._leases: dict[str, Lease] = {}
        self._external: set[str] = set()
        # spawn_id -> identity profile dict (profiles.py). Applied at lease time.
        self._spawn_profiles: dict[str, dict] = {}
        self._lock = asyncio.Lock()
        self._freed = asyncio.Condition(self._lock)
        self.egress: EgressProxy | None = None
        self._stopping = False
        self._recovering: asyncio.Task | None = None
        self.restarts = 0
        # Worker mode: Chromium runs without a Playwright driver (see direct_chromium.py).
        self.direct = direct_mode_enabled()
        self._direct: DirectChromium | None = None

    @property
    def healthy(self) -> bool:
        """Chromium is up and accepting contexts."""
        if self.direct:
            return self._direct is not None and self._direct.alive
        return self._browser is not None and self._browser.is_connected()

    async def start(self) -> None:
        if not self.direct:
            from playwright.async_api import async_playwright  # noqa: PLC0415

            self._pw = await async_playwright().start()
        if proxy_enabled():
            # Every request Chromium makes -- redirect hops included -- is
            # checked against the private-network policy. See egress_proxy.py.
            self.egress = EgressProxy()
            await self.egress.start()
        else:
            print("[microos] MICROOS_ALLOW_PRIVATE set: browser egress is NOT filtered")
        await self._launch()

    async def _launch(self) -> None:
        if self.direct:
            self._direct = DirectChromium(
                CDP_PORT,
                self.egress.server_url if self.egress else None,
                (VIEWPORT["width"], VIEWPORT["height"]),
                on_exit=self._on_direct_exit,
            )
            await self._direct.start()
            return
        extra = shlex.split(os.getenv("MICROOS_CHROMIUM_ARGS", ""))
        browser = await self._pw.chromium.launch(
            proxy={"server": self.egress.server_url} if self.egress else None,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-background-timer-throttling",
                # Headless paints a narrow surface into wide recordings without these.
                f"--window-size={VIEWPORT['width']},{VIEWPORT['height']}",
                "--force-device-scale-factor=1",
                # Loopback only. Outside apps reach it through the token-checked
                # gateway in cdp_gateway.py, never directly.
                f"--remote-debugging-port={CDP_PORT}",
                "--remote-debugging-address=127.0.0.1",
                *stealth_mod.stealth_launch_flags(),
                *extra,
            ]
        )
        browser.on("disconnected", self._on_disconnected)
        self._browser = browser

    def _on_direct_exit(self) -> None:
        if self._stopping:
            return
        print("[microos] Chromium disconnected -- relaunching")
        if not self._recovering or self._recovering.done():
            self._recovering = asyncio.get_running_loop().create_task(self._recover())

    def _on_disconnected(self, browser: Browser) -> None:
        """Chromium crashed or was killed. Without this, every later lease would
        hit a dead handle while /healthz kept advertising free slots."""
        if self._stopping or browser is not self._browser:
            return
        self._browser = None
        print("[microos] Chromium disconnected -- relaunching")
        if not self._recovering or self._recovering.done():
            self._recovering = asyncio.get_running_loop().create_task(self._recover())

    async def _recover(self) -> None:
        delay = 1.0
        async with self._lock:
            # Internal contexts died with the browser; their last saved
            # storage_state on disk is what the next lease restores.
            for sid in list(self._leases):
                self._leases.pop(sid, None)
                self.reg.update(sid, status="idle")
                self.reg.log(sid, "error", "browser crashed; context lost")
            # External leases end on their own: the gateway's upstream
            # websocket closes, which ends the lease and frees its slot.
        while not self._stopping:
            try:
                await self._launch()
                self.restarts += 1
                print(f"[microos] Chromium relaunched (restart #{self.restarts})")
                async with self._lock:
                    self._freed.notify_all()
                return
            except Exception as e:  # noqa: BLE001 - keep trying; the service is useless without it
                print(f"[microos] Chromium relaunch failed: {e}; retrying in {delay:.0f}s")
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)

    async def stop(self) -> None:
        self._stopping = True
        for sid in list(self._leases):
            await self.release(sid)
        if self._direct:
            await self._direct.stop()
        if self._browser:
            await self._browser.close()
        if self._pw:
            await self._pw.stop()
        if self.egress:
            await self.egress.stop()

    def _used(self) -> int:
        return len(self._leases) + len(self._external)

    # ---- internal leasing -----------------------------------------------
    async def lease(self, spawn_id: str) -> Lease:
        async with self._lock:
            if spawn_id in self._leases:
                lease = self._leases[spawn_id]
                lease.touch()
                return lease

            if self.direct:
                # Worker mode lends the browser over CDP only; spawns are disabled.
                raise PoolFull("this MicroOS runs in worker mode: browsers are lent over the CDP gateway only")
            if not self.healthy:
                raise PoolFull("the browser is restarting; try again in a few seconds")
            while self._used() >= self.max:
                if not await self._evict_one():
                    raise PoolFull(
                        f"all {self.max} browser slots are busy; try again shortly"
                    )

            profile = self._spawn_profiles.get(spawn_id)
            if profile:
                import profiles as profiles_mod  # noqa: PLC0415

                ctx = await self._browser.new_context(
                    storage_state=self._storage_for(spawn_id),
                    **profiles_mod.context_kwargs(profile),
                )
                # The profile's init script sets a fingerprint that agrees with
                # its UA/locale/timezone, so stealth patches don't contradict it.
                await ctx.add_init_script(profiles_mod.init_js(profile))
            else:
                ctx = await self._browser.new_context(
                    viewport=VIEWPORT,
                    user_agent=stealth_mod.DEFAULT_UA if stealth_mod.stealth_enabled() else UA,
                    storage_state=self._storage_for(spawn_id),
                )
                if stealth_mod.stealth_enabled():
                    await ctx.add_init_script(stealth_mod.STEALTH_JS)
            if cursor_enabled():
                await ctx.add_init_script(CURSOR_JS)
            page = await ctx.new_page()
            lease = Lease(spawn_id, ctx, page)
            self._leases[spawn_id] = lease
            self.reg.update(spawn_id, status="leased")
            self.reg.log(spawn_id, "lease", "browser context acquired")
            return lease

    async def release(self, spawn_id: str) -> None:
        async with self._lock:
            await self._release_locked(spawn_id)
            self._freed.notify_all()

    async def _release_locked(self, spawn_id: str) -> None:
        lease = self._leases.pop(spawn_id, None)
        if not lease:
            return
        try:
            state = await lease.context.storage_state()
            self._save_storage(spawn_id, state)
            self.reg.update(
                spawn_id, status="idle", url=lease.page.url, storage=json.dumps(state)
            )
        except Exception as e:  # noqa: BLE001 - a dead context must not wedge the pool
            self.reg.log(spawn_id, "error", f"release failed: {e}")
        finally:
            try:
                await lease.context.close()
            except Exception:  # noqa: BLE001
                pass
            self.reg.log(spawn_id, "release", "browser context released")

    async def _evict_one(self) -> bool:
        """Drop the least-recently-used unpinned internal lease. Caller holds the lock."""
        candidates = [l for l in self._leases.values() if l.pinned <= 0]
        if not candidates:
            return False
        victim = min(candidates, key=lambda l: l.last_used)
        await self._release_locked(victim.spawn_id)
        return True

    def pin(self, spawn_id: str, delta: int = 1) -> None:
        if lease := self._leases.get(spawn_id):
            lease.pinned = max(0, lease.pinned + delta)
            lease.touch()

    def active(self) -> list[str]:
        return list(self._leases)

    # ---- external slots (CDP gateway) -----------------------------------
    async def acquire_external(self, lease_id: str, wait_s: float) -> None:
        """Reserve a slot for an outside app, waiting for one to free up.

        Evicts idle internal spawns first: a browsing REPL can be restored
        from disk, a visitor mid-run cannot.
        """
        deadline = time.monotonic() + max(0.0, wait_s)
        async with self._lock:
            # Wait for a free slot on a live browser (a crash relaunch notifies too).
            while not self.healthy or self._used() >= self.max:
                if self.healthy and await self._evict_one():
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise PoolFull(
                        "the browser is restarting"
                        if not self.healthy
                        else f"all {self.max} browser slots are busy "
                        f"({len(self._external)} external, {len(self._leases)} internal)"
                    )
                try:
                    await asyncio.wait_for(self._freed.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    pass
            self._external.add(lease_id)

    async def release_external(self, lease_id: str) -> None:
        async with self._lock:
            self._external.discard(lease_id)
            self._freed.notify_all()

    def stats(self) -> dict:
        return {
            "max": self.max,
            "live": self._used(),
            "healthy": self.healthy,
            "driver": "direct" if self.direct else "playwright",
            "restarts": self.restarts,
            "internal": len(self._leases),
            "external": len(self._external),
            "pinned": sum(1 for l in self._leases.values() if l.pinned > 0),
            "spawns": [
                {"id": l.spawn_id, "pinned": l.pinned, "idle_s": round(time.time() - l.last_used, 1)}
                for l in self._leases.values()
            ],
        }

    # ---- identity on disk -----------------------------------------------
    async def export_session(self, spawn_id: str) -> dict:
        """Current storage_state (cookies + localStorage) of a leased spawn."""
        lease = self._leases.get(spawn_id)
        if not lease:
            raise RuntimeError("spawn has no live browser to save a session from")
        return await lease.context.storage_state()

    def preload_session(self, spawn_id: str, state: dict) -> None:
        """Seed a spawn's stored session so its next lease starts logged in."""
        self._save_storage(spawn_id, state)

    def set_profile(self, spawn_id: str, profile: dict | None) -> None:
        """Assign a coherent identity profile to apply at the spawn's next lease."""
        if profile is None:
            self._spawn_profiles.pop(spawn_id, None)
        else:
            self._spawn_profiles[spawn_id] = profile

    def _storage_path(self, spawn_id: str) -> Path:
        d = PROFILES / spawn_id
        d.mkdir(parents=True, exist_ok=True)
        return d / "storage_state.json"

    def _storage_for(self, spawn_id: str) -> str | None:
        p = self._storage_path(spawn_id)
        return str(p) if p.exists() else None

    def _save_storage(self, spawn_id: str, state: dict) -> None:
        self._storage_path(spawn_id).write_text(json.dumps(state))
