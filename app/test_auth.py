"""python app/test_auth.py -- token middleware, fail-closed startup, log redaction."""

import logging
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).parent
fails = 0


def check(ok, msg):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {msg}")
    if not ok:
        fails += 1


# ---- startup refuses without a token ----
env = {k: v for k, v in os.environ.items() if k not in ("MICROOS_TOKEN", "MICROOS_ALLOW_NO_TOKEN")}
env["PORT"] = "0"
r = subprocess.run([sys.executable, str(HERE / "serve.py")], env=env, capture_output=True, text=True, timeout=60)
check(r.returncode != 0 and "MICROOS_TOKEN is not set" in (r.stderr + r.stdout), "serve.py refuses to start without MICROOS_TOKEN")

# ---- middleware ----
os.environ["MICROOS_TOKEN"] = "s3cret"
sys.path.insert(0, str(HERE))
import auth  # noqa: E402
from serve import RedactToken  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.responses import PlainTextResponse  # noqa: E402
from starlette.routing import Route  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

app = Starlette(routes=[Route("/x", lambda req: PlainTextResponse("ok"), methods=["GET", "POST"]), Route("/healthz", lambda req: PlainTextResponse("up"))])
client = TestClient(auth.TokenMiddleware(app))

check(client.get("/x").status_code == 401, "no token -> 401")
check(client.get("/x", headers={"Authorization": "Bearer nope"}).status_code == 401, "wrong token -> 401")
check(client.get("/x", headers={"Authorization": "Bearer s3cret"}).text == "ok", "bearer token accepted")
check(client.get("/healthz").text == "up", "/healthz stays open")

res = client.get("/x?token=s3cret&a=1", follow_redirects=False)
check(res.status_code == 303 and res.headers["location"] == "/x?a=1", "?token GET redirects to URL without the token")
check("microos_token=s3cret" in res.headers.get("set-cookie", ""), "?token sets the cookie")
check(client.get("/x", cookies={"microos_token": "s3cret"}).text == "ok", "cookie accepted")

# ---- access log redaction ----
record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', ("1.2.3.4", "GET", "/l/abc?token=s3cret&x=1", "1.1", 200), None)
RedactToken().filter(record)
check("s3cret" not in record.getMessage() and "token=***" in record.getMessage(), "token redacted from access log")

print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
