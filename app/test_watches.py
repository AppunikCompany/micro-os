"""python app/test_watches.py -- change monitoring: diff, change detection, webhook.

No network: the page content is stubbed and the webhook is an httpx MockTransport
that captures what MicroOS would POST on a change.
"""
import asyncio, json, os, sys, tempfile
from pathlib import Path

os.environ["MICROOS_ALLOW_PRIVATE"] = "1"  # don't SSRF-block the in-memory mock webhook
tmp = tempfile.mkdtemp(prefix="watch-test-")
sys.path.insert(0, str(Path(__file__).parent))
import registry as reg_mod  # noqa: E402
reg_mod.DATA = Path(tmp)
import watches  # noqa: E402
watches.DATA = Path(tmp)
watches.WATCH_DIR = Path(tmp) / "watches"
watches.MIN_INTERVAL = 0  # let the test control timing
import httpx  # noqa: E402

fails = 0
def check(ok, m):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {m}"); fails += 0 if ok else 1

# ---- stub the page content the watch sees ----
PAGE = {"text": "line one\nline two\nline three"}
async def fake_content(url, mode):
    return PAGE["text"], ""
watches._content = fake_content

# ---- capture webhook deliveries ----
posted = []
def hook_handler(request):
    posted.append(json.loads(request.content))
    return httpx.Response(200, json={"ok": True})
transport = httpx.MockTransport(hook_handler)

async def main():
    w = watches.create("acme", "https://ex.com/page", 60, "https://hook.example/notify")
    full = watches.load("acme", w["id"])

    r1 = await watches.check("acme", full, transport=transport)
    check(r1["ok"] and r1["first_seen"] and not r1["changed"], "first check seeds, reports no change")
    check(len(posted) == 0, "first check does not fire the webhook")

    full = watches.load("acme", w["id"])
    r2 = await watches.check("acme", full, transport=transport)
    check(r2["ok"] and not r2["changed"], "unchanged page -> no change")
    check(len(posted) == 0, "unchanged page does not fire the webhook")

    PAGE["text"] = "line one\nline two CHANGED\nline three\nline four"
    full = watches.load("acme", w["id"])
    r3 = await watches.check("acme", full, transport=transport)
    check(r3["changed"], "edited page detected as changed")
    check(r3["diff"]["added"] >= 1 and r3["diff"]["removed"] >= 1, "diff counts added/removed lines")
    check("CHANGED" in r3["diff"]["patch"], "diff patch shows the changed text")
    check(len(posted) == 1, "change fires the webhook exactly once")
    check(posted[0]["watch_id"] == w["id"] and posted[0]["changed"] is True, "webhook payload identifies the watch")
    check(r3["webhook"]["ok"] and r3["webhook"]["status"] == 200, "webhook delivery recorded as 200")

    # listing hides the stored page body
    lst = watches.listing("acme")
    check(len(lst) == 1 and "last_text" not in lst[0], "listing omits the stored page body")
    check(lst[0]["changes"] == 1, "change counter incremented")

    # a page that needs a browser is reported, not diffed as noise
    async def needs_browser(url, mode):
        return None, "page needs a browser"
    watches._content = needs_browser
    full = watches.load("acme", w["id"])
    r4 = await watches.check("acme", full, transport=transport)
    check(not r4["ok"] and "browser" in r4["error"], "unwatchable page reports an error, not a false change")

    check(watches.delete("acme", w["id"]) and watches.load("acme", w["id"]) is None, "delete removes the watch")

asyncio.run(main())
print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
