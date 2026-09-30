"""python app/test_gateway_isolation.py

Deterministic proof that one lease cannot see or touch another tenant's targets
sharing the same Chromium. The filter is pure message logic, so no browser.
"""
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from cdp_gateway import CdpGateway, ExtLease  # noqa: E402

fails = 0
def check(ok, m):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {m}"); fails += 0 if ok else 1

class FakePool:
    async def acquire_external(self, *a): pass
    async def release_external(self, *a): pass

gw = CdpGateway(FakePool())
# Lease A owns context "CTX-A"; lease B owns "CTX-B".
A = ExtLease(id="a", label="A", tenant="acme"); A.contexts.add("CTX-A")
B = ExtLease(id="b", label="B", tenant="globex"); B.contexts.add("CTX-B")

# ---- getTargets result is filtered to the caller's own context ----
targets_msg = json.dumps({"id": 5, "result": {"targetInfos": [
    {"targetId": "T-A", "type": "page", "browserContextId": "CTX-A", "url": "https://a"},
    {"targetId": "T-B", "type": "page", "browserContextId": "CTX-B", "url": "https://secret-b"},
    {"targetId": "T-D", "type": "page", "url": "https://default-ctx"},
]}})
outA = json.loads(gw._filter_upstream(A, targets_msg))
ids = [t["targetId"] for t in outA["result"]["targetInfos"]]
check(ids == ["T-A"], f"lease A's getTargets shows only its own target ({ids})")
check("T-A" in A.target_ids and "T-B" not in A.target_ids, "A recorded its own target id, not B's")

# ---- a targetCreated event for another context is dropped ----
evt_b = json.dumps({"method": "Target.targetCreated", "params": {"targetInfo": {"targetId": "T-B2", "browserContextId": "CTX-B"}}})
check(gw._filter_upstream(A, evt_b) is None, "A never sees B's targetCreated event")
evt_a = json.dumps({"method": "Target.targetCreated", "params": {"targetInfo": {"targetId": "T-A2", "browserContextId": "CTX-A"}}})
check(gw._filter_upstream(A, evt_a) is not None and "T-A2" in A.target_ids, "A does see its own targetCreated")

# ---- default-context targets (MicroOS's own / other) are hidden from a lease ----
evt_default = json.dumps({"method": "Target.targetCreated", "params": {"targetInfo": {"targetId": "T-DEF"}}})
check(gw._filter_upstream(A, evt_default) is None, "default-context targets are hidden from an external lease")

# ---- client cannot attach to a target it doesn't own (even by guessing the id) ----
attach_b = json.dumps({"id": 9, "method": "Target.attachToTarget", "params": {"targetId": "T-B", "flatten": True}})
check(gw._foreign_target_request(A, attach_b) == 9, "A attaching to B's target is blocked (returns the id to error)")
attach_a = json.dumps({"id": 10, "method": "Target.attachToTarget", "params": {"targetId": "T-A", "flatten": True}})
check(gw._foreign_target_request(A, attach_a) is None, "A attaching to its OWN target is allowed")
getinfo_b = json.dumps({"id": 11, "method": "Target.getTargetInfo", "params": {"targetId": "T-B"}})
check(gw._foreign_target_request(A, getinfo_b) == 11, "A probing B's target info is blocked")

# ---- targetDestroyed for a foreign id is not leaked to A ----
destroy_b = json.dumps({"method": "Target.targetDestroyed", "params": {"targetId": "T-B"}})
check(gw._filter_upstream(A, destroy_b) is None, "A never sees B's targetDestroyed")
destroy_a = json.dumps({"method": "Target.targetDestroyed", "params": {"targetId": "T-A"}})
check(gw._filter_upstream(A, destroy_a) is not None, "A sees its own targetDestroyed")

# ---- non-target traffic passes untouched ----
nav = json.dumps({"id": 12, "method": "Page.navigate", "params": {"url": "https://x"}})
check(gw._filter_upstream(A, nav) == nav and gw._foreign_target_request(A, nav) is None, "unrelated CDP passes through")

print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
