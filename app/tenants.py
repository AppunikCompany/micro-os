"""Per-tenant API keys and quotas.

One MicroOS can serve several callers. Each gets an API key that maps to a
tenant with its own quotas; the CDP gateway scopes browser leases and the
target-visibility filter to that tenant. Backward compatible: with only
MICROOS_TOKEN set, there is one implicit tenant ("default") with no limits, so
single-key deployments behave exactly as before.

Config, in priority order:
  MICROOS_KEYS_FILE   path to JSON: [{"key","tenant","label",
                        "max_concurrent","max_per_hour","max_lease_seconds"}, ...]
  MICROOS_KEYS        inline: "key1:tenantA:concurrent=2:hour=100:ttl=600, key2:tenantB:admin"
  MICROOS_TOKEN       one unlimited "default" tenant (legacy)

Quotas (0 = unlimited): max_concurrent leases at once, max_per_hour new leases
in a rolling hour, max_lease_seconds hard cap on one lease (overrides the
global TTL downward, never upward).

Operator ("admin") tenants may use cross-tenant endpoints: every tenant's usage,
mesh status/autoscale, and cache control. The single legacy MICROOS_TOKEN tenant
and the no-auth laptop tenant are operators; named tenants are not unless their
entry sets "admin": true (keys file) or carries the bare `admin` flag (inline).
"""

from __future__ import annotations

import hmac
import json
import os
import time
from collections import deque
from dataclasses import dataclass, field


@dataclass
class Tenant:
    id: str
    key: str
    label: str = ""
    max_concurrent: int = 0
    max_per_hour: int = 0
    max_lease_seconds: int = 0
    admin: bool = False
    # runtime
    active: int = 0
    _starts: deque = field(default_factory=deque)

    def _prune(self, now: float) -> None:
        while self._starts and now - self._starts[0] > 3600:
            self._starts.popleft()

    def can_lease(self, now: float | None = None) -> tuple[bool, str]:
        now = now if now is not None else time.time()
        self._prune(now)
        if self.max_concurrent and self.active >= self.max_concurrent:
            return False, f"tenant '{self.id}' at its concurrent limit ({self.max_concurrent})"
        if self.max_per_hour and len(self._starts) >= self.max_per_hour:
            return False, f"tenant '{self.id}' at its hourly limit ({self.max_per_hour}/h)"
        return True, ""

    def on_start(self, now: float | None = None) -> None:
        now = now if now is not None else time.time()
        self.active += 1
        self._starts.append(now)

    def on_end(self) -> None:
        self.active = max(0, self.active - 1)

    def lease_ttl(self, default_ttl: float) -> float:
        return min(default_ttl, self.max_lease_seconds) if self.max_lease_seconds else default_ttl

    def public(self, now: float | None = None) -> dict:
        now = now if now is not None else time.time()
        self._prune(now)
        return {
            "id": self.id,
            "label": self.label,
            "admin": self.admin,
            "active": self.active,
            "last_hour": len(self._starts),
            "limits": {
                "concurrent": self.max_concurrent or None,
                "per_hour": self.max_per_hour or None,
                "lease_seconds": self.max_lease_seconds or None,
            },
        }


def _parse_inline(raw: str) -> list[Tenant]:
    tenants: list[Tenant] = []
    for entry in raw.replace("\n", ",").split(","):
        entry = entry.strip()
        if not entry:
            continue
        parts = entry.split(":")
        key = parts[0].strip()
        tenant_id = parts[1].strip() if len(parts) > 1 and "=" not in parts[1] else key[:8]
        opts = {"concurrent": 0, "hour": 0, "ttl": 0}
        is_admin = any(p.strip().lower() == "admin" for p in parts[1:])
        if len(parts) > 1 and parts[1].strip().lower() == "admin":
            tenant_id = key[:8]  # "key:admin" -> no explicit tenant id
        for p in parts:
            if "=" in p:
                k, _, v = p.partition("=")
                if k.strip() in opts:
                    try:
                        opts[k.strip()] = int(v)
                    except ValueError:
                        pass
        if key:
            tenants.append(Tenant(id=tenant_id, key=key, label=tenant_id,
                                  max_concurrent=opts["concurrent"], max_per_hour=opts["hour"],
                                  max_lease_seconds=opts["ttl"], admin=is_admin))
    return tenants


def _load() -> dict[str, Tenant]:
    path = os.getenv("MICROOS_KEYS_FILE", "").strip()
    entries: list[Tenant] = []
    if path and os.path.exists(path):
        try:
            for row in json.loads(open(path).read()):
                entries.append(Tenant(
                    id=str(row.get("tenant") or row.get("id") or row["key"][:8]),
                    key=str(row["key"]),
                    label=str(row.get("label", row.get("tenant", ""))),
                    max_concurrent=int(row.get("max_concurrent", 0)),
                    max_per_hour=int(row.get("max_per_hour", 0)),
                    max_lease_seconds=int(row.get("max_lease_seconds", 0)),
                    admin=bool(row.get("admin", False)),
                ))
        except Exception as e:  # noqa: BLE001
            print(f"[microos] MICROOS_KEYS_FILE unreadable ({e}); ignoring")
    elif os.getenv("MICROOS_KEYS", "").strip():
        entries = _parse_inline(os.environ["MICROOS_KEYS"])
    elif os.getenv("MICROOS_TOKEN", "").strip():
        entries = [Tenant(id="default", key=os.environ["MICROOS_TOKEN"].strip(), label="default", admin=True)]
    elif os.getenv("MICROOS_ALLOW_NO_TOKEN", "").strip() in ("1", "true", "yes"):
        entries = [Tenant(id="local", key="", label="local (no auth)", admin=True)]
    return {t.key: t for t in entries}


class TenantRegistry:
    def __init__(self, tenants: dict[str, Tenant] | None = None) -> None:
        self.by_key = tenants if tenants is not None else _load()

    @property
    def multi(self) -> bool:
        return len(self.by_key) > 1 or any(t.id != "default" and t.id != "local" for t in self.by_key.values())

    @property
    def open_access(self) -> bool:
        return any(t.key == "" for t in self.by_key.values())

    def resolve(self, token: str) -> Tenant | None:
        if self.open_access:
            return next(iter(self.by_key.values()))
        for key, tenant in self.by_key.items():
            if key and hmac.compare_digest(token.encode(), key.encode()):
                return tenant
        return None

    def get(self, tenant_id: str) -> Tenant | None:
        return next((t for t in self.by_key.values() if t.id == tenant_id), None)

    def is_admin(self, tenant_id: str) -> bool:
        t = self.get(tenant_id)
        return bool(t and t.admin)

    def stats(self) -> list[dict]:
        now = time.time()
        return [t.public(now) for t in self.by_key.values()]


_registry: TenantRegistry | None = None


def registry() -> TenantRegistry:
    global _registry
    if _registry is None:
        _registry = TenantRegistry()
    return _registry
