"""python app/test_stealth.py -- stealth patches + cursor overlay in real Chromium."""
import asyncio, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from stealth import STEALTH_JS, DEFAULT_UA, stealth_launch_flags  # noqa: E402
from cursor import CURSOR_JS  # noqa: E402

fails = 0
def check(ok, m):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {m}"); fails += 0 if ok else 1

import os
os.environ["MICROOS_STEALTH"] = "1"

async def main():
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        b = await pw.chromium.launch(args=["--no-sandbox", *stealth_launch_flags()])

        # ---- without stealth: the tells are present (baseline) ----
        base = await b.new_context()
        bp = await base.new_page()
        await bp.goto("data:text/html,<h1>hi</h1>")
        wd_before = await bp.evaluate("navigator.webdriver")
        await base.close()

        # ---- with the init script ----
        ctx = await b.new_context(user_agent=DEFAULT_UA)
        await ctx.add_init_script(STEALTH_JS)
        await ctx.add_init_script(CURSOR_JS)
        p = await ctx.new_page()
        await p.goto("data:text/html,<body><h1>page</h1></body>")

        check(await p.evaluate("navigator.webdriver") in (False, None), f"navigator.webdriver hidden (was {wd_before})")
        check(await p.evaluate("navigator.plugins.length") > 0, "navigator.plugins non-empty")
        check(await p.evaluate("!!window.chrome && !!window.chrome.runtime"), "window.chrome.runtime present")
        check(await p.evaluate("navigator.languages.join(',')") == "en-US,en", "languages look normal")
        check("HeadlessChrome" not in await p.evaluate("navigator.userAgent"), "UA has no HeadlessChrome")
        vendor = await p.evaluate("""() => { const gl = document.createElement('canvas').getContext('webgl');
            return gl ? gl.getParameter(37445) : 'nogl'; }""")
        check(vendor in ("Intel Inc.", "nogl"), f"WebGL vendor spoofed or unavailable ({vendor})")
        check(await p.evaluate("navigator.hardwareConcurrency >= 4"), "hardwareConcurrency plausible")

        # ---- cursor overlay follows the mouse ----
        await p.mouse.move(120, 90)
        await p.mouse.move(300, 220)
        await p.wait_for_timeout(100)
        exists = await p.evaluate("!!document.getElementById('__microos_cursor')")
        transform = await p.evaluate("(document.getElementById('__microos_cursor')||{style:{}}).style.transform")
        check(exists, "synthetic cursor element injected")
        check("translate(300px, 220px)" in (transform or ""), f"cursor followed the mouse ({transform})")

        await b.close()
    print("ALL PASS" if not fails else f"{fails} FAILED")
    sys.exit(1 if fails else 0)

asyncio.run(main())
