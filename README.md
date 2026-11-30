# MicroOS

Many agent-controlled browser boxes on a small Linux server. Real Chromium
where a site demands it, a cheap HTTP+parse tier where it doesn't.

Each spawn is a persistent box with its own cookies, its own Python namespace,
a live screen you can click, and an agent-readable view of the page. Other
programs can also borrow a browser from the pool as a normal Playwright
`Browser`.

## Hosted

A hosted instance runs at **https://microos.appunik.space**: the marketing page
is public at `/`, and the app and API sit behind a token (`/app`, `/api/...`).
Self-hosting is free and MIT-licensed; the hosted version is the same software,
operated for you.

## Run it

```bash
MICROOS_TOKEN=$(openssl rand -hex 24) docker compose up --build
```

Then open `http://127.0.0.1:8099/app?token=<token>` (a cookie keeps you signed in
after that). For access from your other devices, reach that port over
Tailscale or an SSH tunnel — do **not** publish it. The Python pane is
arbitrary code execution on top of your logged-in browser sessions.

Local, without Docker:

```bash
MICROOS_TOKEN=$(openssl rand -hex 24) PORT=8099 .venv/bin/python app/serve.py
```

MicroOS **refuses to start without `MICROOS_TOKEN`**. On a laptop bound to
127.0.0.1 you can opt out with `MICROOS_ALLOW_NO_TOKEN=1`.

## How it works

```
spawn records (SQLite, ~free at rest)
   |
   +-- fast tier      httpx + parse       pages that don't need JavaScript, no browser
   +-- browser pool   N Chromium contexts the rest, leased LRU
   +-- REPL           namespace only      rehydrated per execution
```

A spawn is a **record, not a process**. Nothing runs until it leases a worker,
which is why hundreds of spawns fit on a small machine. On a 112-URL sample,
~57% of pages were usable through the fast tier without a browser at all.

**Logins persist.** Log into a site by hand once in the pixel view; the cookies
are saved as Playwright `storage_state` and restored on every future lease —
across eviction, restart, and redeploy.

## The two views

**Pixels** — a live CDP screencast on a canvas. Click and type directly on it;
input is injected into the real page. This is how you log in by hand.

**Semantic** — what an agent reads, from Chromium's live DOM:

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
shared["fx_rate"] = 83.2                 # visible to every spawn
await offload(heavy_calc, 2_000_000)     # doesn't block the service
```

**The rule: your variables survive, your handles get rebound.** `df`, `total`,
`api_key` are pickled and restored. `page`, sockets and DB connections are not —
`page` is rebound each run; reopen the rest.

Each cell has a wall-clock timeout (`MICROOS_EXEC_TIMEOUT`, default 30 s). A
*synchronous* busy loop can't be interrupted by it — use `await` inside loops,
or hand heavy work to `offload()`.

## Lending browsers to other apps (CDP gateway)

MicroOS can hand a pool slot to another program as a real Playwright `Browser`
— useful for running many browser jobs from an app without launching Chromium
in that app.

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
- If Chromium crashes, it is relaunched automatically; `/healthz` answers 503
  until it is back, and lease requests wait instead of failing.

Borrowed slots share `MICROOS_MAX_CONTEXTS` with MicroOS's own spawns and are
never evicted; idle spawns are evicted first to make room, since they can be
restored from disk and a borrowed browser cannot.

**Security.** Chromium's own debugging port listens on loopback only. The token
is a trust boundary between MicroOS and your apps, *not* between two apps
sharing one MicroOS: a CDP connection can see other targets in the browser.
Only lend slots to software you trust — and run lending-only services in
**worker mode** so no personal spawns share that browser.

### Worker mode

`MICROOS_MODE=worker` answers only `/healthz`, the lease gateway (`/api/cdp/*`,
`/cdp/*`, `/l/*`) and `/api/read`. The REPL, spawns and dashboard return 404,
so arbitrary code execution and logged-in personal sessions never share an
event loop or a Chromium with borrowed browsers.

Worker mode also starts Chromium **directly, without Playwright**: clients
bring their own Playwright over CDP, so MicroOS doesn't need its driver — a
Node.js process of ~90 MB that would otherwise run for the life of the
service. It picks the newest Playwright-installed headless shell
(`MICROOS_CHROMIUM_EXECUTABLE` to choose one), relaunches it if it exits, and on
Linux the kernel kills it if MicroOS dies. `MICROOS_BROWSER_DRIVER=playwright`
restores the old launcher.

## Browserless reads

`POST /api/read` (token-gated) fetches and reads a page without a browser —
title, readable text and links — for lightweight agents that only need content.
Pages that only render with JavaScript come back as `NEEDS_BROWSER` with no
content, rather than a guess.

## Network safety

Every server-side fetch and **every redirect hop** is refused if it points at
private, loopback, link-local (cloud metadata), CGNAT or `*.internal`
addresses. This matters when MicroOS runs inside a private network next to
databases and other services.

That includes the **browser**: Chromium is launched behind a local egress proxy
(`app/egress_proxy.py`) that resolves every host itself, refuses private
answers, and connects to the address it checked — so redirects, subresources,
websockets and DNS rebinding can't reach the private network either. A client
can't route around it: the gateway strips per-context proxy settings. Browserless
reads download at most `MICROOS_READ_MAX_BYTES`.

Set `MICROOS_ALLOW_PRIVATE=1` only for local use against dev servers (it turns
both checks off).

## Datacenter proxy rotation

Give each borrowed browser a different outbound IP. Configure a pool:

```bash
MICROOS_PROXIES="http://user:pass@dc1.example:8000|us, dc2.example:8000|eu"
```

Each entry is `[scheme://][user:pass@]host:port[|label]`, comma- or
newline-separated. MicroOS then assigns a proxy **per lease, sticky for the
lease's whole life**, and rotates across leases:

```ts
POST /api/cdp/leases  { "label": "job" }                 // rotate (default) -> { "exit": "us" }
POST /api/cdp/leases  { "label": "job", "proxy": "eu" }  // pin a region
POST /api/cdp/leases  { "label": "job", "proxy": "none" }// MicroOS's own IP
```

The lease response's `exit` names the proxy; `GET /api/cdp/leases` shows each
lease's exit and per-proxy stats.

**Sticky per lease, not per request** — on purpose. A single page's
subresources, redirects and XHRs must all exit from one IP, or logins and
cookies break and the changing IP is itself a bot signal. Rotation happens
*across* leases.

Still safe: the proxy is chained *through* the egress guard, so the destination
is SSRF-checked before any bytes leave, then forwarded through the datacenter
proxy. A client can't choose or bypass its own proxy — MicroOS injects the
assigned one and strips anything the client sends. A proxy that fails to connect
is quarantined for `MICROOS_PROXY_COOLDOWN_S` (default 120 s); if all are cooling
down the lease goes direct rather than stall.

**Honest scope.** Rotation spreads load and gives you geo; it does **not** make
you unblockable. Blocking also uses TLS/browser fingerprint, behaviour and
CAPTCHAs — a real Chromium helps far more with those than any IP swap.

## Use it from any agent (MCP)

The [`mcp/`](mcp/) connector plugs MicroOS into any MCP agent (Claude Desktop,
Claude Code, …) as browsing tools — `read_page`, `open`, `act`, `read`, `close`.
The agent stays tiny; the shared browser does the heavy pages. See
[mcp/README.md](mcp/README.md).

Or call the HTTP API directly: `POST /api/read` (browserless), and per spawn
`POST /api/spawns/{id}/goto`, `GET /api/spawns/{id}/semantic`,
`POST /api/spawns/{id}/act`.

## Looking human (optional)

For sites that fingerprint automation. **Low value for your own or cooperative
sites** — they don't run behavioral checks — and it's a reduction, not a cloak.

- **Stealth** (`MICROOS_STEALTH=1`): removes the common tells — `navigator.webdriver`,
  a missing `window.chrome`, empty plugins, a `HeadlessChrome` UA, software WebGL —
  and adds the launch flags. Applies to MicroOS's own browsing; borrowed CDP
  browsers get the flags, and a client can add the same init script its side.
- **Natural input** (`act` with `humanize: true`): curved, eased mouse paths with
  a slight overshoot, a dwell before clicking, and uneven typing. Deliberately
  **not** fast or random — teleporting cursors and random clicks are themselves
  a bot signal.
- **Visible cursor** (`MICROOS_CURSOR=1`): a synthetic pointer in the watch view
  so a human watching the screencast sees the mouse move and click.

Honest limit: this beats common checks, not top-tier systems (Cloudflare
Turnstile, DataDome fully). For sites that actively fight bots, use their API.

## Login vault

Log in once, reuse the session. A spawn's cookies + localStorage can be saved
under a name and preloaded into a fresh spawn, scoped per tenant.

```
POST /api/spawns/{id}/save-session   {"name": "acme-account"}   # after signing in
GET  /api/vault                                                  # list saved sessions
POST /api/spawns   {"session": "acme-account"}                   # start already logged in
DELETE /api/vault/{name}
```

Cookies are credential-equivalent, so files are written `0600`, and setting
`MICROOS_VAULT_KEY` encrypts them at rest (needs `cryptography`; MicroOS then
refuses to store plaintext). Names are sanitised; entries never cross tenants.

## Automation toolkit

Capabilities layered on the spawn + fast-tier + browser-pool core. Each is
opt-in and leans on the same primitives; the pluggable ones hold no API keys —
MicroOS POSTs to an endpoint you configure and speaks a small JSON contract.

**Record & replay.** Open a spawn with `{"record": true}`, drive it, then
`POST /api/spawns/{id}/save-flow {"name": …}`. `POST /api/flows/{name}/run`
replays it on a fresh spawn, re-finding each element by a stable descriptor
(role+label, then href/name, then label-contains) so flows survive layout drift.
Accepts a `url` override and a `session` to replay logged in. Replay **stops at the
first step that fails** (a missed element never lets a later click run). Flows are
encrypted at rest with `MICROOS_VAULT_KEY`, and password fields are never recorded:
pass them at replay as `{"vars": {"Password": "…"}}`.

**State forking.** `POST /api/vault/{name}/fork {"count": N}` fans one saved
login into N spawns, each with its own copy of the session — log in once, then
diverge in parallel. `POST /api/spawns` also takes `session` on the bulk path.

**Change monitoring.** `POST /api/watches {url, interval_s, webhook}` polls a
page on the fast tier, diffs the extracted text, and POSTs a unified diff to the
webhook when it changes. Pages that need a browser are reported as unwatchable
rather than diffed as noise.

**Shared content cache.** Cookieless fast-tier fetches are served from a
process-wide content-addressed cache, so many spawns reading the same page pay
once (identical bodies dedupe to one blob). Tunable with `MICROOS_CACHE*`;
`POST /api/cache/clear` forces a refresh.

**Coherent identity profiles.** `{"profile": "us-desktop-chrome"}` gives a spawn
a UA/locale/timezone/viewport/WebGL fingerprint that all agree, plus a geo for
matching a proxy exit. `GET /api/profiles`, and `POST /api/profiles/{id}/blocked`
quarantines a burned identity so `/api/profiles/pick` hands out a fresh one.

**Human-in-the-loop takeover.** `POST /api/spawns/{id}/pause` pins the spawn and
(with `{"wait": true}`) holds the call open until a human clears a CAPTCHA/OTP in
the live view (`/s/{id}`) and hits `POST /api/spawns/{id}/resume`. A wait that times out releases the pin
(`"keep": true` to hold it), and any pause expires after `MICROOS_PAUSE_MAX_S`
(default 1800). Pauses belong to the tenant that made them.

**Vision fallback.** When the DOM can't name a target,
`{"action": "click", "vision": "the blue Submit button"}` screenshots the page,
asks the locator at `MICROOS_VISION_URL` for a pixel, and clicks it.
`POST /api/spawns/{id}/locate` returns coords without clicking.

**Autonomous agent loop.** `POST /api/agent/run {goal}` loops observe → decide →
act, asking the decider at `MICROOS_AGENT_URL` for each next action, until done
or a step budget runs out (with a stuck-detector).

**Worker mesh + autoscale.** Set `MICROOS_URLS` to front several worker boxes;
`GET /api/mesh/pick` routes the next lease to the least-loaded healthy one (it
routes, it doesn't proxy). `POST /api/mesh/autoscale` asks the provisioner at
`MICROOS_PROVISION_URL` to grow/shrink the set.

**Control plane.** `/dashboard` shows pool, cache, mesh and per-tenant usage;
`GET /api/usage` meters billable events per tenant against a rate card.

## Access control

**Operators vs tenants.** Cross-tenant endpoints (`/api/usage?all=true`,
`/api/mesh`, `/api/mesh/autoscale`, `/api/cache/clear`) need an operator key. The
single `MICROOS_TOKEN` and the no-auth laptop tenant are operators; in a multi-tenant
setup mark one with `"admin": true` in `MICROOS_KEYS_FILE` or the bare `admin` flag
inline (`MICROOS_KEYS="k1:ops:admin, k2:acme"`).

Every request needs the token: `Authorization: Bearer …`, `?token=…`, or the
cookie a browser receives on its first `?token=` visit (which then redirects to
the same URL without the token; tokens are also redacted from access logs).
Loopback binding protects a laptop; it does not protect a Docker or cloud
private network, where neighbouring services can reach the REPL. `/healthz`
stays open and reveals only slot counts.

## Deploying on Railway

1. Create a Railway service from this repo. `railway.json` builds the
   Dockerfile and health-checks `/healthz`.
2. **Don't generate a public domain.** Reach it over the private network at
   `http://<service>.railway.internal:<PORT>`.
3. Resources: **4 GB**.
4. Variables:

| variable | value |
|---|---|
| `MICROOS_TOKEN` | long random secret, shared with the apps that call MicroOS |
| `MICROOS_MODE` | `worker` if it only lends browsers to apps |
| `MICROOS_MAX_CONTEXTS` | `10` for 4 GB (see sizing) |
| `MICROOS_CDP_LEASE_TTL` | `1800` |

`app/serve.py` listens on one dual-stack socket: Railway's private network is
IPv6-only, and plain `uvicorn --host ::` would refuse IPv4.

**Sizing, measured in this container on Linux:** ~200 MB idle, ~260 MB per
busy browser on heavy news pages with ads and trackers blocked. For 4 GB:
(4096 − 200 idle − ~1 GB headroom for heavier pages) ÷ 260 ≈ 10–11 slots, so
`10`. Turning off Chromium's site isolation (`MICROOS_CHROMIUM_ARGS`) saved
only ~3% there, so it isn't recommended.

## Measure your own box

macOS `ps` double-counts Chromium's shared pages, so Mac numbers read high.
Run this on the machine you'll deploy on:

```bash
python bench.py --contexts 4          # light pages
python bench.py --contexts 4 --heavy  # heavy pages
```

It prints per-context RAM and how many contexts fit in 2/4/8 GB. Set
`MICROOS_MAX_CONTEXTS` from what it tells you, not from what anyone estimated.

## Tests

```bash
for t in app/test_*.py; do .venv/bin/python "$t" || break; done
```

`test_egress_proxy` and `test_pool_recovery` drive a real Chromium; the rest are
fast and hermetic (the toolkit suites — `flows`, `fork`, `watches`, `cache`,
`profiles`, `takeover`, `vision`, `agent`, `mesh`, `usage` — stub the network).

## Configuration

| env | default | meaning |
|---|---|---|
| `PORT` | 8099 | listen port (dual-stack) |
| `MICROOS_TOKEN` | — | **required** — the service won't start without it |
| `MICROOS_ALLOW_NO_TOKEN` | off | laptop-only escape hatch: run with no access control |
| `MICROOS_MODE` | — | `worker`: lease gateway, reads and health only |
| `MICROOS_MAX_CONTEXTS` | 4 (2 in compose) | concurrent Chromium contexts |
| `MICROOS_NS_CACHE` | 50 | hot REPL namespaces held in RAM |
| `MICROOS_EXEC_TIMEOUT` | 30 | seconds per REPL cell |
| `MICROOS_CDP_LEASE_TTL` | 1800 | hard cap on one borrowed browser, seconds |
| `MICROOS_CDP_PORT` | 9333 | Chromium's loopback debugging port |
| `MICROOS_CHROMIUM_ARGS` | — | extra Chromium flags, shell-quoted |
| `MICROOS_ALLOW_PRIVATE` | off | allow fetches and browser traffic to private addresses (local dev only) |
| `MICROOS_BROWSER_DRIVER` | `direct` in worker mode, else `playwright` | how Chromium is started |
| `MICROOS_CHROMIUM_EXECUTABLE` | newest installed headless shell | Chromium binary for the direct driver |
| `MICROOS_READ_MAX_BYTES` | 5242880 | most bytes one browserless read downloads |
| `MICROOS_PROXIES` | — | datacenter proxies to rotate through, per lease |
| `MICROOS_PROXY_COOLDOWN_S` | 120 | quarantine a failing proxy this many seconds |
| `MICROOS_CACHE` | on | shared content cache for cookieless fast-tier reads |
| `MICROOS_CACHE_TTL` | 60 | seconds a cached page stays fresh |
| `MICROOS_CACHE_ENTRIES` / `MICROOS_CACHE_BYTES` | 500 / 64 MB | cache size caps |
| `MICROOS_PAUSE_MAX_S` | 1800 | longest a human-takeover pause may hold a slot |
| `MICROOS_WATCH_MIN_INTERVAL` | 30 | floor on a watch's poll interval, seconds |
| `MICROOS_IDENTITY_COOLDOWN_S` | 900 | how long a blocked identity profile is quarantined |
| `MICROOS_VISION_URL` | — | locator endpoint for vision fallback (`{found,x,y}`) |
| `MICROOS_AGENT_URL` | — | decider endpoint for the autonomous agent loop |
| `MICROOS_URLS` | — | worker base URLs the coordinator routes across |
| `MICROOS_PROVISION_URL` | — | autoscale provisioner the mesh calls to grow/shrink |
| `MICROOS_RATE_*` | see `usage.py` | per-event prices for the usage/billing estimate |
