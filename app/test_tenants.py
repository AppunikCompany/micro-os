"""python app/test_tenants.py -- API keys, tenant resolution, quotas."""
import sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from tenants import Tenant, TenantRegistry, _parse_inline  # noqa: E402

fails = 0
def check(ok, m):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {m}"); fails += 0 if ok else 1

# ---- inline parsing ----
ts = _parse_inline("k1:acme:concurrent=2:hour=50:ttl=600, k2:globex, k3")
by = {t.id: t for t in ts}
check(len(ts) == 3, f"parsed 3 ({len(ts)})")
check(by["acme"].key == "k1" and by["acme"].max_concurrent == 2 and by["acme"].max_per_hour == 50 and by["acme"].max_lease_seconds == 600, "acme quotas parsed")
check(by["globex"].max_concurrent == 0, "globex has no limits")

# ---- resolution ----
reg = TenantRegistry({t.key: t for t in ts})
check(reg.resolve("k1").id == "acme", "resolve k1 -> acme")
check(reg.resolve("nope") is None, "unknown key -> None")
check(reg.multi, "multiple named tenants -> multi")

# ---- single-key (legacy) ----
solo = TenantRegistry({"tok": Tenant(id="default", key="tok")})
check(solo.resolve("tok").id == "default" and not solo.multi, "single default key is not multi")

# ---- open access ----
op = TenantRegistry({"": Tenant(id="local", key="")})
check(op.open_access and op.resolve("anything").id == "local", "open access resolves anyone to the single tenant")

# ---- concurrent quota ----
t = Tenant(id="x", key="x", max_concurrent=2)
t.on_start(); t.on_start()
ok, why = t.can_lease()
check(not ok and "concurrent" in why, f"blocks at concurrent limit ({why})")
t.on_end()
check(t.can_lease()[0], "frees up after a lease ends")

# ---- hourly quota with a fake clock ----
clock = [1000.0]
h = Tenant(id="h", key="h", max_per_hour=3)
for _ in range(3):
    h.on_start(clock[0]); h.on_end()
check(not h.can_lease(clock[0])[0], "blocks at hourly limit")
check(not h.can_lease(clock[0] + 3599)[0], "still blocked within the hour")
check(h.can_lease(clock[0] + 3601)[0], "hourly window rolls off after an hour")

# ---- per-tenant TTL never exceeds the global, can shorten it ----
check(Tenant(id="a", key="a", max_lease_seconds=300).lease_ttl(1800) == 300, "tenant TTL shortens the global")
check(Tenant(id="b", key="b").lease_ttl(1800) == 1800, "no tenant TTL keeps the global")
check(Tenant(id="c", key="c", max_lease_seconds=9999).lease_ttl(1800) == 1800, "tenant TTL can't exceed the global")

print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
