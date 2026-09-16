"""POST /api/read -- a browserless page read, for "reader" visitors.

Reader visitors in Lemora AI Visitors follow links and read pages without a
browser: ~20-50 MB instead of ~450 MB per visitor. This endpoint is the fast
tier behind them. It never pretends: pages that only render with JavaScript
come back as verdict NEEDS_BROWSER with no content, and the reader stops.

Token-gated like the CDP gateway; disabled when MICROOS_TOKEN is unset.
"""

from __future__ import annotations

from urllib.parse import urljoin

from fastapi import APIRouter, HTTPException, Request

import auth
import fast_tier

router = APIRouter()


@router.post("/api/read")
async def read(req: Request) -> dict:
    if not auth.token_enabled():
        raise HTTPException(503, "Read API disabled: set MICROOS_TOKEN")
    body = await req.json() if await req.body() else {}
    url = str(body.get("url", "")).strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(400, "url must be an absolute http(s) URL")
    max_chars = max(500, min(int(body.get("max_chars", 8000)), 20000))

    res = await fast_tier.fetch(url)
    if res.get("blocked"):
        raise HTTPException(400, res.get("error", "Blocked target"))

    snap = res.get("snapshot") or {}
    final_url = snap.get("url") or url
    links = []
    for el in snap.get("elements", []):
        if el.get("role") != "link" or not el.get("href"):
            continue
        href = el["href"]
        if href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        links.append({"i": len(links) + 1, "label": el.get("label", "")[:120], "href": urljoin(final_url, href)})
        if len(links) >= 150:
            break

    usable = res.get("verdict") == "T0_USABLE"
    return {
        "verdict": res.get("verdict"),
        "status": res.get("status"),
        "url": final_url,
        "title": snap.get("title", "") if usable else "",
        # Only hand back content we actually saw; a JS shell's "text" is noise.
        "text": (snap.get("text", "") or "")[:max_chars] if usable else "",
        "textLen": snap.get("textLen", 0),
        "links": links if usable else [],
        "error": res.get("error"),
        "ms": res.get("ms"),
    }
