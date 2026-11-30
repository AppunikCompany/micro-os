"""python app/test_flow_replay.py -- replay stops at the first failed step; secrets
are never recorded and are supplied at replay; no real browser (fakes)."""
import os, sys, tempfile
from pathlib import Path

tmp = tempfile.mkdtemp(prefix="replay-test-")
os.environ["MICROOS_TOKEN"] = "tok"
sys.path.insert(0, str(Path(__file__).parent))
import registry as reg_mod  # noqa: E402
reg_mod.DATA = Path(tmp); reg_mod.PROFILES = Path(tmp) / "profiles"
from starlette.testclient import TestClient  # noqa: E402
import main, flows  # noqa: E402

fails = 0
def check(ok, m):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {m}"); fails += 0 if ok else 1

class FakePage:
    async def wait_for_timeout(self, ms): pass
    async def evaluate(self, js): return False
class Lease: page = FakePage()

PAGE = {"url": "https://ex.com", "elements": [
    {"i": 1, "role": "input", "label": "Email", "type": "text", "x": 1, "y": 1},
    {"i": 2, "role": "button", "label": "Submit", "x": 2, "y": 2}]}
applied = []
async def fake_goto(sid, url, browser): main.pool._fake.add(sid); return {"snapshot": {"url": url}}
async def fake_lease(sid): return Lease()
async def fake_snap(page): return PAGE
async def fake_apply(page, action, el, text, key, dy, human): applied.append((action, (el or {}).get("label"), text))
class FakePool:
    _fake = set()
    def active(self): return list(self._fake)
    lease = staticmethod(fake_lease)
    async def release(self, sid): pass
    def pin(self, *a): pass
main.pool = FakePool()
main.route_goto = fake_goto
main.semantic.snapshot_settled = fake_snap
main.semantic.render = lambda s: "page"
main._apply_action = fake_apply

c = TestClient(main.app); H = {"Authorization": "Bearer tok"}
def run(name, **body): return c.post(f"/api/flows/{name}/run", headers=H, json=body).json()

goto = {"op": "goto", "url": "https://ex.com", "browser": True}
desc = lambda l, r: {"role": r, "label": l, "href": "", "name": ""}

# ---- a missed element stops the run: Submit must NOT be clicked ----
flows.save("default", "miss", [goto,
    {"op": "act", "action": "fill", "descriptor": desc("Gone", "input"), "text": "x"},
    {"op": "act", "action": "click", "descriptor": desc("Submit", "button")}])
applied.clear(); r = run("miss")
check(r["ok"] is False and r["steps_run"] == 2 and r["steps_total"] == 3, f"stops at the failed step ({r['steps_run']}/{r['steps_total']})")
check(applied == [], "nothing after the miss was executed (no click on an unfilled form)")
check("couldn't find" in r["trace"][-1]["error"], "the failure says which element was missing")

# ---- happy path ----
flows.save("default", "ok", [goto,
    {"op": "act", "action": "fill", "descriptor": desc("Email", "input"), "text": "a@b.c"},
    {"op": "act", "action": "click", "descriptor": desc("Submit", "button")}])
applied.clear(); r = run("ok")
check(r["ok"] and applied == [("fill", "Email", "a@b.c"), ("click", "Submit", "")], "all steps run when everything resolves")

# ---- malformed / unknown steps fail cleanly, not 500 ----
flows.save("default", "bad", [{"op": "goto"}, goto])
r = run("bad"); check(r["ok"] is False and r["steps_run"] == 1, "goto with no url is reported, run stops")
flows.save("default", "unk", [goto, {"op": "extract"}, {"op": "act", "action": "click", "descriptor": desc("Submit", "button")}])
applied.clear(); r = run("unk")
check(r["ok"] is False and applied == [], "unknown step stops the run")

# ---- secrets: never recorded, supplied at replay ----
flows.save("default", "sec", [goto,
    {"op": "act", "action": "fill", "descriptor": desc("Email", "input"), "text": "a@b.c"},
    {"op": "act", "action": "fill", "descriptor": desc("Email", "input"), "secret": True, "var": "Email"}])
applied.clear(); r = run("sec")
check(r["ok"] is False and "secret" in r["trace"][-1]["error"], "missing secret var stops the run")
applied.clear(); r = run("sec", vars={"Email": "pw-from-caller"})
check(r["ok"] and applied[-1][2] == "pw-from-caller", "secret text comes from vars at replay")
check("pw-from-caller" not in (Path(tmp) / "flows" / "default" / "sec.json").read_text(), "the secret never touched disk")

# ---- recording a password fill stores no text ----
import asyncio
sid = main.reg.create("rec"); main._recorders[sid] = flows.Recorder()
class Req:
    scope = {"microos_tenant": "default"}
    async def body(self): return b"{}"
    async def json(self): return {}
el = {"i": 9, "role": "input", "label": "Password", "type": "password", "x": 1, "y": 1}
main._last_snapshot[sid] = {"elements": [el], "url": "u"}
class RecPage(FakePage): pass
async def fake_lease2(s): return type("L", (), {"page": RecPage()})()
main.pool.lease = staticmethod(fake_lease2)
main.pool._fake.add(sid)
main.reg.update(sid, url="u")
r = c.post(f"/api/spawns/{sid}/act", headers=H, json={"action": "fill", "ref": 9, "text": "supersecret"})
step = main._recorders[sid].steps[-1] if main._recorders[sid].steps else {}
check(step.get("secret") is True and "text" not in step and step.get("var") == "Password",
      f"password fill is recorded as a secret with no text ({r.status_code}: {step})")

print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
