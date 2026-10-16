"""Fast tier: HTTP + parse, no browser.

On a 112-URL sample ~57% of pages were usable this way. Those page actions must
never touch the scarce Chromium workers -- that is what lets many spawns fit on
a small machine. Pages that need JavaScript are classified NEEDS_BROWSER and
routed to the browser pool instead.
"""

from __future__ import annotations

import os
import re
from urllib.parse import urljoin

import httpx
from selectolax.lexbor import LexborHTMLParser

import cache
from netguard import BlockedTarget, assert_public_url, guard_enabled

MAX_REDIRECTS = 5
MAX_BODY_BYTES = int(os.getenv("MICROOS_READ_MAX_BYTES", str(5 * 1024 * 1024)))

# A complete, honest header set. On the 112-URL sample, 6 sites refused a
# minimal client but served this one -- free compatibility, no deception.
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    # Only what httpx decodes without an extra lib; advertising br would
    # yield undecodable bytes on brotli servers (e.g. example.com).
    "Accept-Encoding": "gzip, deflate",
    "Upgrade-Insecure-Requests": "1",
}

CHALLENGE_MARKERS = [
    "just a moment",
    "enable javascript and cookies to continue",
    "checking your browser before accessing",
    "verify you are human",
    "attention required! | cloudflare",
    "pardon our interruption",
]

SPA_ROOT_RE = re.compile(
    r'<div[^>]+id=["\'](root|app|__next|__nuxt)["\'][^>]*>\s*</div>', re.I
)


def _project(html: str, url: str) -> dict:
    """Same shape semantic.snapshot() returns, so callers cannot tell which
    engine served them."""
    tree = LexborHTMLParser(html)
    title = tree.css_first("title")
    title = title.text(strip=True) if title else ""
    script_bytes = sum(len(n.html or "") for n in tree.css("script"))

    for tag in ("script", "style", "template", "svg", "noscript"):
        for n in tree.css(tag):
            n.decompose()

    elements, i = [], 0
    for node in tree.css(
        "a[href], button, input, select, textarea, [role=button], [role=link]"
    ):
        tag = node.tag
        attrs = node.attributes
        ty = (attrs.get("type") or "").lower()
        if tag == "input" and ty == "hidden":
            continue
        label = (
            attrs.get("aria-label")
            or attrs.get("placeholder")
            or node.text(strip=True)
            or attrs.get("value")
            or attrs.get("name")
            or ""
        ).strip()[:120]
        href = (attrs.get("href") or "").strip()
        if not label and not href:
            continue
        role = (
            attrs.get("role")
            or ("link" if tag == "a" else "button" if tag == "button" else "input")
        )
        if tag == "input" and ty in ("submit", "button"):
            role = "button"
        i += 1
        elements.append(
            {
                "i": i,
                "role": role,
                "label": label,
                "type": ty,
                "href": href,
                "id": attrs.get("id") or "",
                "name": attrs.get("name") or "",
                "form": "",
                "x": 0,
                "y": 0,
                "inView": True,
            }
        )
        if i >= 300:
            break

    body = tree.body
    text = re.sub(r"\s+", " ", body.text(separator=" ", strip=True) if body else "")
    return {
        "url": url,
        "title": title,
        "text": text[:12000],
        "textLen": len(text),
        "elements": elements,
        "truncated": i >= 300,
        "_script_bytes": script_bytes,
        "_spa_root": bool(SPA_ROOT_RE.search(html[:400000])),
    }


def classify(snap: dict, status: int, html: str) -> str:
    """T0_USABLE | NEEDS_BROWSER | BLOCKED -- the runtime router's verdict."""
    low = html[:20000].lower()
    if any(m in low for m in CHALLENGE_MARKERS) or (
        status in (401, 403, 429) and len(html) < 4000
    ):
        return "BLOCKED"
    if status >= 400:
        return "BLOCKED"

    interactive = len(snap["elements"])
    if snap["textLen"] >= 800 or interactive >= 8:
        return "T0_USABLE"
    if snap["textLen"] >= 200 and interactive >= 3:
        return "T0_USABLE"
    return "NEEDS_BROWSER"


async def fetch(
    url: str,
    cookies: dict | None = None,
    timeout: float = 15.0,
    transport: httpx.AsyncBaseTransport | None = None,
    resolve=None,
    with_html: bool = False,
    use_cache: bool = True,
) -> dict:
    """Try the cheap path. Returns {verdict, snapshot, status, ms, bytes}.

    Redirects are followed by hand so every hop passes the public-internet
    guard -- httpx's automatic following would let a public URL bounce the
    request into the private network. `transport` / `resolve` are test seams.

    Public (cookieless) fetches are served from and stored in a process-wide
    content cache, so many spawns reading the same page pay for it once.
    """
    import time

    t0 = time.perf_counter()
    # Cookie'd fetches are personalized -- never shared through the cache.
    cacheable = use_cache and not cookies and transport is None
    if cacheable:
        hit = cache.get(url)
        if hit is not None and (not with_html or "html" in hit):
            hit["ms"] = 0
            return hit
    guard = guard_enabled()
    guard_kwargs = {"resolve": resolve} if resolve else {}
    current = url
    async with httpx.AsyncClient(
        follow_redirects=False, timeout=timeout, headers=HEADERS, cookies=cookies or {}, transport=transport
    ) as c:
        try:
            for _hop in range(MAX_REDIRECTS + 1):
                if guard:
                    await assert_public_url(current, **guard_kwargs)
                async with c.stream("GET", current) as r:
                    location = r.headers.get("location")
                    if r.is_redirect and location:
                        current = urljoin(str(r.url), location)
                        continue
                    # Read at most MAX_BODY_BYTES: a huge or endless response
                    # must not be able to exhaust the worker's memory.
                    body = bytearray()
                    async for chunk in r.aiter_bytes():
                        body.extend(chunk)
                        if len(body) >= MAX_BODY_BYTES:
                            del body[MAX_BODY_BYTES:]
                            break
                    content = bytes(body)
                    encoding = r.encoding or "utf-8"
                break
            else:
                return {"verdict": "BLOCKED", "error": "Too many redirects", "ms": int((time.perf_counter() - t0) * 1000)}
        except BlockedTarget as e:
            return {
                "verdict": "BLOCKED",
                "blocked": True,
                "error": str(e),
                "url": current,
                "ms": int((time.perf_counter() - t0) * 1000),
            }
        except Exception as e:  # noqa: BLE001
            return {
                "verdict": "NEEDS_BROWSER",
                "error": f"{type(e).__name__}: {e}"[:200],
                "ms": int((time.perf_counter() - t0) * 1000),
            }

    html = content.decode(encoding, errors="replace")
    snap = _project(html, str(r.url))
    out = {
        "verdict": classify(snap, r.status_code, html),
        "snapshot": snap,
        "status": r.status_code,
        "bytes": len(content),
        "truncated": len(content) >= MAX_BODY_BYTES,
        "ms": int((time.perf_counter() - t0) * 1000),
    }
    if with_html:
        out["html"] = html
    if cacheable:
        cache.put(url, out)
    return out
