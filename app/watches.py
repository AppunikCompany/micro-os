"""Change monitoring: re-fetch a URL on a schedule, diff it, fire a webhook.

A watch is a cheap standing job -- it rides the fast tier (httpx + extract), so
polling a page costs ~20 ms and no browser lease. When the extracted text
changes, the watch records a short diff and POSTs it to the caller's webhook.

Watches are stored per tenant, like flows and vault entries. The webhook URL is
checked against the same public-internet guard as every other egress, so a watch
can't be turned into an SSRF primitive against the private network.
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import json
import os
import re
import time
import uuid
from pathlib import Path

import httpx

import extract as extractor
import fast_tier
import netguard

from registry import DATA

WATCH_DIR = DATA / "watches"
MIN_INTERVAL = float(os.getenv("MICROOS_WATCH_MIN_INTERVAL", "30"))
_text_cap = 200_000  # don't hold megabytes of page text in a stored watch


def _safe(name: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_.-]+", "_", (name or "").strip())[:80].strip("._")
    return s or "default"


def _tenant_dir(tenant: str) -> Path:
    d = WATCH_DIR / _safe(tenant)
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _path(tenant: str, wid: str) -> Path:
    return _tenant_dir(tenant) / f"{wid}.json"


def _write(tenant: str, w: dict) -> None:
    p = _path(tenant, w["id"])
    p.write_text(json.dumps(w))
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def create(tenant: str, url: str, interval_s: float, webhook: str = "",
           mode: str = "markdown") -> dict:
    wid = uuid.uuid4().hex[:12]
    w = {
        "id": wid,
        "url": url,
        "interval_s": max(MIN_INTERVAL, float(interval_s)),
        "webhook": webhook or "",
        "mode": mode if mode in ("markdown", "text") else "markdown",
        "created": time.time(),
        "last_checked": 0.0,
        "last_changed": None,
        "last_hash": "",
        "last_text": "",
        "checks": 0,
        "changes": 0,
        "status": "pending",
        "error": "",
    }
    _write(tenant, w)
    return public(w)


def public(w: dict) -> dict:
    """The watch without its stored page body (which can be large)."""
    return {k: v for k, v in w.items() if k != "last_text"}


def load(tenant: str, wid: str) -> dict | None:
    p = _path(tenant, _safe(wid))
    if not p.exists():
        return None
    return json.loads(p.read_text())


def listing(tenant: str) -> list[dict]:
    out = []
    for p in sorted(_tenant_dir(tenant).glob("*.json")):
        try:
            out.append(public(json.loads(p.read_text())))
        except Exception:  # noqa: BLE001
            pass
    return out


def delete(tenant: str, wid: str) -> bool:
    p = _path(tenant, _safe(wid))
    if p.exists():
        p.unlink()
        return True
    return False


async def _content(url: str, mode: str) -> tuple[str | None, str]:
    """Fetch and reduce a page to the text we diff on. Returns (text, error)."""
    res = await fast_tier.fetch(url, with_html=True)
    if res.get("blocked"):
        return None, res.get("error", "blocked")
    if res.get("verdict") != "T0_USABLE":
        # A JS-only shell has no stable text to diff; say so rather than diffing noise.
        return None, res.get("error") or "page needs a browser (not watchable on the fast tier)"
    doc = extractor.extract(res.get("html", ""), res.get("snapshot", {}).get("url", url))
    text = (doc.get("markdown") if mode == "markdown" else doc.get("text")) or ""
    return text[:_text_cap], ""


def _diff(old: str, new: str, context: int = 2, max_lines: int = 60) -> dict:
    old_l, new_l = old.splitlines(), new.splitlines()
    added = sum(1 for l in difflib.ndiff(old_l, new_l) if l.startswith("+ "))
    removed = sum(1 for l in difflib.ndiff(old_l, new_l) if l.startswith("- "))
    hunk = list(difflib.unified_diff(old_l, new_l, lineterm="", n=context))[:max_lines]
    return {"added": added, "removed": removed, "patch": "\n".join(hunk)}


async def check(tenant: str, w: dict, *, transport=None) -> dict:
    """Run one check now, update stored state, fire the webhook if it changed."""
    w["checks"] = w.get("checks", 0) + 1
    w["last_checked"] = time.time()
    text, err = await _content(w["url"], w.get("mode", "markdown"))
    if text is None:
        w["status"] = "error"
        w["error"] = err
        _write(tenant, w)
        return {"id": w["id"], "ok": False, "error": err}
    new_hash = hashlib.sha256(text.encode()).hexdigest()
    first = not w.get("last_hash")
    changed = (not first) and new_hash != w["last_hash"]
    diff = _diff(w.get("last_text", ""), text) if changed else None
    w["error"] = ""
    w["status"] = "ok"
    if changed or first:
        w["last_changed"] = w["last_checked"]
    if changed:
        w["changes"] = w.get("changes", 0) + 1
    w["last_hash"] = new_hash
    w["last_text"] = text
    _write(tenant, w)
    delivered = None
    if changed and w.get("webhook"):
        delivered = await _fire(w, diff, transport=transport)
    return {"id": w["id"], "ok": True, "changed": changed, "first_seen": first,
            "diff": diff, "webhook": delivered}


async def _fire(w: dict, diff: dict, *, transport=None) -> dict:
    """POST the change to the watch's webhook, after SSRF-checking the target."""
    hook = w["webhook"]
    try:
        if netguard.guard_enabled():
            await netguard.assert_public_url(hook)
    except netguard.BlockedTarget as e:
        return {"ok": False, "error": f"webhook blocked: {e}"}
    payload = {"watch_id": w["id"], "url": w["url"], "changed": True,
               "at": w["last_checked"], "added": diff["added"],
               "removed": diff["removed"], "patch": diff["patch"]}
    try:
        async with httpx.AsyncClient(timeout=10.0, transport=transport) as c:
            r = await c.post(hook, json=payload)
        return {"ok": r.status_code < 400, "status": r.status_code}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}"[:200]}


class Scheduler:
    """One background loop checks every tenant's due watches. Light enough to
    run inside the control plane; a check is a fast-tier fetch, not a lease."""

    def __init__(self, tick: float = 5.0) -> None:
        self.tick = tick
        self._task: asyncio.Task | None = None
        self._stop = False

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def stop(self) -> None:
        self._stop = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None

    def _due(self) -> list[tuple[str, dict]]:
        now = time.time()
        due = []
        if not WATCH_DIR.exists():
            return due
        for tdir in WATCH_DIR.iterdir():
            if not tdir.is_dir():
                continue
            for p in tdir.glob("*.json"):
                try:
                    w = json.loads(p.read_text())
                except Exception:  # noqa: BLE001
                    continue
                if now - w.get("last_checked", 0) >= w.get("interval_s", MIN_INTERVAL):
                    due.append((tdir.name, w))
        return due

    async def _run(self) -> None:
        while not self._stop:
            for tenant, w in self._due():
                try:
                    await check(tenant, w)
                except Exception as e:  # noqa: BLE001 - one bad watch mustn't kill the loop
                    print(f"[watch] {w.get('id')} check failed: {e}")
            try:
                await asyncio.sleep(self.tick)
            except asyncio.CancelledError:
                break
