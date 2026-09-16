"""Turn probe results into the numbers that decide the architecture."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path

OUT = Path(__file__).parent.parent / "out"

LOGIN_RE = re.compile(r"/(login|signin|sign_in|sign-in|auth|sso|oauth|account/login)", re.I)

ORDER = [
    "T0_USABLE",
    "T0_LOGIN_WALL",
    "T0_RECOVERABLE",
    "NEEDS_JS_PARTIAL",
    "NEEDS_JS_SHELL",
    "BLOCKED_FINGERPRINT",
    "BLOCKED_BOTH",
    "ERROR",
]


def main() -> None:
    rows = [json.loads(l) for l in (OUT / "results.jsonl").read_text().splitlines() if l]
    n = len(rows)

    # A page that answered only because it bounced us to a login form is not
    # the app. Split it out so the headline number is not flattering itself.
    for r in rows:
        fin = r["micro"].get("final_url") or ""
        if r["verdict"].startswith("T0") and fin != r["url"] and LOGIN_RE.search(fin):
            r["verdict"] = "T0_LOGIN_WALL"

    total = Counter(r["verdict"] for r in rows)
    by_cat: dict[str, Counter] = defaultdict(Counter)
    for r in rows:
        by_cat[r["category"]][r["verdict"]] += 1

    lines: list[str] = []
    add = lines.append

    add(f"# MicroOS web-compatibility probe\n\n{n} URLs.\n")

    add("## Headline\n")
    t0 = total["T0_USABLE"]
    t0r = t0 + total["T0_RECOVERABLE"]
    js = total["NEEDS_JS_SHELL"] + total["NEEDS_JS_PARTIAL"]
    blocked = total["BLOCKED_FINGERPRINT"] + total["BLOCKED_BOTH"]
    pct = lambda k: f"{100 * k / n:5.1f}%"  # noqa: E731
    add(f"- **No-JS usable today: {pct(t0)}** ({t0}/{n})")
    add(f"- **With an SSR/JSON-LD extractor: {pct(t0r)}** ({t0r}/{n}) <- cheap win, no JS engine")
    add(f"- Needs a JS engine: {pct(js)} ({js}/{n})")
    add(f"- Lost to bot defenses: {pct(blocked)} ({blocked}/{n}) <- a JS engine does NOT fix these")
    add(f"- Transport errors: {pct(total['ERROR'])} ({total['ERROR']}/{n})")
    lw = total["T0_LOGIN_WALL"]
    add(
        f"- Bounced to a login wall that *does* render at T0: {pct(lw)} ({lw}/{n}). "
        "The agent sees a usable form; the app behind it is untested until auth works.\n"
    )

    add("## Verdicts\n")
    add("| verdict | n | share |")
    add("|---|---:|---:|")
    for v in ORDER:
        if total[v]:
            add(f"| {v} | {total[v]} | {pct(total[v])} |")
    add("")

    add("## By category\n")
    cats = sorted(by_cat)
    hdr = ["category", "n", "T0", "T0+SSR", "needs JS", "blocked"]
    add("| " + " | ".join(hdr) + " |")
    add("|---" * len(hdr) + "|")
    for c in cats:
        cc, cn = by_cat[c], sum(by_cat[c].values())
        a = cc["T0_USABLE"]
        b = a + cc["T0_RECOVERABLE"]
        j = cc["NEEDS_JS_SHELL"] + cc["NEEDS_JS_PARTIAL"]
        bl = cc["BLOCKED_FINGERPRINT"] + cc["BLOCKED_BOTH"]
        add(f"| {c} | {cn} | {100*a/cn:.0f}% | {100*b/cn:.0f}% | {100*j/cn:.0f}% | {100*bl/cn:.0f}% |")
    add("")

    add("## Bot defenses: fingerprint vs hard block\n")
    fp = [r for r in rows if r["verdict"] == "BLOCKED_FINGERPRINT"]
    add(
        f"{len(fp)} URL(s) blocked the minimal client but served the browser-headed one. "
        "Header/UA mimicry recovers these; TLS-level (JA3/JA4) fingerprinting will not, "
        "and a hand-rolled C stack starts from a worse signature than Python's.\n"
    )
    for r in fp[:15]:
        add(f"- `{r['url']}` -- {r['reason']}")
    add("")

    add("## Payload budget (T0-usable pages)\n")
    ok = [r for r in rows if r["verdict"].startswith("T0") and r["micro"]["bytes_html"]]
    if ok:
        sizes = sorted(r["micro"]["bytes_html"] for r in ok)
        q = lambda p: sizes[min(len(sizes) - 1, int(len(sizes) * p))] // 1024  # noqa: E731
        add(f"- HTML bytes: p50 {q(.5)} KB, p90 {q(.9)} KB, max {sizes[-1]//1024} KB")
        add(
            "- Your parser must hold the largest of these plus its DOM. "
            f"At a ~6x DOM-to-source ratio, p90 implies ~{q(.9)*6//1024 or 1} MB of DOM arena.\n"
        )

    add("## Worst offenders needing JS\n")
    for r in rows:
        if r["verdict"] == "NEEDS_JS_SHELL":
            add(f"- `{r['url']}` -- {r['reason']}")
    add("")

    rpt = OUT / "REPORT.md"
    rpt.write_text("\n".join(lines))
    print("\n".join(lines))
    print(f"\nwrote {rpt}")


if __name__ == "__main__":
    main()
