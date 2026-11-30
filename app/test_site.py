"""python app/test_site.py -- marketing page is public at /, the app stays token-gated at /app."""

import os
import sys
from pathlib import Path

HERE = Path(__file__).parent
fails = 0


def check(ok, msg):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {msg}")
    if not ok:
        fails += 1


os.environ["MICROOS_TOKEN"] = "s3cret"
os.environ.setdefault("MICROOS_DATA", str(HERE.parent / "data" / "_test_site"))
sys.path.insert(0, str(HERE))
from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402

c = TestClient(main.app)  # no `with`: skips lifespan, so no Chromium is launched

r = c.get("/")
check(r.status_code == 200 and "shared browser pool" in r.text, "/ serves the marketing page without a token")
check('rel="canonical" href="https://microos.appunik.space/"' in r.text, "page carries the canonical URL")
check(c.get("/app").status_code == 401, "/app requires a token")
check(c.get("/app", headers={"Authorization": "Bearer s3cret"}).status_code == 200, "/app loads with the token")
check(c.get("/api/spawns").status_code == 401, "API still requires a token")
check(c.get("/s/x/../../api/spawns").status_code in (401, 404), "no path trick opens the API")

print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
