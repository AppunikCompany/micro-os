"""MicroOS control plane.

One service, two pools, N spawns:

    200 spawn records (SQLite, ~60 KB RAM each)
        |
        +-- fast tier   httpx + parse      57% of actions, ~20 ms, no lease
        +-- browser pool  ~4 Chromium      the hard 43%, ~2 s, leased
        +-- REPL          namespace only   rehydrated per execution

Bind to 127.0.0.1 and reach it over Tailscale or an SSH tunnel. The REPL is
arbitrary code execution on top of your logged-in browser sessions; it must
never listen on a public interface.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
from collections import OrderedDict
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

sys.path.insert(0, str(Path(__file__).parent))

import agent as agent_mod  # noqa: E402
import auth  # noqa: E402
import cache  # noqa: E402
from mode import WorkerModeMiddleware, worker_mode  # noqa: E402
import extract as extractor  # noqa: E402
import fast_tier  # noqa: E402
import flows  # noqa: E402
import humanize  # noqa: E402
import mesh as mesh_mod  # noqa: E402
import vault  # noqa: E402
import profiles as profiles_mod  # noqa: E402
import py_exec  # noqa: E402
import semantic  # noqa: E402
import takeover as takeover_mod  # noqa: E402
import usage  # noqa: E402
import vision  # noqa: E402
import watches  # noqa: E402
from browser_pool import BrowserPool  # noqa: E402
from cdp_gateway import CdpGateway  # noqa: E402
from read_api import router as read_router  # noqa: E402
from registry import Registry, SharedSpace  # noqa: E402

STATIC = Path(__file__).parent / "static"
MAX_CONTEXTS = int(os.getenv("MICROOS_MAX_CONTEXTS", "4"))
NS_CACHE_SIZE = int(os.getenv("MICROOS_NS_CACHE", "50"))
EXEC_TIMEOUT = float(os.getenv("MICROOS_EXEC_TIMEOUT", "30"))

reg = Registry()
pool = BrowserPool(reg, max_contexts=MAX_CONTEXTS)
gateway = CdpGateway(pool)
shared = SharedSpace(reg)
watcher = watches.Scheduler()
quarantine = profiles_mod.Quarantine()
takeover = takeover_mod.Takeover()
mesh = mesh_mod.Mesh.from_env()

# Last agent-readable snapshot per spawn, so /act can map an element ref to
# its click coordinates without the caller tracking geometry.
_last_snapshot: dict[str, dict] = {}
# Spawns currently recording their ops into a replayable flow.
_recorders: dict[str, flows.Recorder] = {}

# Hot namespaces, LRU-evicted to SQLite. Cold spawns cost nothing in RAM.
_ns_cache: OrderedDict[str, dict] = OrderedDict()


def get_ns(sid: str) -> dict:
    if sid in _ns_cache:
        _ns_cache.move_to_end(sid)
        return _ns_cache[sid]
    row = reg.get(sid)
    ns = py_exec.load_ns(row["namespace"] if row else None)
    _ns_cache[sid] = ns
    while len(_ns_cache) > NS_CACHE_SIZE:
        old_sid, old_ns = _ns_cache.popitem(last=False)
        reg.update(old_sid, namespace=py_exec.dump_ns(old_ns))
    return ns


def save_ns(sid: str) -> None:
    if sid in _ns_cache:
        reg.update(sid, namespace=py_exec.dump_ns(_ns_cache[sid]))


async def _mesh_refresh_loop() -> None:
    """Keep each worker's free-slot count fresh so routing/autoscale see reality."""
    interval = float(os.getenv("MICROOS_MESH_REFRESH_S", "10") or 10)
    while True:
        try:
            await mesh.refresh()
        except Exception as e:  # noqa: BLE001
            print(f"[mesh] refresh failed: {e}")
        try:
            await asyncio.sleep(interval)
        except asyncio.CancelledError:
            break


@asynccontextmanager
async def lifespan(app: FastAPI):
    auth.require_configured()
    if worker_mode():
        print("[microos] MICROOS_MODE=worker: REPL, spawns and dashboard are disabled")
    await pool.start()
    gateway.start()
    mesh_task = None
    if not worker_mode():
        watcher.start()
        if mesh.enabled:
            mesh_task = asyncio.get_running_loop().create_task(_mesh_refresh_loop())
    yield
    if mesh_task:
        mesh_task.cancel()
    await watcher.stop()
    await gateway.stop()
    for sid in list(_ns_cache):
        save_ns(sid)
    await pool.stop()


app = FastAPI(title="MicroOS", lifespan=lifespan)
# Starlette runs the last-added middleware first: token check, then worker-mode filter.
app.add_middleware(WorkerModeMiddleware)
app.add_middleware(auth.TokenMiddleware)
app.mount("/static", StaticFiles(directory=STATIC), name="static")
app.include_router(gateway.router)
app.include_router(read_router)


@app.get("/healthz")
async def healthz() -> JSONResponse:
    """Unauthenticated liveness probe. Reveals nothing but capacity.

    503 while Chromium is down or relaunching, so clients (e.g. a scheduler)
    stop sending visitors to a dead browser instead of seeing free slots."""
    st = pool.stats()
    if not st["healthy"]:
        return JSONResponse({"ok": False, "slots": 0, "used": st["live"], "error": "browser restarting"}, status_code=503)
    return JSONResponse({"ok": True, "slots": st["max"], "used": st["live"]})


def row_json(r) -> dict:
    d = dict(r)
    d.pop("namespace", None)
    d.pop("storage", None)
    d.pop("last_frame", None)
    d["has_frame"] = bool(r["last_frame"])
    return d


# ---- pages ------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return (STATIC / "index.html").read_text()


@app.get("/l/{lease_id}", response_class=HTMLResponse)
async def lease_page(lease_id: str) -> str:
    return (STATIC / "lease.html").read_text()


@app.get("/s/{sid}", response_class=HTMLResponse)
async def spawn_page(sid: str) -> str:
    if not reg.get(sid):
        raise HTTPException(404, "no such spawn")
    return (STATIC / "spawn.html").read_text()


# ---- spawn CRUD -------------------------------------------------------
@app.get("/api/spawns")
async def list_spawns() -> dict:
    live = set(pool.active())
    return {
        "spawns": [{**row_json(r), "live": r["id"] in live} for r in reg.list()],
        "pool": pool.stats(),
    }


@app.post("/api/spawns")
async def create_spawn(req: Request) -> dict:
    body = await req.json() if await req.body() else {}
    count = int(body.get("count", 1))
    tenant = req.scope.get("microos_tenant", "default")
    session = body.get("session")
    # Fork one logged-in identity into every spawn: log in once, fan out.
    state = None
    if session:
        state = vault.load(tenant, str(session))
        if state is None:
            raise HTTPException(404, f"no saved session '{session}'")
    # A coherent identity profile (UA/locale/timezone/fingerprint that agree).
    profile = None
    pid = body.get("profile")
    if pid:
        profile = profiles_mod.get(str(pid))
        if profile is None:
            raise HTTPException(404, f"no such profile '{pid}'")
    if count > 1:
        ids = reg.bulk_create(count, body.get("prefix", "box"))
        for sid in ids:
            if state is not None:
                pool.preload_session(sid, state)
            if profile is not None:
                pool.set_profile(sid, profile)
        return {"ids": ids, "count": len(ids)}
    sid = reg.create(body.get("name", ""))
    if body.get("record"):
        _recorders[sid] = flows.Recorder()
    if state is not None:
        pool.preload_session(sid, state)
    if profile is not None:
        pool.set_profile(sid, profile)
    return {"ids": [sid], "count": 1}


@app.delete("/api/spawns/{sid}")
async def delete_spawn(sid: str) -> dict:
    takeover.discard(sid)
    await pool.release(sid)
    _ns_cache.pop(sid, None)
    reg.delete(sid)
    return {"ok": True}


@app.post("/api/spawns/{sid}/release")
async def release_spawn(sid: str) -> dict:
    await pool.release(sid)
    return {"ok": True}


# ---- human-in-the-loop takeover ---------------------------------------
@app.post("/api/spawns/{sid}/pause")
async def pause_spawn(sid: str, req: Request) -> dict:
    """Hand a spawn to a human (CAPTCHA, OTP, a wall the agent can't pass).

    Pins the lease so the pool won't evict it, optionally pings a webhook with
    the live-view link, and -- when the caller asks to wait -- holds the request
    open until a human resumes, so the agent's call returns only once the step
    is done. The person drives the browser at the returned view_url."""
    if not reg.get(sid):
        raise HTTPException(404, "no such spawn")
    body = await req.json() if await req.body() else {}
    reason = str(body.get("reason", "manual step needed"))
    webhook = str(body.get("webhook", ""))
    view_url = f"/s/{sid}"
    p = takeover.pause(sid, reason, view_url, webhook)
    pool.pin(sid)  # don't evict a spawn a human is about to drive
    reg.update(sid, status="paused")
    reg.log(sid, "pause", f"handed to a human: {reason}")
    delivered = None
    if webhook:
        delivered = await takeover_mod.notify(
            webhook, {"event": "takeover", "sid": sid, "reason": reason, "view_url": view_url})
    if bool(body.get("wait")):
        timeout = float(body.get("timeout", 300))
        resumed = await takeover.wait(sid, timeout)
        return {**p.info(), "resumed": resumed, "webhook": delivered,
                "timed_out": not resumed}
    return {**p.info(), "webhook": delivered}


@app.post("/api/spawns/{sid}/resume")
async def resume_spawn(sid: str, req: Request) -> dict:
    """A human (or a tool on their behalf) signals the manual step is done."""
    body = await req.json() if await req.body() else {}
    p = takeover.resume(sid, str(body.get("note", "")))
    if not p:
        raise HTTPException(409, "spawn is not paused")
    pool.pin(sid, -1)
    reg.update(sid, status="leased")
    reg.log(sid, "resume", f"human resumed{(': ' + p.note) if p.note else ''}")
    return p.info()


@app.get("/api/takeovers")
async def takeovers_list() -> dict:
    """Spawns currently waiting on a human."""
    return {"paused": takeover.listing()}


@app.get("/api/spawns/{sid}/frame.jpg")
async def frame(sid: str) -> Response:
    row = reg.get(sid)
    if not row or not row["last_frame"]:
        raise HTTPException(404, "no frame yet")
    return Response(row["last_frame"], media_type="image/jpeg")


@app.get("/api/spawns/{sid}/events")
async def events(sid: str) -> dict:
    return {"events": [dict(e) for e in reg.events(sid)]}


# ---- navigation: the router that keeps Chromium scarce ----------------
async def route_goto(sid: str, url: str, force_browser: bool = False) -> dict:
    """Fast tier first. Chromium only when the cheap path cannot serve it."""
    if not force_browser and sid not in pool.active():
        res = await fast_tier.fetch(url)
        if res["verdict"] == "T0_USABLE":
            snap = res["snapshot"]
            reg.update(sid, url=snap["url"], title=snap.get("title", ""))
            reg.log(sid, "fast", f"{url} ({res['ms']}ms, no lease)")
            return {"tier": "fast", "ms": res["ms"], "snapshot": snap}
        reg.log(sid, "escalate", f"{url}: {res['verdict']} -> browser")

    lease = await pool.lease(sid)
    pool.pin(sid)
    try:
        await lease.page.goto(url, wait_until="domcontentloaded", timeout=30000)
        snap = await semantic.snapshot_settled(lease.page)
        reg.update(sid, url=snap["url"], title=snap.get("title", ""))
        reg.log(sid, "browser", f"{url} (leased)")
        return {"tier": "browser", "snapshot": snap}
    finally:
        pool.pin(sid, -1)


@app.post("/api/spawns/{sid}/goto")
async def goto(sid: str, req: Request) -> dict:
    if not reg.get(sid):
        raise HTTPException(404, "no such spawn")
    body = await req.json()
    url = body.get("url", "").strip()
    if not url:
        raise HTTPException(400, "url required")
    if not url.startswith(("http://", "https://", "about:")):
        url = "https://" + url
    try:
        res = await route_goto(sid, url, bool(body.get("browser")))
    except Exception as e:  # noqa: BLE001
        reg.log(sid, "error", str(e)[:400])
        raise HTTPException(502, str(e)[:400]) from e
    _last_snapshot[sid] = res["snapshot"]
    if sid in _recorders:
        _recorders[sid].record("goto", url=url, browser=bool(body.get("browser")))
    tenant = req.scope.get("microos_tenant", "default")
    usage.record(tenant, "page_opens")
    if res.get("tier") == "browser":
        usage.record(tenant, "browser_opens")
    res["text"] = semantic.render(res["snapshot"], with_text=False)
    return res


@app.get("/api/spawns/{sid}/semantic")
async def semantic_view(sid: str) -> dict:
    """The agent-readable projection -- MicroOS's format, Chromium's DOM."""
    if sid in pool.active():
        lease = await pool.lease(sid)
        snap = await semantic.snapshot_settled(lease.page)
        _last_snapshot[sid] = snap
        return {"tier": "browser", "text": semantic.render(snap), "snapshot": snap}
    row = reg.get(sid)
    if not row:
        raise HTTPException(404, "no such spawn")
    res = await fast_tier.fetch(row["url"])
    if res["verdict"] != "T0_USABLE":
        raise HTTPException(409, "page needs a browser; open it to lease one")
    return {
        "tier": "fast",
        "text": semantic.render(res["snapshot"]),
        "snapshot": res["snapshot"],
    }




@app.post("/api/spawns/{sid}/extract")
async def extract_page(sid: str, req: Request) -> dict:
    """Readable content of the current page as Markdown/JSON/text.

    Uses the live rendered DOM if this spawn holds a browser, otherwise the
    fast-tier HTML. Body: {"format": "markdown"|"json"|"text"}.
    """
    if not reg.get(sid):
        raise HTTPException(404, "no such spawn")
    body = await req.json() if await req.body() else {}
    fmt = str(body.get("format", "markdown")).lower()
    if sid in pool.active():
        lease = await pool.lease(sid)
        html = await lease.page.content()
        url = lease.page.url
    else:
        row = reg.get(sid)
        res = await fast_tier.fetch(row["url"], with_html=True)
        if res.get("blocked"):
            raise HTTPException(400, res.get("error", "Blocked target"))
        if res.get("verdict") != "T0_USABLE":
            raise HTTPException(409, "page needs a browser; open it with browser=true first")
        html, url = res.get("html", ""), res["snapshot"]["url"]
    doc = extractor.extract(html, url)
    if fmt == "text":
        return {"url": url, "title": doc["title"], "text": doc["text"]}
    if fmt == "json":
        return {"url": url, "title": doc["title"], "byline": doc["byline"],
                "markdown": doc["markdown"], "links": doc["links"],
                "word_count": doc["word_count"], "main_found": doc["main_found"]}
    return {"url": url, "title": doc["title"], "markdown": doc["markdown"]}


async def _apply_action(page, action: str, el: dict | None, text: str, key: str, dy: int, human: bool) -> None:
    """The browser mechanics for one action, given an already-resolved element.
    Shared by /act (element by ref) and flow replay (element by descriptor)."""
    if action in ("click", "fill"):
        if not el:
            raise HTTPException(400, "target element not found on the page")
        if human:
            await humanize.human_click(page, el["x"], el["y"])
        else:
            await page.mouse.click(el["x"], el["y"])
        if action == "fill":
            await (humanize.human_type(page, text) if human else page.keyboard.type(text, delay=10))
    elif action == "type":
        await (humanize.human_type(page, text) if human else page.keyboard.type(text, delay=10))
    elif action == "key":
        await page.keyboard.press(key[:20])
    elif action == "scroll":
        await (humanize.human_scroll(page, dy) if human else page.mouse.wheel(0, dy))
    elif action == "back":
        await page.go_back(timeout=30000)
    elif action == "reload":
        await page.reload(timeout=30000)
    else:
        raise HTTPException(400, f"unknown action {action!r}")


async def _vision_el(page, instruction: str) -> dict:
    """Locate a target by look and return a click-ready element dict.

    Screenshots the page, asks the configured vision locator for the pixel, and
    maps it back to an {x, y} the click path already understands."""
    if not vision.enabled():
        raise HTTPException(409, "vision is not configured; set MICROOS_VISION_URL to use vision fallback")
    vp = page.viewport_size or {"width": 1280, "height": 800}
    shot = await page.screenshot(type="png")
    res = await vision.locate(shot, instruction, vp)
    if not res.get("found"):
        raise HTTPException(422, f"vision couldn't find {instruction!r}: {res.get('error', 'not found')}")
    return {"i": -1, "x": res["x"], "y": res["y"], "role": "vision",
            "label": instruction, "type": "", "id": "", "confidence": res.get("confidence", 0.0)}


@app.post("/api/spawns/{sid}/locate")
async def locate_el(sid: str, req: Request) -> dict:
    """Where is this, by look? Returns pixel coords without clicking."""
    if sid not in pool.active():
        raise HTTPException(409, "no live browser for this spawn; goto a page with browser=true first")
    lease = await pool.lease(sid)
    body = await req.json() if await req.body() else {}
    instruction = str(body.get("instruction") or body.get("vision") or "").strip()
    if not instruction:
        raise HTTPException(400, "give an 'instruction' describing what to find")
    el = await _vision_el(lease.page, instruction)
    return {"found": True, "x": el["x"], "y": el["y"], "confidence": el["confidence"]}


@app.post("/api/spawns/{sid}/act")
async def act(sid: str, req: Request) -> dict:
    """One high-level browser action, then the updated page view back.

    Actions (JSON body):
      {"action":"click","ref":N}                click element [N] from the last read
      {"action":"fill","ref":N,"text":"..."}    click [N] then type text
      {"action":"type","text":"..."}            type into whatever is focused
      {"action":"key","key":"Enter"}            press a key (Enter/Tab/Escape/Arrow*/…)
      {"action":"scroll","dy":600}              scroll the page
      {"action":"back"} | {"action":"reload"}

    Needs a real browser (open the page with browser=true first). Returns the
    fresh semantic view so an agent can act -> see -> act.
    """
    if not reg.get(sid):
        raise HTTPException(404, "no such spawn")
    if sid not in pool.active():
        raise HTTPException(409, "no live browser for this spawn; goto a page with browser=true first")
    lease = await pool.lease(sid)
    pool.pin(sid)
    body = await req.json()
    action = str(body.get("action", "")).lower()
    # Natural, unhurried mouse/keyboard (curved paths, dwell, typing jitter).
    # Not fast/random -- that reads as a bot. See humanize.py.
    human = bool(body.get("humanize"))
    page = lease.page
    text = str(body.get("text", ""))[:2000]
    key = str(body.get("key", "Enter"))
    dy = int(body.get("dy", 600))
    el = None
    vision_instruction = str(body.get("vision", "")).strip()
    if action in ("click", "fill"):
        if vision_instruction and "ref" not in body:
            # No DOM handle -- find the target by look instead.
            el = await _vision_el(page, vision_instruction)
        else:
            ref = int(body.get("ref", -1))
            el = next((e for e in _last_snapshot.get(sid, {}).get("elements", []) if e["i"] == ref), None)
            if not el:
                raise HTTPException(400, f"no element [{ref}] in the last read; read the page again")
    try:
        await _apply_action(page, action, el, text, key, dy, human)
        if sid in _recorders:
            step = {"op": "act", "action": action, "humanize": human}
            if action in ("click", "fill"):
                # A vision click re-locates on replay (robust to layout change);
                # a DOM click records its element descriptor.
                if el.get("role") == "vision":
                    step["vision"] = vision_instruction
                else:
                    step["descriptor"] = flows.descriptor_of(el)
            if action in ("fill", "type"):
                step["text"] = text
            if action == "key":
                step["key"] = key
            if action == "scroll":
                step["dy"] = dy
            _recorders[sid].record(**step)
        await page.wait_for_timeout(400)
        snap = await semantic.snapshot_settled(page)
        _last_snapshot[sid] = snap
        reg.update(sid, url=snap["url"], title=snap.get("title", ""))
        reg.log(sid, "act", f"{action} {body.get('ref', body.get('key', ''))}")
        usage.record(req.scope.get("microos_tenant", "default"), "actions")
        return {"ok": True, "url": snap["url"], "text": semantic.render(snap)}
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        reg.log(sid, "error", f"act {action}: {e}"[:300])
        raise HTTPException(502, str(e)[:300]) from e
    finally:
        pool.pin(sid, -1)


# ---- REPL -------------------------------------------------------------
def repl_bindings(sid: str) -> dict:
    """What a spawn's Python can reach. Rebound every execution."""

    async def _browser():
        lease = await pool.lease(sid)
        return lease.page

    async def _goto(url: str, browser: bool = False):
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        return await route_goto(sid, url, browser)

    async def _read(text: bool = True):
        if sid in pool.active():
            lease = await pool.lease(sid)
            snap = await semantic.snapshot_settled(lease.page)
            return semantic.render(snap, with_text=text)
        row = reg.get(sid)
        res = await fast_tier.fetch(row["url"])
        snap = res.get("snapshot")
        return semantic.render(snap, with_text=text) if snap else res.get("error", "")

    lease = pool._leases.get(sid)
    return {
        "page": lease.page if lease else None,
        "browser": _browser,
        "goto": _goto,
        "read": _read,
        "fetch_fast": fast_tier.fetch,
        "offload": py_exec.offload,
        "shared": shared,
        "spawn": row_json(reg.get(sid)),
    }


@app.post("/api/spawns/{sid}/exec")
async def execute(sid: str, req: Request) -> dict:
    if not reg.get(sid):
        raise HTTPException(404, "no such spawn")
    code = (await req.json()).get("code", "")
    if not code.strip():
        return {"ok": True, "stdout": "", "result": None, "error": ""}

    ns = get_ns(sid)
    ns.update(repl_bindings(sid))
    reg.update(sid, status="running")
    try:
        out = await py_exec.run(code, ns, timeout=EXEC_TIMEOUT)
    finally:
        for k in py_exec.EPHEMERAL:
            ns.pop(k, None)
        save_ns(sid)
        reg.update(sid, status="leased" if sid in pool.active() else "idle")

    reg.log(sid, "exec", code.strip()[:300])
    if out["error"]:
        reg.log(sid, "error", out["error"][-400:])
    return out


# ---- live screen ------------------------------------------------------
@app.websocket("/ws/{sid}/screen")
async def screen(ws: WebSocket, sid: str) -> None:
    """CDP screencast out, input events in. Pins the lease while watched."""
    await ws.accept()
    if not reg.get(sid):
        await ws.close(code=4004)
        return

    try:
        lease = await pool.lease(sid)
    except RuntimeError as e:
        await ws.send_json({"type": "error", "message": str(e)})
        await ws.close()
        return

    pool.pin(sid)
    page, cdp = lease.page, None
    loop = asyncio.get_running_loop()
    frames: asyncio.Queue = asyncio.Queue(maxsize=2)

    def on_frame(params: dict) -> None:
        # Drop frames rather than buffer them: a slow viewer must not become
        # a memory leak on a 2 GB box.
        if frames.full():
            try:
                frames.get_nowait()
            except asyncio.QueueEmpty:
                pass
        frames.put_nowait(params)

    try:
        cdp = await lease.context.new_cdp_session(page)
        cdp.on("Page.screencastFrame", on_frame)
        await cdp.send(
            "Page.startScreencast",
            {"format": "jpeg", "quality": 55, "maxWidth": 1280, "maxHeight": 800},
        )
        await ws.send_json({"type": "hello", "url": page.url, "title": await page.title()})

        async def pump() -> None:
            n = 0
            while True:
                params = await frames.get()
                data = params["data"]
                await ws.send_json({"type": "frame", "data": data})
                try:
                    await cdp.send(
                        "Page.screencastFrameAck", {"sessionId": params["sessionId"]}
                    )
                except Exception:  # noqa: BLE001 - page navigated mid-ack
                    pass
                n += 1
                if n % 20 == 0:  # thumbnail for the grid, cheaply
                    reg.update(sid, last_frame=base64.b64decode(data), url=page.url)

        pumper = loop.create_task(pump())
        try:
            while True:
                msg = json.loads(await ws.receive_text())
                await handle_input(sid, page, msg)
                pool.pin(sid, 0)
        finally:
            pumper.cancel()

    except WebSocketDisconnect:
        pass
    except Exception as e:  # noqa: BLE001
        reg.log(sid, "error", f"screen: {e}"[:400])
    finally:
        pool.pin(sid, -1)
        if cdp:
            try:
                await cdp.send("Page.stopScreencast")
                await cdp.detach()
            except Exception:  # noqa: BLE001
                pass


async def handle_input(sid: str, page, msg: dict) -> None:
    """Inject a viewer's click/key straight into the real page."""
    t = msg.get("type")
    try:
        if t == "click":
            await page.mouse.click(msg["x"], msg["y"], button=msg.get("button", "left"))
        elif t == "move":
            await page.mouse.move(msg["x"], msg["y"])
        elif t == "scroll":
            await page.mouse.move(msg.get("x", 640), msg.get("y", 400))
            await page.mouse.wheel(0, msg.get("dy", 0))
        elif t == "key":
            await page.keyboard.press(msg["key"])
        elif t == "text":
            await page.keyboard.type(msg["text"], delay=12)
        elif t == "goto":
            await page.goto(msg["url"], wait_until="domcontentloaded", timeout=30000)
        elif t == "back":
            await page.go_back()
        elif t == "reload":
            await page.reload()
    except Exception as e:  # noqa: BLE001
        reg.log(sid, "error", f"input {t}: {e}"[:200])


# ---- health -----------------------------------------------------------
@app.post("/api/spawns/{sid}/save-session")
async def save_session(sid: str, req: Request) -> dict:
    """Save this spawn's logged-in session to the vault under a name."""
    if sid not in pool.active():
        raise HTTPException(409, "no live browser for this spawn; open a page and sign in first")
    body = await req.json()
    name = str(body.get("name", "")).strip()
    if not name:
        raise HTTPException(400, "name required")
    state = await pool.export_session(sid)
    lease = pool._leases.get(sid)
    url = lease.page.url if lease else ""
    saved = vault.save(req.scope.get("microos_tenant", "default"), name, state, url)
    reg.log(sid, "vault", f"saved session '{saved['name']}'")
    return saved


@app.get("/api/vault")
async def vault_list(req: Request) -> dict:
    return {"sessions": vault.listing(req.scope.get("microos_tenant", "default"))}


@app.delete("/api/vault/{name}")
async def vault_delete(name: str, req: Request) -> dict:
    ok = vault.delete(req.scope.get("microos_tenant", "default"), name)
    if not ok:
        raise HTTPException(404, "no such saved session")
    return {"ok": True}


@app.get("/api/profiles")
async def profiles_list() -> dict:
    """Coherent identity profiles. Each names the proxy label it should exit
    through (its geo) when a matching proxy is configured, and whether it's
    currently quarantined after being blocked."""
    proxy_stats = gateway.proxies.stats() if getattr(gateway, "proxies", None) else {"proxies": []}
    out = []
    for pid in profiles_mod.ids():
        p = profiles_mod.get(pid)
        out.append({
            "id": pid,
            "geo": p["geo"],
            "ua": p["ua"],
            "locale": p["locale"],
            "timezone": p["timezone"],
            "suggested_proxy_label": profiles_mod.match_proxy_label(p, proxy_stats),
            "available": quarantine.available(pid),
        })
    return {"profiles": out, "quarantine": quarantine.stats()}


@app.post("/api/profiles/{pid}/blocked")
async def profile_blocked(pid: str) -> dict:
    """Report that an identity was blocked, so it's quarantined for a cooldown
    and the next spawn reaches for a fresh one."""
    if profiles_mod.get(pid) is None:
        raise HTTPException(404, "no such profile")
    quarantine.report_blocked(pid)
    return {"ok": True, "quarantine": quarantine.stats()}


@app.get("/api/profiles/pick")
async def profile_pick(geo: str | None = None) -> dict:
    """Pick an available (non-quarantined) identity, preferring a geo."""
    pid = quarantine.pick(geo)
    if pid is None:
        raise HTTPException(409, "all identities are quarantined; try again later")
    return {"id": pid, **{k: v for k, v in profiles_mod.get(pid).items() if k != "id"}}


@app.post("/api/watches")
async def watch_create(req: Request) -> dict:
    """Watch a URL for changes. The scheduler re-fetches it every interval_s,
    diffs the extracted text, and POSTs changes to `webhook` if set."""
    tenant = req.scope.get("microos_tenant", "default")
    body = await req.json() if await req.body() else {}
    url = str(body.get("url", "")).strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(400, "url must be an absolute http(s) URL")
    return watches.create(tenant, url, float(body.get("interval_s", 300)),
                          str(body.get("webhook", "")), str(body.get("mode", "markdown")))


@app.get("/api/watches")
async def watch_list(req: Request) -> dict:
    return {"watches": watches.listing(req.scope.get("microos_tenant", "default"))}


@app.post("/api/watches/{wid}/check")
async def watch_check(wid: str, req: Request) -> dict:
    """Run a watch's check right now (useful for testing a webhook)."""
    tenant = req.scope.get("microos_tenant", "default")
    w = watches.load(tenant, wid)
    if not w:
        raise HTTPException(404, "no such watch")
    return await watches.check(tenant, w)


@app.delete("/api/watches/{wid}")
async def watch_delete(wid: str, req: Request) -> dict:
    if not watches.delete(req.scope.get("microos_tenant", "default"), wid):
        raise HTTPException(404, "no such watch")
    return {"ok": True}


@app.post("/api/vault/{name}/fork")
async def vault_fork(name: str, req: Request) -> dict:
    """Fan a saved login out into N fresh spawns, each starting logged in.

    Log in once, save the session, then fork it: every spawn gets its own copy
    of the storage_state, so they diverge independently from the same identity.
    """
    tenant = req.scope.get("microos_tenant", "default")
    state = vault.load(tenant, name)
    if state is None:
        raise HTTPException(404, "no such saved session")
    body = await req.json() if await req.body() else {}
    count = max(1, min(int(body.get("count", 1)), 200))
    prefix = str(body.get("prefix") or name)
    ids = reg.bulk_create(count, prefix) if count > 1 else [reg.create(prefix)]
    for sid in ids:
        pool.preload_session(sid, state)
    return {"ids": ids, "count": len(ids), "session": vault._safe(name)}


@app.post("/api/spawns/{sid}/save-flow")
async def save_flow(sid: str, req: Request) -> dict:
    """Save this spawn's recorded steps as a replayable flow (spawn must have
    been created with {"record": true})."""
    rec = _recorders.get(sid)
    if rec is None:
        raise HTTPException(409, "this spawn isn't recording; create it with {\"record\": true}")
    name = str((await req.json()).get("name", "")).strip()
    if not name:
        raise HTTPException(400, "name required")
    return flows.save(req.scope.get("microos_tenant", "default"), name, rec.steps)


@app.get("/api/flows")
async def flows_list(req: Request) -> dict:
    return {"flows": flows.listing(req.scope.get("microos_tenant", "default"))}


@app.delete("/api/flows/{name}")
async def flows_delete(name: str, req: Request) -> dict:
    if not flows.delete(req.scope.get("microos_tenant", "default"), name):
        raise HTTPException(404, "no such flow")
    return {"ok": True}


@app.post("/api/flows/{name}/run")
async def flows_run(name: str, req: Request) -> dict:
    """Replay a saved flow on a fresh browser, no LLM in the loop. Click/fill
    steps re-find their element by descriptor, so small page drift is tolerated.
    Returns a per-step trace and the final page view."""
    tenant = req.scope.get("microos_tenant", "default")
    flow = flows.load(tenant, name)
    if not flow:
        raise HTTPException(404, "no such flow")
    body = await req.json() if await req.body() else {}
    sid = reg.create(f"flow:{name}")
    session = body.get("session")
    if session:
        state = vault.load(tenant, str(session))
        if state is not None:
            pool.preload_session(sid, state)
    trace: list[dict] = []
    try:
        for i, step in enumerate(flow["steps"]):
            op = step.get("op")
            try:
                if op == "goto":
                    url = step["url"]
                    # First goto can be overridden by the caller (run the same flow on another URL).
                    if i == 0 and body.get("url"):
                        url = str(body["url"])
                    res = await route_goto(sid, url, bool(step.get("browser")))
                    _last_snapshot[sid] = res["snapshot"]
                    trace.append({"op": "goto", "url": res["snapshot"]["url"], "ok": True})
                elif op == "act":
                    if sid not in pool.active():
                        raise HTTPException(409, "flow acts before opening a browser page")
                    lease = await pool.lease(sid)
                    action = step.get("action", "")
                    el = None
                    if action in ("click", "fill"):
                        if step.get("vision"):
                            # Vision steps re-locate by look each replay.
                            el = await _vision_el(lease.page, str(step["vision"]))
                        else:
                            snap = await semantic.snapshot_settled(lease.page)
                            _last_snapshot[sid] = snap
                            el = flows.resolve(step.get("descriptor", {}), snap.get("elements", []))
                            if not el:
                                trace.append({"op": "act", "action": action, "ok": False,
                                              "error": f"couldn't find {step.get('descriptor', {}).get('label','?')!r} on the page"})
                                continue
                    await _apply_action(lease.page, action, el, str(step.get("text", "")),
                                        str(step.get("key", "Enter")), int(step.get("dy", 600)),
                                        bool(step.get("humanize")))
                    await lease.page.wait_for_timeout(400)
                    trace.append({"op": "act", "action": action, "ok": True})
                else:
                    trace.append({"op": op, "ok": False, "error": "unknown step"})
            except HTTPException as e:
                trace.append({"op": op, "ok": False, "error": e.detail})
                break
        # Final page view.
        final = ""
        if sid in pool.active():
            lease = await pool.lease(sid)
            final = semantic.render(await semantic.snapshot_settled(lease.page))
        return {"flow": name, "steps_run": len(trace),
                "ok": all(t.get("ok") for t in trace), "trace": trace, "page": final}
    finally:
        await pool.release(sid)
        reg.delete(sid)
        _recorders.pop(sid, None)
        _last_snapshot.pop(sid, None)


@app.post("/api/agent/run")
async def agent_run(req: Request) -> dict:
    """Drive the browser toward a goal with the pluggable decider.

    Creates a spawn, then loops observe -> decide -> act until the decider says
    done or the step budget runs out. Needs MICROOS_AGENT_URL (or an embedded
    decider) configured."""
    if not agent_mod.enabled():
        raise HTTPException(409, "no decider configured; set MICROOS_AGENT_URL")
    tenant = req.scope.get("microos_tenant", "default")
    body = await req.json() if await req.body() else {}
    goal = str(body.get("goal", "")).strip()
    if not goal:
        raise HTTPException(400, "give a 'goal'")
    sid = reg.create("agent")
    pid = body.get("profile")
    if pid and profiles_mod.get(str(pid)):
        pool.set_profile(sid, profiles_mod.get(str(pid)))
    if body.get("session"):
        st = vault.load(tenant, str(body["session"]))
        if st is not None:
            pool.preload_session(sid, st)

    async def observe() -> dict:
        if sid in pool.active():
            lease = await pool.lease(sid)
            snap = await semantic.snapshot_settled(lease.page)
            _last_snapshot[sid] = snap
            return {"url": snap["url"], "observation": semantic.render(snap)}
        row = reg.get(sid)
        url = row["url"] if row else ""
        if url:
            res = await fast_tier.fetch(url)
            snap = res.get("snapshot")
            if snap:
                return {"url": snap.get("url", url), "observation": semantic.render(snap)}
        return {"url": url, "observation": "(no page open yet -- goto a url first)"}

    async def execute(action: dict) -> dict:
        op = str(action.get("op", "")).lower()
        try:
            if op == "goto":
                res = await route_goto(sid, str(action["url"]), bool(action.get("browser", True)))
                _last_snapshot[sid] = res["snapshot"]
                return {"ok": True, "summary": f"opened {res['snapshot']['url']}"}
            if op == "act":
                if sid not in pool.active():
                    return {"ok": False, "summary": "no browser open yet; goto a url first"}
                lease = await pool.lease(sid)
                name = str(action.get("action", ""))
                el = None
                if name in ("click", "fill"):
                    if action.get("vision"):
                        el = await _vision_el(lease.page, str(action["vision"]))
                    else:
                        ref = int(action.get("ref", -1))
                        el = next((e for e in _last_snapshot.get(sid, {}).get("elements", []) if e["i"] == ref), None)
                        if not el:
                            return {"ok": False, "summary": f"no element [{ref}] on the page; read again"}
                await _apply_action(lease.page, name, el, str(action.get("text", "")),
                                    str(action.get("key", "Enter")), int(action.get("dy", 600)),
                                    bool(action.get("humanize")))
                await lease.page.wait_for_timeout(300)
                return {"ok": True, "summary": f"did {name} {action.get('vision') or action.get('ref') or action.get('key') or ''}".strip()}
            return {"ok": False, "summary": f"unknown op {op!r}"}
        except HTTPException as e:
            return {"ok": False, "summary": str(e.detail)}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "summary": f"{type(e).__name__}: {e}"[:200]}

    try:
        if body.get("url"):
            await route_goto(sid, str(body["url"]), True)
        result = await agent_mod.run(goal, observe=observe, execute=execute,
                                     max_steps=int(body.get("max_steps", 12)))
        final = ""
        if sid in pool.active():
            lease = await pool.lease(sid)
            final = semantic.render(await semantic.snapshot_settled(lease.page))
        reg.log(sid, "agent", f"goal {goal!r} -> done={result['done']} steps={result['steps']}")
        usage.record(tenant, "agent_runs")
        usage.record(tenant, "agent_steps", int(result.get("steps", 0)))
        return {"sid": sid, "goal": goal, **result, "page": final}
    finally:
        await pool.release(sid)
        reg.delete(sid)
        _last_snapshot.pop(sid, None)


@app.get("/api/usage")
async def usage_view(req: Request, month: str | None = None, all: bool = False) -> dict:
    """Metered usage and an estimated cost. By default the caller's own tenant;
    all=true returns every tenant with totals (operator view)."""
    if all:
        return usage.all_summary(month)
    return usage.summary(req.scope.get("microos_tenant", "default"), month)


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard() -> str:
    return (STATIC / "dashboard.html").read_text()


@app.get("/api/mesh")
async def mesh_stats() -> dict:
    """Worker mesh view: per-node free slots and overall utilization."""
    return mesh.stats()


@app.get("/api/mesh/pick")
async def mesh_pick() -> dict:
    """Route the next lease to the least-loaded healthy worker.

    Returns the worker's base URL to connect to directly (the coordinator routes,
    it does not proxy browser traffic). 503 when the whole mesh is saturated."""
    if not mesh.enabled:
        raise HTTPException(409, "no mesh configured; set MICROOS_URLS")
    w = mesh.pick()
    if not w:
        raise HTTPException(503, "all workers are saturated")
    return {"url": w.url, "free": w.free, "slots": w.slots, "used": w.used}


@app.post("/api/mesh/autoscale")
async def mesh_autoscale() -> dict:
    """Run one autoscale decision now via the configured provisioner."""
    if not mesh.enabled:
        raise HTTPException(409, "no mesh configured; set MICROOS_URLS")
    await mesh.refresh()
    return await mesh.autoscale()


@app.get("/api/stats")
async def stats() -> JSONResponse:
    rss = None
    try:
        import resource

        ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # Linux reports KB, macOS bytes.
        rss = ru // 1024 if sys.platform == "linux" else ru // (1024 * 1024)
    except Exception:  # noqa: BLE001
        pass
    return JSONResponse(
        {
            "spawns": len(reg.list()),
            "pool": pool.stats(),
            "ns_cached": len(_ns_cache),
            "cdp_leases": len(gateway.leases),
            "cache": cache.stats(),
            "mesh": mesh.capacity() if mesh.enabled else {"enabled": False},
            "service_rss_mb": rss,
        }
    )


@app.post("/api/cache/clear")
async def cache_clear() -> dict:
    """Drop the shared content cache (e.g. to force-refresh after a known change)."""
    cache.clear()
    return {"ok": True, "cache": cache.stats()}
