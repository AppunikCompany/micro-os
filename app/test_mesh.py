"""python app/test_mesh.py -- worker mesh: parse, health, routing, autoscale."""
import asyncio, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import mesh as mesh_mod  # noqa: E402

fails = 0
def check(ok, m):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {m}"); fails += 0 if ok else 1

# ---- parsing ----
ws = mesh_mod.parse_workers("https://w1.example|TOK1, https://w2.example/\nhttps://w3.example")
check(len(ws) == 3, "parses comma + newline separated workers")
check(ws[0].token == "TOK1" and ws[0].url == "https://w1.example", "entry carries url + token, trims trailing slash")
check(ws[1].token == "" and ws[1].url == "https://w2.example", "tokenless entry ok, slash stripped")

async def main():
    # ---- health + least-loaded routing ----
    health = {
        "https://w1.example": {"ok": True, "slots": 4, "used": 4},   # full
        "https://w2.example": {"ok": True, "slots": 4, "used": 1},   # 3 free
        "https://w3.example": {"ok": False, "slots": 4, "used": 0},  # down
    }
    async def probe(w, **kw):
        return health[w.url]
    m = mesh_mod.Mesh(mesh_mod.parse_workers("https://w1.example, https://w2.example, https://w3.example"),
                      probe=probe)
    await m.refresh()
    check(m.pick().url == "https://w2.example", "routes to the worker with the most free slots")
    cap = m.capacity()
    check(cap["healthy"] == 2 and cap["total_slots"] == 8, "capacity counts only healthy workers")
    check(cap["free"] == 3, "free slots = healthy capacity minus used")

    # down + full -> no pick
    health["https://w2.example"]["used"] = 4
    await m.refresh()
    check(m.pick() is None, "no pick when every healthy worker is full")

    # an unreachable worker becomes unhealthy, doesn't crash refresh
    async def boom(w, **kw):
        raise ConnectionError("refused")
    m2 = mesh_mod.Mesh(mesh_mod.parse_workers("https://dead.example"), probe=boom)
    await m2.refresh()
    check(not m2.workers[0].healthy and "refused" in m2.workers[0].error, "unreachable worker -> unhealthy with error")
    check(m2.pick() is None, "unhealthy worker is never routed to")

    # ---- autoscale: scale up when saturated ----
    provisioned = []
    async def provision(payload):
        provisioned.append(payload)
        if payload["action"] == "scale_up":
            return {"urls": ["https://w1.example", "https://w2.example", "https://w3.example"]}
        return {"urls": ["https://w1.example"]}
    full = {"https://w1.example": {"ok": True, "slots": 2, "used": 2},
            "https://w2.example": {"ok": True, "slots": 2, "used": 2}}
    async def probe_full(w, **kw):
        return full.get(w.url, {"ok": True, "slots": 2, "used": 0})
    m3 = mesh_mod.Mesh(mesh_mod.parse_workers("https://w1.example, https://w2.example"),
                       probe=probe_full, provision=provision)
    await m3.refresh()
    r = await m3.autoscale()
    check(r["scaled"] and r["action"] == "scale_up", "saturated mesh asks to scale up")
    check(len(m3.workers) == 3, "adopts the provisioner's larger worker set")
    check(provisioned[0]["action"] == "scale_up" and provisioned[0]["current"] == 2,
          "provisioner called with action + current count (the contract)")

    # ---- autoscale: no provisioner -> honest no-op ----
    m4 = mesh_mod.Mesh(mesh_mod.parse_workers("https://w1.example"), probe=probe_full)
    r = await m4.autoscale()
    check(not r["scaled"] and "no provisioner" in r["reason"], "no provisioner -> honest no-op, not fake scaling")

    # ---- autoscale: comfortable utilization -> no action ----
    calm = {"https://w1.example": {"ok": True, "slots": 10, "used": 5}}
    async def probe_calm(w, **kw):
        return calm[w.url]
    m5 = mesh_mod.Mesh(mesh_mod.parse_workers("https://w1.example"), probe=probe_calm, provision=provision)
    await m5.refresh()
    r = await m5.autoscale()
    check(not r["scaled"] and "within band" in r["reason"], "mid-utilization mesh doesn't thrash the provisioner")

asyncio.run(main())
print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
