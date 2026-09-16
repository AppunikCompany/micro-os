"""python app/test_mode.py -- MICROOS_MODE=worker only answers browser-lending endpoints."""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from starlette.applications import Starlette  # noqa: E402
from starlette.responses import PlainTextResponse  # noqa: E402
from starlette.routing import Route  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from mode import WorkerModeMiddleware  # noqa: E402

fails = 0


def check(ok, msg):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {msg}")
    if not ok:
        fails += 1


ok = lambda req: PlainTextResponse("ok")  # noqa: E731
paths = ["/", "/healthz", "/api/cdp/leases", "/api/read", "/l/abc", "/api/spawns", "/api/spawns/x/exec", "/s/x", "/api/stats"]
app = Starlette(routes=[Route(p, ok, methods=["GET", "POST"]) for p in paths])
client = TestClient(WorkerModeMiddleware(app))

os.environ.pop("MICROOS_MODE", None)
check(client.post("/api/spawns/x/exec").status_code == 200, "default mode: REPL reachable")

os.environ["MICROOS_MODE"] = "worker"
for p in ["/healthz", "/api/cdp/leases", "/api/read", "/l/abc"]:
    check(client.get(p).status_code == 200, f"worker mode: {p} allowed")
for p in ["/", "/api/spawns", "/api/spawns/x/exec", "/s/x", "/api/stats"]:
    check(client.post(p).status_code == 404, f"worker mode: {p} blocked")

print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
