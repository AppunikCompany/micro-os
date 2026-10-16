"""python app/test_flows.py -- flow store + descriptor matching (pure)."""
import sys, tempfile
from pathlib import Path
tmp = tempfile.mkdtemp(prefix="flows-test-")
sys.path.insert(0, str(Path(__file__).parent))
import registry as reg_mod  # noqa: E402
reg_mod.DATA = Path(tmp)
import importlib, flows  # noqa: E402
importlib.reload(flows)

fails = 0
def check(ok, m):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {m}"); fails += 0 if ok else 1

# ---- store ----
steps = [{"op": "goto", "url": "https://ex.com", "browser": True},
         {"op": "act", "action": "fill", "descriptor": {"role": "input", "label": "Search"}, "text": "widgets"},
         {"op": "act", "action": "key", "key": "Enter"}]
flows.save("acme", "search-flow", steps)
loaded = flows.load("acme", "search-flow")
check(loaded and len(loaded["steps"]) == 3, "flow round-trips")
check([f["name"] for f in flows.listing("acme")] == ["search-flow"], "listing shows it")
check(flows.load("globex", "search-flow") is None, "tenant-isolated")
check(flows.delete("acme", "search-flow") and flows.load("acme", "search-flow") is None, "delete works")

# ---- descriptor_of ----
el = {"i": 5, "role": "button", "label": "  Sign In  ", "href": "", "name": "submit", "x": 10, "y": 20}
d = flows.descriptor_of(el)
check(d["role"] == "button" and d["label"] == "  Sign In  " and d["name"] == "submit", "descriptor captured")

# ---- resolve: survives index drift, matches by role+label ----
page = [
    {"i": 1, "role": "link", "label": "Home", "x": 0, "y": 0},
    {"i": 7, "role": "button", "label": "Sign In", "name": "submit", "x": 100, "y": 50},   # moved from i=5 to i=7
    {"i": 8, "role": "button", "label": "Sign Up", "x": 100, "y": 80},
]
m = flows.resolve(d, page)
check(m and m["i"] == 7 and m["x"] == 100, f"re-finds the moved element by role+label (got i={m and m['i']})")

# ---- resolve by href when label changed ----
d2 = {"role": "link", "label": "OLD TEXT", "href": "/pricing", "name": ""}
page2 = [{"i": 2, "role": "link", "label": "Our Pricing", "href": "/pricing", "x": 5, "y": 5}]
check(flows.resolve(d2, page2)["i"] == 2, "falls back to href match when label changed")

# ---- resolve returns None when gone (so replay reports instead of misclicking) ----
check(flows.resolve({"role": "button", "label": "Checkout", "href": "", "name": ""}, page) is None,
      "missing element -> None (replay will report, not misclick)")

# ---- label-contains last resort ----
d3 = {"role": "button", "label": "Sign In", "href": "", "name": ""}
page3 = [{"i": 3, "role": "button", "label": "Sign In with Google", "x": 1, "y": 1}]
check(flows.resolve(d3, page3)["i"] == 3, "label-contains as last resort")

print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
