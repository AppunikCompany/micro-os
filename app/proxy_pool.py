"""Datacenter proxy pool: assign an outbound proxy per lease, rotate across leases.

Why per-lease and sticky, not per-request: a single page's subresources,
redirects and XHRs must exit from ONE IP, or logins and cookies break and the
changing IP is itself a bot signal. So a lease keeps its assigned proxy for its
whole life; rotation happens when the NEXT lease is handed a different one.

Config: MICROOS_PROXIES, one proxy per line or comma-separated. Each entry is
    [scheme://][user:pass@]host:port[|label]
scheme defaults to http. An optional |label (or the host) names the exit for
logs and for a client that asks for a specific one. Empty config = no proxying;
leases go out MicroOS's own IP as before.

    MICROOS_PROXIES="http://user:pass@dc1.example:8000|us, dc2.example:8000|eu"

A proxy that fails to connect is quarantined for MICROOS_PROXY_COOLDOWN_S
(default 120) and skipped; assignment falls back to the next healthy one, or to
no proxy if all are cooling down (better a direct request than a stalled lease).
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit


@dataclass
class Proxy:
    host: str
    port: int
    label: str
    username: str | None = None
    password: str | None = None
    # Monotonic time until which this proxy is skipped after a failure.
    cooldown_until: float = 0.0
    assigned: int = 0
    failures: int = 0

    @property
    def auth(self) -> tuple[str, str] | None:
        return (self.username, self.password) if self.username is not None else None

    def redacted(self) -> str:
        creds = f"{self.username}:***@" if self.username else ""
        return f"{creds}{self.host}:{self.port} ({self.label})"


def _parse_entry(raw: str) -> Proxy | None:
    raw = raw.strip()
    if not raw:
        return None
    spec, _, label = raw.partition("|")
    spec = spec.strip()
    if "://" not in spec:
        spec = "http://" + spec
    u = urlsplit(spec)
    if not u.hostname or not u.port:
        raise ValueError(f"proxy needs host:port -> {raw!r}")
    return Proxy(
        host=u.hostname,
        port=u.port,
        label=(label.strip() or u.hostname),
        username=u.username,
        password=u.password,
    )


def parse_proxies(raw: str) -> list[Proxy]:
    entries = [p for line in raw.replace(",", "\n").splitlines() if (p := line.strip())]
    return [proxy for e in entries if (proxy := _parse_entry(e))]


@dataclass
class ProxyPool:
    proxies: list[Proxy] = field(default_factory=list)
    cooldown_s: float = 120.0
    _cursor: int = 0
    now: object = time.monotonic

    @classmethod
    def from_env(cls) -> "ProxyPool":
        return cls(
            proxies=parse_proxies(os.getenv("MICROOS_PROXIES", "")),
            cooldown_s=float(os.getenv("MICROOS_PROXY_COOLDOWN_S", "120") or 120),
        )

    @property
    def enabled(self) -> bool:
        return bool(self.proxies)

    def by_label(self, label: str) -> Proxy | None:
        return next((p for p in self.proxies if p.label == label), None)

    def assign(self, prefer_label: str | None = None) -> Proxy | None:
        """Round-robin over healthy proxies, sticky once returned to the caller.

        prefer_label pins a lease to a named exit (e.g. a region); if that one is
        cooling down the caller still gets it, since a region request is explicit.
        """
        if not self.proxies:
            return None
        if prefer_label:
            chosen = self.by_label(prefer_label)
            if chosen:
                chosen.assigned += 1
                return chosen

        n = len(self.proxies)
        now = self.now()
        for step in range(n):
            proxy = self.proxies[(self._cursor + step) % n]
            if proxy.cooldown_until <= now:
                self._cursor = (self._cursor + step + 1) % n
                proxy.assigned += 1
                return proxy
        # Everything is cooling down: go direct rather than stall the lease.
        return None

    def mark_failed(self, proxy: Proxy) -> None:
        proxy.failures += 1
        proxy.cooldown_until = self.now() + self.cooldown_s
        print(f"[proxy] {proxy.redacted()} failed; cooling down {self.cooldown_s:.0f}s")

    def stats(self) -> dict:
        now = self.now()
        return {
            "enabled": self.enabled,
            "count": len(self.proxies),
            "healthy": sum(1 for p in self.proxies if p.cooldown_until <= now),
            "proxies": [
                {
                    "label": p.label,
                    "assigned": p.assigned,
                    "failures": p.failures,
                    "cooling": p.cooldown_until > now,
                }
                for p in self.proxies
            ],
        }
