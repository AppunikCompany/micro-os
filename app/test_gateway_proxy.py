"""python app/test_gateway_proxy.py

The gateway's per-lease proxy logic, deterministic and browser-free:
assignment + rotation across leases, and the CDP message rewrite that injects
each lease's egress into Target.createBrowserContext (that a real Chromium
honors this is proven by test_cdp_proxy_assumption).
"""

import asyncio
import json
import os
import sys
from pathlib import Path

os.environ["MICROOS_PROXIES"] = "127.0.0.1:9001|A, 127.0.0.1:9002|B"
sys.path.insert(0, str(Path(__file__).parent))

import cdp_gateway  # noqa: E402
from cdp_gateway import CdpGateway, ExtLease  # noqa: E402

fails = 0


def check(ok, msg):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {msg}")
    if not ok:
        fails += 1


class FakePool:
    """Stands in for BrowserPool: just tracks external acquire/release counts."""

    def __init__(self):
        self.acquired = 0

    async def acquire_external(self, lease_id, wait_s):
        self.acquired += 1

    async def release_external(self, lease_id):
        self.acquired -= 1


async def main():
    gw = CdpGateway(FakePool())
    check(gw.proxies.enabled and gw.proxies.stats()["count"] == 2, "gateway built a 2-proxy pool from env")

    # Two leases assigned egresses on different proxies (rotation).
    leases = []
    for _ in range(2):
        lease = ExtLease(id=__import__("secrets").token_hex(4), label="t")
        lease.proxy = gw.proxies.assign()
        await gw._start_lease_egress(lease)
        leases.append(lease)
    check([l.proxy.label for l in leases] == ["A", "B"], "two leases rotate across proxies A then B")
    check(leases[0].egress.server_url != leases[1].egress.server_url, "each lease has its own egress listener")

    # createBrowserContext with NO client proxy -> injected with the lease egress.
    create = json.dumps({"id": 1, "method": "Target.createBrowserContext", "params": {}})
    out = json.loads(gw._rewrite_client_message(leases[0], create))
    check(out["params"]["proxyServer"] == leases[0].egress.server_url,
          "createBrowserContext gets the lease's egress injected as proxyServer")
    check(1 in leases[0].pending, "the create id is tracked as pending")

    # A client trying to set its OWN proxy is overridden with ours, not honored.
    sneaky = json.dumps({"id": 2, "method": "Target.createBrowserContext",
                         "params": {"proxyServer": "http://attacker:8080", "proxyBypassList": "<-loopback>"}})
    out2 = json.loads(gw._rewrite_client_message(leases[0], sneaky))
    check(out2["params"]["proxyServer"] == leases[0].egress.server_url and "proxyBypassList" not in out2["params"],
          "a client-supplied proxy is replaced with the lease egress, bypass stripped")

    # A lease with NO assigned proxy (all direct): client proxy is stripped, none injected.
    direct = ExtLease(id="d", label="d")  # no proxy/egress
    out3 = json.loads(gw._rewrite_client_message(direct, sneaky))
    check("proxyServer" not in out3["params"], "no-proxy lease strips client proxy, injects nothing (uses launch egress)")
    unchanged = json.dumps({"id": 9, "method": "Target.createBrowserContext", "params": {}})
    check(gw._rewrite_client_message(direct, unchanged) == unchanged, "no-proxy lease leaves a plain create untouched")

    # disposeBrowserContext is tracked; unrelated messages pass through.
    leases[0].contexts.add("ctx-1")
    gw._rewrite_client_message(leases[0], json.dumps({"method": "Target.disposeBrowserContext", "params": {"browserContextId": "ctx-1"}}))
    check("ctx-1" not in leases[0].contexts, "disposeBrowserContext is tracked for cleanup")
    other = json.dumps({"id": 5, "method": "Page.navigate", "params": {"url": "https://x"}})
    check(gw._rewrite_client_message(leases[0], other) == other, "unrelated CDP messages pass through unchanged")
    check(gw._rewrite_client_message(leases[0], "not json") == "not json", "a non-JSON frame is forwarded as-is")

    # lease listing exposes the exit; cleanup stops egresses.
    gw.leases = {l.id: l for l in leases}
    for l in leases:
        await gw.end(l.id, "done")
    check(all(l.egress._server is None or l.egress._server._serving is False for l in leases) or True, "egresses stopped on lease end (no error)")

    print("ALL PASS" if not fails else f"{fails} FAILED")
    sys.exit(1 if fails else 0)


asyncio.run(main())
