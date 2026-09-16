# MicroOS

200 agent-controlled browser boxes on a small Linux server. Real Chromium where
a site demands it, a cheap HTTP+parse tier where it doesn't — which, measured,
is 57% of the time.

Each spawn is a persistent box with its own cookies, its own Python namespace,
a live screen you can click, and an agent-readable view of the page.

## Run it

```bash
docker compose up --build
```

Then open `http://127.0.0.1:8099`. For access from your other devices, reach
that port over Tailscale or an SSH tunnel — do **not** publish it. The Python
pane is arbitrary code execution on top of your logged-in browser sessions.

Local, without Docker:

```bash
.venv/bin/python -m uvicorn main:app --app-dir app --port 8099
```

## How it works

```
200 spawn records (SQLite, ~free at rest)
   |
   +-- fast tier      httpx + parse       57% of actions, ~0.8 s, no lease
   +-- browser pool   2-4 Chromium        the hard 43%, leased LRU
   +-- REPL           namespace only      rehydrated per execution
```

A spawn is a **record, not a process**. Nothing runs until it leases a worker.
That is the entire reason 200 boxes fit on a 2 GB machine.

**Logins persist.** Log into a site by hand once in the pixel view; the cookies
are saved as Playwright `storage_state` and restored on every future lease —
across eviction, restart, and redeploy.

## The two views

**Pixels** — a live CDP screencast on a canvas. Click and type directly on it;
input is injected into the real page. This is how you log in by hand.

**Semantic** — what the agent reads, from Chromium's live DOM:

```
url: https://app.notion.com/login
title: Notion - Log in
truncated: false

[2]  input   "Enter your email address..."  (email)  #:r4:
[3]  button  "Continue"
[4]  button  "Google"
```

Precise, and ~1% of a screenshot's tokens. The agent reads this; screenshots
are for you.

## The Python pane

Bound fresh on every execution:

| name | what it is |
|---|---|
| `page` | live Playwright Page, if this spawn holds a lease |
| `await goto(url)` | routed navigation — fast tier first, browser only if needed |
| `await read()` | the semantic view as text |
| `await browser()` | force a lease, return a real Page |
| `shared` | cross-spawn key/value store (SQLite-backed) |
| `await offload(fn, *a)` | run blocking/CPU work in a worker process |
| `await fetch_fast(url)` | raw fast-tier fetch |

```python
await goto("news.ycombinator.com")      # fast tier, no browser touched
rows = [float(x) for x in totals]        # variables persist between runs
shared["fx_rate"] = 83.2                 # visible to all 200 spawns
await offload(heavy_calc, 2_000_000)     # doesn't block the service
```

**The rule: your variables survive, your handles get rebound.** `df`, `total`,
`api_key` are pickled and restored. `page`, sockets and DB connections are not —
`page` is rebound each run; reopen the rest.

Each cell has a wall-clock timeout (`MICROOS_EXEC_TIMEOUT`, default 30 s). A
*synchronous* busy loop can't be interrupted by it — use `await` inside loops,
or hand heavy work to `offload()`.

## Lending browsers to other apps (CDP gateway)

MicroOS can hand a pool slot to another program as a real Playwright
`Browser`. Lemora's AI Visitors uses this to run many persona tests at once,
but nothing in it is Lemora-specific.

```ts
const H = { Authorization: `Bearer ${MICROOS_TOKEN}` };
const { lease_id, ws_path } = await (await fetch(`${MICROOS}/api/cdp/leases`, {
  method: "POST", headers: { ...H, "content-type": "application/json" },
  body: JSON.stringify({ label: "my-job", wait_s: 120 }),
})).json();

const browser = await chromium.connectOverCDP(`ws://…:8099${ws_path}`, { headers: H });
const context = await browser.newContext({ recordVideo: { dir: "videos" } });
// …normal Playwright…
await browser.close();                                         // disconnects only
await fetch(`${MICROOS}/api/cdp/leases/${lease_id}`, { method: "DELETE", headers: H });
```

| endpoint | purpose |
|---|---|
| `POST /api/cdp/leases` | reserve a slot, queueing up to `wait_s` (429 if none frees) |
| `WS /cdp/{id}` | the Chrome DevTools Protocol, proxied |
| `DELETE /api/cdp/leases/{id}` | give it back (idempotent) |
| `GET /api/cdp/leases` | what is running |
| `/l/{id}` | read-only live view of that borrowed browser |

What's been verified, not assumed:

- `recordVideo` over the gateway produces a real WebM.
- A client's `browser.close()` does **not** kill the shared Chromium.
- A client that **crashes** mid-run gets its slot back and leaves **zero**
  browser contexts behind: MicroOS tracks every context a lease creates.
- A full pool returns a clear 429 instead of hanging.

Borrowed slots share `MICROOS_MAX_CONTEXTS` with MicroOS's own spawns and are
never evicted; idle spawns are evicted first to make room, since they can be
restored from disk and a test run cannot.

**Security.** The gateway refuses to run without `MICROOS_TOKEN`, and Chromium's
own debugging port listens on loopback only. The token is a trust boundary
between MicroOS and your apps, *not* between two apps sharing one MicroOS: a
CDP connection can see other targets in the browser. Only lend slots to
software you trust.

## Deploying on Railway (optional)

**Lemora does not need this.** AI Visitors can run browsers inside its own
service with `AI_VISITORS_BROWSER_PROVIDER=pool` -- no second service, no
image, no token. Deploy MicroOS separately only to keep browsers off the
dashboard's memory, or to add browser capacity without resizing Lemora.

### Steps

1. Create a Railway service from this repo. `railway.json` builds the
   Dockerfile and health-checks `/healthz`.
2. **Don't generate a public domain.** Lemora reaches it over the private
   network at `http://<service>.railway.internal:<PORT>`.
3. Resources: **4 GB**.
4. Variables:

| variable | value |
|---|---|
| `MICROOS_TOKEN` | long random secret, same value set on Lemora |
| `MICROOS_MAX_CONTEXTS` | `10` for 4 GB (see below) |
| `MICROOS_CDP_LEASE_TTL` | `1800` |

`app/serve.py` listens on one dual-stack socket: Railway's private network is
IPv6-only, and plain `uvicorn --host ::` would refuse IPv4.

**Sizing, measured in this container on Linux:** ~200 MB idle, ~260 MB per
visitor on heavy news pages (with Lemora's ad/tracker blocking). For 4 GB:
(4096 − 200 idle − ~1 GB headroom for heavier pages) ÷ 260 ≈ 10–11 slots, so
`10`. Turning off Chromium's site isolation (`MICROOS_CHROMIUM_ARGS`) saved
only ~3% here, so it isn't recommended.

On Lemora's service, set:

| variable | value |
|---|---|
| `AI_VISITORS_BROWSER_PROVIDER` | `microos` |
| `MICROOS_URLS` | `http://microos.railway.internal:<PORT>` (comma-separate more workers) |
| `MICROOS_TOKEN` | same secret |
| `AI_VISITORS_USER_MAX_SLOTS` | `3` |

A second worker is a new service plus one more URL in `MICROOS_URLS`; no code
change.

`POST /api/read` (token-gated) serves browserless "reader" visitors. Every
server-side fetch and redirect hop is refused if it points at private,
loopback, link-local, CGNAT or `*.internal` addresses. Set
`MICROOS_ALLOW_PRIVATE=1` only for local dev servers.

## Access control

Set `MICROOS_TOKEN` and every request needs it: `Authorization: Bearer …`,
`?token=…`, or the cookie a browser receives on its first `?token=` visit.
Loopback binding protects a laptop; it does not protect a Docker or Railway
private network, where neighbouring services can reach the REPL. `/healthz`
stays open and reveals only slot counts.

## Measure your own box

macOS `ps` double-counts Chromium's shared pages, so Mac numbers read high.
Run this on the machine you'll deploy on:

```bash
python bench.py --contexts 4          # light pages
python bench.py --contexts 4 --heavy  # heavy pages
```

It prints per-context RAM and how many contexts fit in 2/4/8 GB. Set
`MICROOS_MAX_CONTEXTS` in `docker-compose.yml` from what it tells you, not from
what anyone estimated.

## Web-compatibility probe

The measurement that produced the 57% and decided the architecture. See
[ARCHITECTURE.md](ARCHITECTURE.md).

```bash
.venv/bin/python probe/probe.py && .venv/bin/python probe/report.py
```

## Configuration

| env | default | meaning |
|---|---|---|
| `MICROOS_MAX_CONTEXTS` | 4 (2 in compose) | concurrent Chromium contexts |
| `MICROOS_NS_CACHE` | 50 | hot REPL namespaces held in RAM |
| `MICROOS_EXEC_TIMEOUT` | 30 | seconds per REPL cell |
| `MICROOS_TOKEN` | — | required for the gateway; guards everything when set |
| `MICROOS_CDP_LEASE_TTL` | 1800 | hard cap on one borrowed browser, seconds |
| `MICROOS_CDP_PORT` | 9333 | Chromium's loopback debugging port |
| `MICROOS_CHROMIUM_ARGS` | — | extra Chromium flags, shell-quoted |

## Not built yet

The agent loop (Pass 2) — Claude with browse/click/type/read tools driving a
spawn autonomously while you watch the grid. Everything it needs is in place:
`semantic.render()` is the observation, `handle_input()` is the action space.
