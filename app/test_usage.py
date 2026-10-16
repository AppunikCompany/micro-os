"""python app/test_usage.py -- usage metering: record, persist, summarize, bill."""
import importlib, os, sys, tempfile
from pathlib import Path

tmp = tempfile.mkdtemp(prefix="usage-test-")
# Fix the rate card before import so cost math is deterministic.
os.environ["MICROOS_RATE_PAGE_OPEN"] = "0.0"
os.environ["MICROOS_RATE_BROWSER_OPEN"] = "0.01"
os.environ["MICROOS_RATE_ACTION"] = "0.001"
os.environ["MICROOS_RATE_READ"] = "0.0002"
os.environ["MICROOS_RATE_AGENT_RUN"] = "0.1"
os.environ["MICROOS_RATE_AGENT_STEP"] = "0.002"
sys.path.insert(0, str(Path(__file__).parent))
import registry as reg_mod  # noqa: E402
reg_mod.DATA = Path(tmp)
import usage  # noqa: E402
importlib.reload(usage)
usage.USAGE_DIR = Path(tmp) / "usage"

fails = 0
def check(ok, m):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {m}"); fails += 0 if ok else 1

# ---- record + summarize ----
for _ in range(3): usage.record("acme", "page_opens")
usage.record("acme", "browser_opens", 2)
usage.record("acme", "actions", 5)
usage.record("acme", "agent_runs")
usage.record("acme", "agent_steps", 4)
s = usage.summary("acme")
check(s["counts"]["page_opens"] == 3 and s["counts"]["actions"] == 5, "counts accumulate per metric")
# cost = 2*0.01 + 5*0.001 + 1*0.1 + 4*0.002 = 0.02+0.005+0.1+0.008 = 0.133
check(abs(s["estimated_cost"] - 0.133) < 1e-9, f"estimated cost from the rate card ({s['estimated_cost']})")

# ---- unknown metric / non-positive are ignored ----
usage.record("acme", "bogus", 9)
usage.record("acme", "actions", 0)
usage.record("acme", "actions", -3)
check(usage.summary("acme")["counts"]["actions"] == 5, "unknown metric and n<=0 are ignored")

# ---- persistence across a fresh import (survives restart) ----
importlib.reload(usage)
usage.USAGE_DIR = Path(tmp) / "usage"
check(usage.summary("acme")["counts"]["page_opens"] == 3, "counts persist to disk and reload")

# ---- tenant isolation ----
usage.record("globex", "reads", 10)
check(usage.summary("globex")["counts"]["reads"] == 10, "other tenant's counts recorded")
check(usage.summary("acme")["counts"]["reads"] == 0, "tenants are isolated")

# ---- 0600 on the month file ----
mfile = next((Path(tmp) / "usage" / "acme").glob("*.json"))
check(oct(mfile.stat().st_mode)[-3:] == "600", "month file is 0600")

# ---- all_summary totals across tenants ----
allsum = usage.all_summary()
names = {r["tenant"] for r in allsum["tenants"]}
check({"acme", "globex"} <= names, "all_summary lists every tenant")
check(allsum["totals"]["counts"]["reads"] == 10, "totals sum across tenants")
check(allsum["totals"]["estimated_cost"] >= 0.133, "totals cost includes every tenant")

print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
