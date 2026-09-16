# MicroOS V1 — architecture, decided by measurement

Every decision below is downstream of `out/REPORT.md`. Re-run the probe and
re-read this doc when the numbers move.

## What the probe found (112 URLs, real fetches)

| outcome | share |
|---|---:|
| Usable with **no JavaScript at all** | **57.1%** |
| Renders a usable login form, app behind it untested | 4.5% |
| Needs a JS engine | 14.3% |
| **Lost to bot defenses** | **23.2%** |
| Transport error | 0.9% |

Three findings change the plan.

**1. Bot defenses cost more than JavaScript does — 23.2% vs 14.3%.**
A JS engine buys back at most 14 points. Nothing in the local-browser plan
buys back the 23. This inverts the original priority order.

**2. Compatibility is category-shaped, not average-shaped.**

| category | T0 usable | needs JS | blocked |
|---|---:|---:|---:|
| reference | 100% | 0% | 0% |
| search | 70% | 10% | 10% |
| devinfra | 70% | 10% | 20% |
| news | 67% | 7% | 27% |
| gov | 60% | 0% | 40% |
| defended | 50% | 10% | 40% |
| ecommerce | 40% | 10% | 50% |
| forum | 40% | 20% | 40% |
| saas_login | 33% | 42% | 17% |
| spa | 20% | 40% | 0% |

There is no single "how much of the web works" number. There is a research
agent (reference + search + devinfra + news, ~70% usable at T0, viable today)
and a transactional agent (ecommerce + saas + spa, ~30%, not viable without
both JS and defense parity). **Pick the first one for V1.**

**3. The 10 MB budget is not the binding constraint.** A T0 engine costs
~1.7 MB (below). The real ceilings are the compat number above and RAM: p90
HTML is 1.1 MB and max is 2.0 MB, which at a ~6x DOM-to-source ratio implies
a ~6 MB DOM arena — a hard problem against a 16–32 MB RAM target, and
unrelated to binary size.

## Decision 1 — a static binary, not an OS, for V1

Nothing in the value proposition needs ring 0. Drivers, scheduler, VFS, and a
network stack serve none of the numbers above. Build a single static Linux
binary; measure RSS and cold start; wrap it in an initramfs or unikernel only
when a specific density or boot-time target demands it. The name survives.

## Decision 2 — ship T0 only; the JS gate stays closed

| tier | scope | corpus gain | verdict |
|---|---|---:|---|
| **T0** | HTTP + HTML + DOM + forms + cookies | 57.1% | **build** |
| T0+SSR | mine `__NEXT_DATA__` / JSON-LD from shells | **+0.9%** | **cut** |
| T1 | QuickJS + DOM, no network | ~+4% (est.) | defer |
| T2 | + `fetch`/XHR | ~+10% (est.) | gate: see below |
| T3 | timers, rAF, observers | long tail | out of scope |

The SSR extractor is cut on evidence: it recovered exactly one URL out of 112.
That is the measurement paying for itself.

**JS gate:** build T2 only when the target-category T0 number falls below 60%
*and* the T2 estimate clears 75%. Re-run `probe/probe.py --cat <your cats>`
against your own corpus to evaluate this; do not decide it from intuition.

## Decision 3 — the 23% is out of scope, deliberately

6 of the 26 blocked URLs (5.4% of the corpus) refused a minimal client but
served a browser-headed one — recoverable by sending a complete, honest header
set, which V1 should do regardless. The other 20 blocked both profiles.

A hand-rolled TLS stack has a non-browser ClientHello signature and will fare
worse than Python did here, so treat 23% as a floor, not a ceiling. The
sustainable path for those origins is their official APIs (the corpus already
shows `api.github.com` and `registry.npmjs.org` working at T0), honoring
`robots.txt`, and accepting that some sites do not want non-browser clients.
Design the agent protocol so an API adapter can serve a URL in place of a
fetch — that, not evasion, is the answer to this 23%.

## Component budget (T0)

| component | est. size | note |
|---|---:|---|
| TLS (mbedTLS/BearSSL) | 200 KB | |
| CA bundle | 200 KB | |
| HTTP/1.1 + gzip + brotli | 200 KB | brotli static dict is 120 KB of it |
| HTML tokenizer + tree builder | 200 KB | spec-compliant, streaming |
| Unicode tables | 400 KB | Latin + segmentation; CJK is a separate decision |
| CSS visibility subset | 80 KB | `display:none`, `hidden`, `aria-hidden` only |
| DOM + arena + agent protocol | 300 KB | |
| Text UI + one bitmap font | 120 KB | Latin only |
| **total** | **~1.7 MB** | leaves QuickJS (~1 MB) affordable later |

## The RAM problem is the real engineering work

A 2 MB page cannot be parsed into a naive DOM inside a 32 MB budget with room
to spare. V1 must:

- **Stream-parse and discard.** Tokenize incrementally; never hold the full
  source and the full tree at once.
- **Keep a projection, not a DOM.** Retain only what the agent protocol emits:
  interactive elements, their labels, their targets, and block text. Drop
  presentational subtrees at tokenize time.
- **Arena-allocate, free per navigation.** No general GC, no per-node malloc.
- **Cap and truncate explicitly.** A hard node ceiling with an honest
  `truncated: true` in the output beats an OOM.

Budget: 8 MB arena, 4 MB parse buffer, 20 MB RSS ceiling. Make RSS a CI gate.

## Agent protocol

Keep the format from the plan — it is right, and it is the product surface.
Add the fields that turn out to matter for correctness:

```
> OPEN https://github.com/login

url: https://github.com/login
title: Sign in to GitHub
truncated: false

[1] input  "Username or email address"  #login_field
[2] input  "Password" (password)        #password
[3] button "Sign in"                    form=login
[4] link   "Forgot password?"           -> /password_reset

> TYPE 1 "octocat"
> CLICK 3
```

Stable ids across re-renders, an explicit `truncated` flag, and form grouping
are not polish — without them the agent silently acts on the wrong element.

## Milestones, each with a numeric gate

1. **Probe** — done. Gate: T0 ≥ 50% on your target categories. *Passed at 57%.*
2. **Fetch + parse in C.** Gate: reproduces the probe's classification on the
   same 112 URLs within ±3 points. This is the correctness test for the parser.
3. **Agent protocol + task eval.** Define 30 real tasks over the T0-usable set.
   Gate: ≥ 70% completion. Task completion, not page rendering, is the product.
4. **RSS + cold start.** Gate: < 20 MB RSS on the p90 page, < 100 ms cold start.
5. **JS gate review.** Re-run the probe. Decide T2 on the numbers, not the vibe.

Only after 4 does packaging as an OS image become a question worth asking.

---

# Pass 1 — built, and what measuring it changed

Built: spawn registry, fast tier + router, Chromium pool with lease/evict,
CDP screencast with input injection, per-spawn Python REPL, dashboard, Docker.
Measured on macOS (Apple Silicon), which **over-reports** Chromium memory
because `ps` RSS double-counts shared pages across renderer processes. Re-run
`bench.py` on the Linux target before trusting any absolute number here.

## Two estimates were wrong

**Per-context RAM is not a constant.** I budgeted a flat 250 MB. Measured:

| page | per context | note |
|---|---:|---|
| `example.com` | **+94 MB** | dead consistent across 4 contexts |
| `theverge.com` | **~+512 MB** | heavy ads, media, trackers |

A 5x spread driven entirely by page weight, not by the pool. The right model is
`base + f(page weight)`, so **`MICROOS_MAX_CONTEXTS` has to be tuned per
workload, not set once.** Compose ships `2` for a 2 GB box; raise it only after
`bench.py` says so on your hardware.

Chromium base with zero contexts measured 626 MB here — against a 200 MB
estimate — though that figure is where macOS's shared-page double-counting hits
hardest, and Linux should read substantially lower.

**Spawn records really are free.** This half of the thesis held exactly:

| measurement | result |
|---|---|
| Create 200 spawns | 8 ms |
| Service RSS, 0 → 200 spawns | 84 MB → **84 MB** |
| Disk, 204 spawns | 2.2 MB |
| 20 concurrent page actions across 20 boxes | 0.88 s, **20/20 fast tier, 0 leases** |
| REPL namespace (6 vars, a function, an import) | 673 bytes |

That last row is the design working: twenty boxes browsed simultaneously while
the four Chromium workers sat untouched.

## The fast tier carries its share

Live routing matches the probe's offline classification:

| target | tier | cost |
|---|---|---|
| `news.ycombinator.com` | fast | 806 ms, no lease |
| `en.wikipedia.org` | fast | ~600 ms, no lease |
| `notion.so/login` | auto-escalated → browser | correct; SPA shell |

## One real bug worth recording

The first snapshot of an SPA came back with **zero elements** — an agent would
have concluded Notion's login page had no controls and given up. Cause:
`domcontentloaded` fires before React mounts. Fixed in
`semantic.snapshot_settled()` (wait for network idle, then poll until controls
appear). Any browser-agent built on `domcontentloaded` has this bug latent.

## Still open

- **Pass 2: the agent loop.** Observation (`semantic.render`) and action space
  (`handle_input`) are both in place; the loop, tool schema, token budget and
  stop button are not.
- **Throughput under real contention.** The 80-seconds-per-spawn figure from the
  design discussion is still arithmetic, not a measurement. Needs 200 boxes
  demanding actions at once on the target box.
- **Linux numbers.** Every RAM figure above wants re-measuring on the real host.
