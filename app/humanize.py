"""Human-like input: natural mouse motion, dwell, and typing rhythm.

The point is NOT speed -- a fast, teleporting, randomly-clicking cursor is a
classic bot signal. Humans are slow and imperfect: curved paths with
acceleration, a slight overshoot and correction, a pause before clicking, and
uneven typing. This produces that, applied to the /act API with humanize=true.

The path math is pure and seedable, so it can be tested without a browser.
"""

from __future__ import annotations

import asyncio
import math
import random


def _ease(t: float) -> float:
    """ease-in-out: slow start, fast middle, slow end (human acceleration)."""
    return 3 * t * t - 2 * t * t * t


def bezier_path(
    start: tuple[float, float],
    end: tuple[float, float],
    steps: int | None = None,
    rng: random.Random | None = None,
) -> list[tuple[float, float]]:
    """A cubic Bézier from start to end with randomized control points (a gentle
    arc, not a straight line) and eased sampling. Ends exactly at `end`."""
    rng = rng or random
    sx, sy = start
    ex, ey = end
    dist = math.hypot(ex - sx, ey - sy)
    if steps is None:
        steps = max(8, min(40, int(dist / 12)))
    # Control points offset perpendicular to the line -> a natural curve.
    mx, my = (sx + ex) / 2, (sy + ey) / 2
    nx, ny = -(ey - sy), (ex - sx)
    nlen = math.hypot(nx, ny) or 1.0
    bow = rng.uniform(-0.22, 0.22) * dist
    c1 = (sx + (mx - sx) * 0.5 + nx / nlen * bow * 0.5, sy + (my - sy) * 0.5 + ny / nlen * bow * 0.5)
    c2 = (ex + (mx - ex) * 0.5 + nx / nlen * bow, ey + (my - ey) * 0.5 + ny / nlen * bow)

    pts: list[tuple[float, float]] = []
    for i in range(1, steps + 1):
        t = _ease(i / steps)
        u = 1 - t
        x = u**3 * sx + 3 * u**2 * t * c1[0] + 3 * u * t**2 * c2[0] + t**3 * ex
        y = u**3 * sy + 3 * u**2 * t * c1[1] + 3 * u * t**2 * c2[1] + t**3 * ey
        pts.append((x, y))
    # Slight overshoot then settle, on longer moves.
    if dist > 120:
        ox = ex + (ex - sx) / dist * rng.uniform(2, 8)
        oy = ey + (ey - sy) / dist * rng.uniform(2, 8)
        pts.insert(len(pts) - 1, (ox, oy))
    pts[-1] = (ex, ey)
    return pts


async def human_move(page, x: float, y: float, start: tuple[float, float] | None = None) -> None:
    path = bezier_path(start or (x - 40, y - 30), (x, y))
    for px, py in path:
        await page.mouse.move(px, py)
        await asyncio.sleep(random.uniform(0.006, 0.02))


async def human_click(page, x: float, y: float, start: tuple[float, float] | None = None) -> None:
    await human_move(page, x, y, start)
    await asyncio.sleep(random.uniform(0.05, 0.18))  # dwell before pressing
    await page.mouse.down()
    await asyncio.sleep(random.uniform(0.03, 0.09))   # press duration
    await page.mouse.up()
    await asyncio.sleep(random.uniform(0.08, 0.25))   # settle after


async def human_type(page, text: str) -> None:
    for ch in text:
        await page.keyboard.type(ch)
        delay = random.uniform(0.04, 0.14)
        if ch == " " or random.random() < 0.06:
            delay += random.uniform(0.08, 0.3)  # word gaps / brief thinking pauses
        await asyncio.sleep(delay)


async def human_scroll(page, dy: int) -> None:
    remaining = dy
    step = 120 if dy > 0 else -120
    while abs(remaining) > 0:
        this = step if abs(remaining) > abs(step) else remaining
        await page.mouse.wheel(0, this)
        remaining -= this
        await asyncio.sleep(random.uniform(0.05, 0.16))
