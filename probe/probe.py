"""MicroOS web-compatibility probe.

Answers one question with numbers instead of argument:

    What fraction of the real web is usable by an agent with HTTP + an HTML
    parser and NO JavaScript engine -- and of the rest, how much is lost to
    JS versus lost to bot defenses?

Every URL is fetched twice:

  micro    minimal headers, HTTP/1.1, non-browser UA. Stands in for MicroOS.
  browser  full browser header set, HTTP/2. The control.

The delta between the two isolates fingerprint/header blocking from genuine
JS dependency. Note: Python's TLS ClientHello is not a browser's, so `micro`
results are a *proxy* for a hand-rolled C stack, not a perfect model of one.
For a stricter read, re-run the micro leg through curl-impersonate.

    python probe/probe.py               # full corpus
    python probe/probe.py --cat spa     # one bucket
    python probe/probe.py --limit 20
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

import httpx
from selectolax.parser import HTMLParser

sys.path.insert(0, str(Path(__file__).parent))
from corpus import CORPUS, flat  # noqa: E402

OUT = Path(__file__).parent.parent / "out"

MICRO_HEADERS = {
    "User-Agent": "MicroOS/0.1",
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Encoding": "gzip",
}

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Sec-Ch-Ua": '"Chromium";v="131", "Not_A Brand";v="24"',
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"macOS"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}

# Interstitials that mean "we think you are a bot", not "here is the page".
CHALLENGE_MARKERS = [
    "just a moment",
    "enable javascript and cookies to continue",
    "checking your browser before accessing",
    "verify you are human",
    "attention required! | cloudflare",
    "access denied",
    "pardon our interruption",
    "unusual traffic from your computer network",
    "please enable js and disable any ad blocker",
    "request unsuccessful. incapsula",
    "ddos protection by",
]

# Server-rendered payloads that a T0 parser can mine even when the DOM is empty.
SSR_DATA_MARKERS = [
    "__NEXT_DATA__",
    "self.__next_f",
    "__NUXT__",
    "__remixContext",
    "__APOLLO_STATE__",
    "__INITIAL_STATE__",
    "window.__data",
    'type="application/ld+json"',
]

# Containers a client-only SPA mounts into.
SPA_ROOT_RE = re.compile(
    r'<div[^>]+id=["\'](root|app|__next|__nuxt|application|main-content)["\'][^>]*>\s*</div>',
    re.I,
)


@dataclass
class Leg:
    """One fetch attempt under one client profile."""

    ok: bool = False
    status: int | None = None
    http_version: str | None = None
    error: str | None = None
    bytes_wire: int = 0
    bytes_html: int = 0
    elapsed_ms: int = 0
    final_url: str | None = None
    challenged: bool = False


@dataclass
class Result:
    category: str
    url: str
    micro: Leg = field(default_factory=Leg)
    browser: Leg = field(default_factory=Leg)

    # DOM metrics, computed from the micro leg (that is the MicroOS view).
    text_chars: int = 0
    links_usable: int = 0
    buttons: int = 0
    inputs: int = 0
    forms: int = 0
    script_bytes: int = 0
    has_spa_root: bool = False
    has_ssr_data: bool = False
    has_noscript_warning: bool = False

    verdict: str = "ERROR"
    reason: str = ""


def _text_and_counts(html: str) -> dict:
    """Extract what an agent could actually act on, JS never having run."""
    tree = HTMLParser(html)
    script_bytes = sum(len(n.html or "") for n in tree.css("script"))

    for tag in ("script", "style", "template", "svg", "noscript"):
        for node in tree.css(tag):
            node.decompose()

    body = tree.body
    text = (body.text(separator=" ", strip=True) if body else "") or ""
    text = re.sub(r"\s+", " ", text)

    links = 0
    for a in tree.css("a[href]"):
        href = (a.attributes.get("href") or "").strip()
        label = a.text(strip=True)
        # A link is only usable if the agent can both name it and follow it.
        if label and href and not href.startswith(("#", "javascript:")):
            links += 1

    inputs = len(
        [
            n
            for n in tree.css("input")
            if (n.attributes.get("type") or "text").lower() != "hidden"
        ]
    )
    buttons = len(tree.css("button")) + len(
        tree.css('input[type=submit], input[type=button], [role=button]')
    )

    return {
        "text_chars": len(text),
        "links_usable": links,
        "buttons": buttons,
        "inputs": inputs + len(tree.css("select")) + len(tree.css("textarea")),
        "forms": len(tree.css("form")),
        "script_bytes": script_bytes,
    }


def _is_challenge(status: int | None, headers, html: str) -> bool:
    if headers is not None and "cf-mitigated" in {k.lower() for k in headers}:
        return True
    low = html[:20000].lower()
    if any(m in low for m in CHALLENGE_MARKERS):
        return True
    # Small body + hard status is a challenge or a hard block, not a page.
    return status in (401, 403, 429) and len(html) < 4000


async def _fetch(client: httpx.AsyncClient, url: str, headers: dict) -> tuple[Leg, str]:
    leg = Leg()
    t0 = time.perf_counter()
    try:
        r = await client.get(url, headers=headers)
        html = r.text if "html" in r.headers.get("content-type", "") or r.text else ""
        leg.ok = True
        leg.status = r.status_code
        leg.http_version = r.http_version
        leg.bytes_wire = int(r.headers.get("content-length") or len(r.content))
        leg.bytes_html = len(r.content)
        leg.final_url = str(r.url)
        leg.challenged = _is_challenge(r.status_code, r.headers, html)
        return leg, html
    except Exception as e:  # noqa: BLE001 - transport failure is a real datum
        leg.error = f"{type(e).__name__}: {e}"[:200]
        return leg, ""
    finally:
        leg.elapsed_ms = int((time.perf_counter() - t0) * 1000)


def _classify(res: Result, html: str) -> None:
    m, b = res.micro, res.browser

    if not m.ok and not b.ok:
        res.verdict, res.reason = "ERROR", m.error or "transport failure"
        return

    micro_blocked = (not m.ok) or m.challenged or (m.status or 0) >= 400
    browser_blocked = (not b.ok) or b.challenged or (b.status or 0) >= 400

    if micro_blocked and browser_blocked:
        res.verdict, res.reason = "BLOCKED_BOTH", f"micro={m.status} browser={b.status}"
        return
    if micro_blocked and not browser_blocked:
        # Same TLS stack, different headers -> this is header/UA fingerprinting,
        # and a hand-rolled stack will fare worse, not better.
        res.verdict = "BLOCKED_FINGERPRINT"
        res.reason = f"micro={m.status} challenged={m.challenged}, browser ok"
        return

    interactive = res.links_usable + res.buttons + res.inputs

    # A page is T0-usable if an agent can either read it or act on it.
    if res.text_chars >= 800 or interactive >= 8:
        res.verdict, res.reason = "T0_USABLE", f"{res.text_chars} chars, {interactive} controls"
        return
    if res.text_chars >= 200 and interactive >= 3:
        res.verdict, res.reason = "T0_USABLE", f"{res.text_chars} chars, {interactive} controls"
        return

    if res.has_ssr_data:
        # Shell in the DOM, but the payload shipped anyway: a T0 data extractor
        # reaches it without executing a line of JavaScript.
        res.verdict = "T0_RECOVERABLE"
        res.reason = "empty DOM but embedded SSR/JSON-LD payload present"
        return

    if res.has_spa_root or res.script_bytes > max(4000, res.text_chars * 4):
        res.verdict = "NEEDS_JS_SHELL"
        res.reason = f"shell: {res.text_chars} chars text vs {res.script_bytes} bytes script"
        return

    res.verdict = "NEEDS_JS_PARTIAL"
    res.reason = f"thin: {res.text_chars} chars, {interactive} controls"


async def probe_one(
    micro_client: httpx.AsyncClient,
    browser_client: httpx.AsyncClient,
    cat: str,
    url: str,
    sem: asyncio.Semaphore,
) -> Result:
    res = Result(category=cat, url=url)
    async with sem:
        res.micro, html = await _fetch(micro_client, url, MICRO_HEADERS)
        res.browser, _ = await _fetch(browser_client, url, BROWSER_HEADERS)

    if html:
        res.__dict__.update(_text_and_counts(html))
        head = html[:400000]
        res.has_ssr_data = any(m in head for m in SSR_DATA_MARKERS)
        res.has_spa_root = bool(SPA_ROOT_RE.search(head))
        res.has_noscript_warning = "<noscript" in head.lower() and (
            "enable javascript" in head.lower() or "requires javascript" in head.lower()
        )

    _classify(res, html)
    print(f"  {res.verdict:<20} {cat:<11} {url[:64]}", flush=True)
    return res


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cat", action="append", help="restrict to category (repeatable)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--timeout", type=float, default=20.0)
    args = ap.parse_args()

    targets = flat()
    if args.cat:
        want = set(args.cat)
        unknown = want - set(CORPUS)
        if unknown:
            sys.exit(f"unknown category: {', '.join(sorted(unknown))}")
        targets = [t for t in targets if t[0] in want]
    if args.limit:
        targets = targets[: args.limit]

    print(f"probing {len(targets)} urls, concurrency {args.concurrency}\n", flush=True)
    sem = asyncio.Semaphore(args.concurrency)
    limits = httpx.Limits(max_connections=args.concurrency * 2)
    common = dict(follow_redirects=True, timeout=args.timeout, limits=limits, verify=True)

    async with (
        httpx.AsyncClient(http2=False, **common) as micro,
        httpx.AsyncClient(http2=True, **common) as browser,
    ):
        results = await asyncio.gather(
            *(probe_one(micro, browser, c, u, sem) for c, u in targets)
        )

    OUT.mkdir(exist_ok=True)
    raw = OUT / "results.jsonl"
    with raw.open("w") as f:
        for r in results:
            f.write(json.dumps(asdict(r)) + "\n")
    print(f"\nwrote {raw}")


if __name__ == "__main__":
    asyncio.run(main())
