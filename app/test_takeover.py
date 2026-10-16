"""python app/test_takeover.py -- human-in-the-loop: pause/resume, waiting agent, notify."""
import asyncio, json, os, sys
from pathlib import Path

os.environ["MICROOS_ALLOW_PRIVATE"] = "1"  # don't SSRF-block the in-memory mock webhook
sys.path.insert(0, str(Path(__file__).parent))
import takeover as tk  # noqa: E402
import httpx  # noqa: E402

fails = 0
def check(ok, m):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {m}"); fails += 0 if ok else 1

async def main():
    t = tk.Takeover()

    # ---- basic pause / resume ----
    p = t.pause("s1", "captcha", "/s/s1")
    check(t.is_paused("s1"), "spawn is paused after pause()")
    check(p.info()["view_url"] == "/s/s1" and p.info()["reason"] == "captcha", "pause carries reason + view url")
    check(t.listing() and t.listing()[0]["sid"] == "s1", "paused spawn shows in listing")
    r = t.resume("s1", note="solved it")
    check(r is not None and not t.is_paused("s1"), "resume clears the pause")
    check(r.info()["note"] == "solved it" and r.info()["resumed_at"], "resume records note + time")
    check(t.resume("s1") is None, "resuming an already-resumed spawn is a no-op")
    check(t.listing() == [], "resumed spawn drops out of the listing")

    # ---- a waiting agent unblocks exactly when a human resumes ----
    t.pause("s2", "otp", "/s/s2")
    async def human():
        await asyncio.sleep(0.2)
        t.resume("s2")
    waiter = asyncio.create_task(t.wait("s2", timeout=5))
    await human()
    resumed = await waiter
    check(resumed is True, "agent's wait() returns True once the human resumes")

    # ---- wait times out if nobody shows up ----
    t.pause("s3", "wall", "/s/s3")
    check(await t.wait("s3", timeout=0.2) is False, "wait() returns False on timeout (nobody resumed)")
    check(t.is_paused("s3"), "still paused after a timed-out wait (agent may keep waiting)")

    # ---- notify fires the webhook with the link ----
    posted = []
    def handler(request):
        posted.append(json.loads(request.content)); return httpx.Response(200)
    res = await tk.notify("https://hook.example/x", {"event": "takeover", "sid": "s2", "view_url": "/s/s2"},
                          transport=httpx.MockTransport(handler))
    check(res["ok"] and res["status"] == 200, "notify delivers to the webhook")
    check(posted and posted[0]["view_url"] == "/s/s2", "webhook payload carries the live-view link")

asyncio.run(main())
print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
