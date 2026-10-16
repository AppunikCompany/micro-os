"""python app/test_fork.py -- state forking: one saved session seeds N independent spawns.

preload_session + _storage_for is the heart of forking: each spawn must get its
own on-disk copy of the storage_state so forks diverge without touching each other.
No browser is launched here.
"""
import json, os, sys, tempfile
from pathlib import Path

tmp = tempfile.mkdtemp(prefix="fork-test-")
sys.path.insert(0, str(Path(__file__).parent))
import registry as reg_mod  # noqa: E402

reg_mod.DATA = Path(tmp)
reg_mod.PROFILES = Path(tmp) / "profiles"
reg_mod.PROFILES.mkdir(parents=True, exist_ok=True)
from browser_pool import BrowserPool  # noqa: E402

fails = 0
def check(ok, m):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {m}"); fails += 0 if ok else 1

reg = reg_mod.Registry(Path(tmp) / "reg.db")
pool = BrowserPool(reg, max_contexts=2)

STATE = {"cookies": [{"name": "sid", "value": "secret123", "domain": "ex.com", "path": "/"}],
         "origins": []}

ids = reg.bulk_create(3, "fork")
for sid in ids:
    pool.preload_session(sid, STATE)

# every forked spawn starts from the same identity...
loaded = [json.loads((reg_mod.PROFILES / sid / "storage_state.json").read_text()) for sid in ids]
check(all(s == STATE for s in loaded), "all 3 forks seeded with the saved session")

# ...but each has its OWN copy -- mutating one must not touch the others.
first = reg_mod.PROFILES / ids[0] / "storage_state.json"
first.write_text(json.dumps({"cookies": [], "origins": []}))
others = [json.loads((reg_mod.PROFILES / sid / "storage_state.json").read_text()) for sid in ids[1:]]
check(all(s == STATE for s in others), "forks are independent copies, not shared state")

# a fork with no session seeds nothing (fresh spawn stays fresh).
fresh = reg.create("plain")
check(pool._storage_for(fresh) is None, "a spawn with no preload has no stored session")

print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
