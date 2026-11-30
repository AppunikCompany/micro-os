"""python app/test_admin.py -- operator-only endpoints, takeover tenant scoping,
pause release/expiry. HTTP-level against the real app (lifespan not started, no Chromium)."""
import os, sys, tempfile
from pathlib import Path

tmp = tempfile.mkdtemp(prefix="admin-test-")
os.environ.pop("MICROOS_TOKEN", None)
os.environ["MICROOS_KEYS"] = "kop:ops:admin, ka:acme, kb:globex"
os.environ["MICROOS_URLS"] = "http://w1.invalid"
sys.path.insert(0, str(Path(__file__).parent))
import registry as reg_mod  # noqa: E402
reg_mod.DATA = Path(tmp)
reg_mod.PROFILES = Path(tmp) / "profiles"
import tenants  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402
import main  # noqa: E402
import takeover as tk  # noqa: E402

fails = 0
def check(ok, m):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {m}"); fails += 0 if ok else 1

c = TestClient(main.app)
H = lambda k: {"Authorization": f"Bearer {k}"}

# ---- tenant config ----
reg = tenants.registry()
check(reg.is_admin("ops") and not reg.is_admin("acme"), "inline `admin` flag marks only that tenant")
check(tenants._parse_inline("legacy")[0].admin is False, "inline key without flag is not admin")
solo = tenants.TenantRegistry({"t": tenants.Tenant(id="default", key="t", admin=True)})
check(solo.is_admin("default"), "legacy single-token tenant is an operator")

# ---- operator-only endpoints ----
for method, path in [("get", "/api/usage?all=true"), ("get", "/api/mesh"),
                     ("post", "/api/mesh/autoscale"), ("post", "/api/cache/clear")]:
    r = getattr(c, method)(path, headers=H("ka"))
    check(r.status_code == 403, f"{method.upper()} {path} -> 403 for a normal tenant ({r.status_code})")
    r = getattr(c, method)(path, headers=H("kop"))
    check(r.status_code != 403, f"{method.upper()} {path} allowed for the operator ({r.status_code})")
check(c.get("/api/usage", headers=H("ka")).status_code == 200, "a tenant can still read its own usage")

# ---- takeover is tenant-scoped ----
sid = main.reg.create("t1")
r = c.post(f"/api/spawns/{sid}/pause", headers=H("ka"), json={"reason": "captcha"})
check(r.status_code == 200 and r.json()["paused"], "acme pauses a spawn")
check(c.post(f"/api/spawns/{sid}/pause", headers=H("ka"), json={}).status_code == 409, "double pause -> 409")
check(len(c.get("/api/takeovers", headers=H("ka")).json()["paused"]) == 1, "acme sees its own pause")
check(c.get("/api/takeovers", headers=H("kb")).json()["paused"] == [], "globex does not see acme's pause")
check(len(c.get("/api/takeovers", headers=H("kop")).json()["paused"]) == 1, "operator sees every pause")
check(c.post(f"/api/spawns/{sid}/resume", headers=H("kb"), json={}).status_code == 404, "globex can't resume acme's spawn")
check(main.takeover.is_paused(sid), "...and it stays paused")
check(c.post(f"/api/spawns/{sid}/resume", headers=H("ka"), json={"note": "ok"}).status_code == 200, "owner resumes")
check(main.reg.get(sid)["status"] == "leased" and not main.takeover.is_paused(sid), "status restored on resume")

# ---- wait timeout releases the pause (no leaked pin) ----
pinned = []
main.pool.pin = lambda s, d=1: pinned.append(d)
r = c.post(f"/api/spawns/{sid}/pause", headers=H("ka"), json={"wait": True, "timeout": 0.01})
check(r.json()["timed_out"] is True, "wait=true times out")
check(not main.takeover.is_paused(sid), "timed-out pause is released, not left paused")
check(pinned == [1, -1], f"pin released on timeout (pin calls {pinned})")
r = c.post(f"/api/spawns/{sid}/pause", headers=H("ka"), json={"wait": True, "timeout": 0.01, "keep": True})
check(main.takeover.is_paused(sid), "keep=true leaves it paused for the human")
main.takeover.discard(sid)

# ---- timeout is bounded ----
check(tk.MAX_PAUSE_S > 0, "MAX_PAUSE_S is positive")

# ---- expiry ----
t = tk.Takeover()
t.pause("a", "x", "/s/a"); t.pause("b", "x", "/s/b")
check(t.expired() == [], "fresh pauses are not expired")
check(sorted(t.expired(now=__import__("time").time() + tk.MAX_PAUSE_S + 5)) == ["a", "b"], "old unattended pauses expire")
t.resume("a")
check(t.expired(now=__import__("time").time() + tk.MAX_PAUSE_S + 5) == ["b"], "resumed pauses don't expire")

print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
