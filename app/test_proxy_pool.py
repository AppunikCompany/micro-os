"""python app/test_proxy_pool.py -- proxy pool parsing, assignment, quarantine."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from proxy_pool import ProxyPool, parse_proxies  # noqa: E402

fails = 0


def check(ok, msg):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {msg}")
    if not ok:
        fails += 1


# ---- parsing ----
ps = parse_proxies("http://u:p@dc1.example:8000|us, dc2.example:9000, socks5://dc3.example:1080|eu\nhost4.example:3128")
check(len(ps) == 4, f"parsed 4 proxies ({len(ps)})")
check(ps[0].host == "dc1.example" and ps[0].port == 8000 and ps[0].auth == ("u", "p") and ps[0].label == "us", "creds + label parsed")
check(ps[1].label == "dc2.example", "missing label defaults to host")
check(ps[3].host == "host4.example" and ps[3].port == 3128, "bare host:port gets http:// default")
check("***" in ps[0].redacted() and "p" not in ps[0].redacted().split("@")[0].replace("u:", ""), "password redacted")
check(parse_proxies("") == [], "empty config -> no proxies")
try:
    parse_proxies("nohostport")
    check(False, "bad entry should raise")
except ValueError:
    check(True, "entry without host:port raises")

# ---- assignment: round-robin, sticky return ----
t = [0.0]
pool = ProxyPool(proxies=parse_proxies("a.example:1|a, b.example:1|b, c.example:1|c"), cooldown_s=100, now=lambda: t[0])
labels = [pool.assign().label for _ in range(6)]
check(labels == ["a", "b", "c", "a", "b", "c"], f"round-robin across the three ({labels})")

# ---- prefer a named exit ----
check(pool.assign(prefer_label="b").label == "b", "prefer_label pins to a named region")
check(pool.assign(prefer_label="nope") is not None, "unknown label falls back to rotation, not a crash")

# ---- quarantine on failure ----
pool2 = ProxyPool(proxies=parse_proxies("a.example:1|a, b.example:1|b"), cooldown_s=100, now=lambda: t[0])
first = pool2.assign()
pool2.mark_failed(first)
nxt = [pool2.assign().label for _ in range(4)]
check(all(l != first.label for l in nxt), f"a failed proxy is skipped while cooling ({first.label} not in {nxt})")
t[0] = 101  # cooldown elapsed
check(any(pool.by_label(first.label) for _ in [0]) and first.cooldown_until <= pool2.now(), "cooldown expires after the window")
back = [pool2.assign().label for _ in range(4)]
check(first.label in back, f"recovered proxy returns to rotation ({back})")

# ---- all cooling down -> direct (None), never stall ----
pool3 = ProxyPool(proxies=parse_proxies("a.example:1|a"), cooldown_s=100, now=lambda: t[0])
pool3.mark_failed(pool3.proxies[0])
check(pool3.assign() is None, "all proxies cooling -> go direct rather than stall the lease")

# ---- disabled when empty ----
check(not ProxyPool().enabled and ProxyPool().assign() is None, "empty pool is disabled, assigns nothing")

print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
