"""python app/test_agent.py -- autonomous loop: done, stuck-detector, budget, decider contract."""
import asyncio, json, os, sys
from pathlib import Path

os.environ.pop("MICROOS_AGENT_URL", None)
sys.path.insert(0, str(Path(__file__).parent))
import agent  # noqa: E402
import httpx  # noqa: E402

fails = 0
def check(ok, m):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {m}"); fails += 0 if ok else 1

def fake_io():
    """observe/execute that log what the loop drove."""
    done_log = {"url": "https://ex.com/", "observation": "page text"}
    executed = []
    async def observe():
        return done_log
    async def execute(action):
        executed.append(action)
        return {"ok": True, "summary": f"did {action.get('op')}"}
    return observe, execute, executed

async def main():
    # ---- the loop runs steps then stops when the decider says done ----
    observe, execute, executed = fake_io()
    script = [
        {"op": "goto", "url": "https://ex.com/", "browser": True},
        {"op": "act", "action": "click", "ref": 3},
        {"op": "done", "answer": "found it"},
    ]
    i = {"n": 0}
    async def decider(payload):
        a = script[i["n"]]; i["n"] += 1
        decider.last = payload
        return a
    r = await agent.run("find it", observe=observe, execute=execute, decide_fn=decider)
    check(r["done"] and r["answer"] == "found it", "loop ends on 'done' with the decider's answer")
    check(r["steps"] == 2 and len(executed) == 2, "executed exactly the two non-done actions")
    check([t["action"]["op"] for t in r["trace"]] == ["goto", "act"], "trace records each executed action")

    # ---- the decider sees goal, observation and history ----
    check(decider.last["goal"] == "find it" and decider.last["observation"] == "page text",
          "decider is given the goal and current page")
    check(decider.last["history"] and decider.last["history"][-1]["result"].startswith("did"),
          "decider is given the running history")

    # ---- stuck-detector: same action over and over stops the loop ----
    observe, execute, _ = fake_io()
    async def broken(payload):
        return {"op": "act", "action": "click", "ref": 1}  # never progresses, never done
    r = await agent.run("loop forever", observe=observe, execute=execute, decide_fn=broken, stuck_after=3)
    check(not r["done"] and "stuck" in r.get("reason", ""), "repeating the same action trips the stuck-detector")

    # ---- step budget caps a decider that keeps proposing *different* actions ----
    observe, execute, _ = fake_io()
    async def wanderer(payload):
        return {"op": "act", "action": "scroll", "dy": payload["step"] * 100}  # always different
    r = await agent.run("wander", observe=observe, execute=execute, decide_fn=wanderer, max_steps=5)
    check(not r["done"] and r["steps"] == 5 and "max_steps" in r["reason"], "step budget caps a non-terminating loop")

    # ---- disabled when nothing configured ----
    agent.set_decider(None)
    check(not agent.enabled(), "agent disabled with no decider")
    out = await agent.decide({"goal": "x"})
    check(out["op"] == "done" and "no decider" in out.get("error", ""), "decide() off -> done with a clear error")

    # ---- HTTP decider contract ----
    seen = {}
    def handler(request):
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"op": "done", "answer": "ok"})
    os.environ["MICROOS_AGENT_URL"] = "https://decide.example/next"
    out = await agent.decide({"goal": "g", "observation": "o", "history": []},
                             transport=httpx.MockTransport(handler))
    check(out["op"] == "done" and out["answer"] == "ok", "HTTP decider's action is returned")
    check(seen["goal"] == "g" and "observation" in seen, "decider request carries goal + observation (the contract)")
    os.environ.pop("MICROOS_AGENT_URL", None)

asyncio.run(main())
print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
