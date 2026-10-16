"""Vision fallback: find a target by look when the DOM can't name it.

The semantic snapshot covers most pages, but not all: a `<canvas>` app, a
map, a custom control with no accessible label, an image-only button. When the
agent can't find an element by role/label, it can fall back to vision -- screenshot
the page, ask a vision model "where is the blue Submit button?", and click the
pixel it points at.

The model is pluggable on purpose. MicroOS holds no LLM keys (they live outside,
per deployment), so it doesn't embed a provider: it POSTs the screenshot and the
instruction to a locator endpoint you configure (MICROOS_VISION_URL) and expects
back {found, x, y}. Any model -- hosted or local -- that speaks that contract works.

Locator contract (request JSON):  {instruction, image_b64, viewport:{width,height}}
                     (response JSON): {found: bool, x: int, y: int, confidence?: float}
Coordinates are CSS pixels in the page viewport.
"""

from __future__ import annotations

import base64
import os

import httpx

# Test / in-process seam: set an async fn (image_bytes, instruction, viewport)->dict
# to bypass the HTTP locator.
_locator = None


def set_locator(fn) -> None:
    global _locator
    _locator = fn


def locator_url() -> str:
    return os.getenv("MICROOS_VISION_URL", "").strip()


def enabled() -> bool:
    return _locator is not None or bool(locator_url())


def _validate(data: dict, viewport: dict) -> dict:
    found = bool(data.get("found", True))
    if not found:
        return {"found": False, "error": data.get("error", "target not found in image")}
    try:
        x, y = int(round(float(data["x"]))), int(round(float(data["y"])))
    except (KeyError, TypeError, ValueError):
        return {"found": False, "error": "locator returned no usable x/y"}
    w, h = int(viewport.get("width", 0)), int(viewport.get("height", 0))
    if w and h and not (0 <= x <= w and 0 <= y <= h):
        return {"found": False, "error": f"locator point ({x},{y}) is outside the {w}x{h} viewport"}
    return {"found": True, "x": x, "y": y, "confidence": float(data.get("confidence", 0.0))}


async def locate(image_png: bytes, instruction: str, viewport: dict, *, transport=None) -> dict:
    """Ask the configured locator where `instruction` is in the screenshot.
    Returns {found, x, y, confidence} or {found: False, error}."""
    if not enabled():
        return {"found": False, "error": "vision is not configured (set MICROOS_VISION_URL)"}
    if _locator is not None:
        data = await _locator(image_png, instruction, viewport)
        return _validate(data, viewport)
    payload = {
        "instruction": instruction,
        "image_b64": base64.b64encode(image_png).decode(),
        "viewport": viewport,
    }
    try:
        async with httpx.AsyncClient(timeout=30.0, transport=transport) as c:
            r = await c.post(locator_url(), json=payload)
        if r.status_code >= 400:
            return {"found": False, "error": f"locator HTTP {r.status_code}"}
        return _validate(r.json(), viewport)
    except Exception as e:  # noqa: BLE001
        return {"found": False, "error": f"{type(e).__name__}: {e}"[:200]}
