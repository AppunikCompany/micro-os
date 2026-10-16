"""python app/test_vision.py -- vision locator: contract, validation, pluggability."""
import asyncio, json, os, sys
from pathlib import Path

os.environ.pop("MICROOS_VISION_URL", None)
sys.path.insert(0, str(Path(__file__).parent))
import vision  # noqa: E402
import httpx  # noqa: E402

fails = 0
def check(ok, m):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {m}"); fails += 0 if ok else 1

VP = {"width": 1280, "height": 800}

async def main():
    # ---- disabled by default ----
    vision.set_locator(None)
    check(not vision.enabled(), "vision is off when nothing is configured")
    r = await vision.locate(b"png", "the button", VP)
    check(not r["found"] and "not configured" in r["error"], "locate off -> clear 'not configured'")

    # ---- in-process locator (the test/embedding seam) ----
    async def good(img, instruction, vp):
        return {"found": True, "x": 100, "y": 200, "confidence": 0.9}
    vision.set_locator(good)
    check(vision.enabled(), "vision is on once a locator is set")
    r = await vision.locate(b"png", "Submit", VP)
    check(r["found"] and r["x"] == 100 and r["y"] == 200 and r["confidence"] == 0.9, "locator coords pass through")

    # ---- not-found is reported, not faked ----
    async def miss(img, instruction, vp):
        return {"found": False, "error": "no such element"}
    vision.set_locator(miss)
    r = await vision.locate(b"png", "ghost", VP)
    check(not r["found"] and r["error"] == "no such element", "not-found is surfaced honestly")

    # ---- a point outside the viewport is rejected (don't click into the void) ----
    async def off(img, instruction, vp):
        return {"found": True, "x": 5000, "y": 9000}
    vision.set_locator(off)
    r = await vision.locate(b"png", "far away", VP)
    check(not r["found"] and "outside" in r["error"], "out-of-viewport point rejected")

    # ---- float coords are rounded to pixels ----
    async def floaty(img, instruction, vp):
        return {"x": 10.6, "y": 20.4}  # found defaults True
    vision.set_locator(floaty)
    r = await vision.locate(b"png", "x", VP)
    check(r["found"] and r["x"] == 11 and r["y"] == 20, "float coords round to int pixels")

    # ---- garbage coords don't crash ----
    async def junk(img, instruction, vp):
        return {"found": True, "x": "nope"}
    vision.set_locator(junk)
    r = await vision.locate(b"png", "x", VP)
    check(not r["found"] and "usable" in r["error"], "unparseable coords -> found False, no crash")

    # ---- HTTP locator path via MockTransport (the real deployment contract) ----
    vision.set_locator(None)
    os.environ["MICROOS_VISION_URL"] = "https://vision.example/locate"
    seen = {}
    def handler(request):
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"found": True, "x": 42, "y": 24, "confidence": 0.5})
    r = await vision.locate(b"\x89PNG", "the logo", VP, transport=httpx.MockTransport(handler))
    check(r["found"] and r["x"] == 42 and r["y"] == 24, "HTTP locator returns coords")
    check("image_b64" in seen and seen["instruction"] == "the logo" and seen["viewport"] == VP,
          "HTTP request carries image, instruction and viewport (the contract)")
    os.environ.pop("MICROOS_VISION_URL", None)

asyncio.run(main())
print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
