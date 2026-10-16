"""python app/test_profiles.py -- identity profiles: coherence, init js, proxy match, quarantine."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import profiles  # noqa: E402

fails = 0
def check(ok, m):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {m}"); fails += 0 if ok else 1

# ---- every profile is internally coherent ----
for pid in profiles.ids():
    p = profiles.get(pid)
    # platform must agree with the UA family
    ua = p["ua"]
    plat = p["platform"]
    ok = (("Windows" in ua) == (plat == "Win32")) and \
         (("Macintosh" in ua) == (plat == "MacIntel")) and \
         (("Linux" in ua) == (plat == "Linux x86_64"))
    check(ok, f"{pid}: UA family matches navigator.platform ({plat})")
    # locale's region echoes the primary language tag
    check(p["locale"] == p["languages"][0], f"{pid}: locale matches primary language")

# ---- context kwargs are the Playwright-shaped ones ----
p = profiles.get("de-desktop-chrome")
kw = profiles.context_kwargs(p)
check(kw["timezone_id"] == "Europe/Berlin" and kw["locale"] == "de-DE", "context kwargs carry tz + locale")
check("width" in kw["viewport"], "context kwargs carry viewport")

# ---- init js embeds the profile's own values (not hardcoded en-US/Intel) ----
js = profiles.init_js(p)
check('"de-DE"' in js and '"de"' in js, "init js sets the profile's languages")
check("Win32" in js, "init js sets the profile's platform")
check(p["webgl_renderer"] in js, "init js sets the profile's WebGL renderer")
check("webdriver" in js, "init js still hides navigator.webdriver")

# ---- proxy-geo matching ----
pstats = {"proxies": [{"label": "us"}, {"label": "de-frankfurt"}, {"label": "sg"}]}
check(profiles.match_proxy_label(profiles.get("us-desktop-chrome"), pstats) == "us", "us profile -> us proxy")
check(profiles.match_proxy_label(profiles.get("de-desktop-chrome"), pstats) == "de-frankfurt", "de profile -> de-frankfurt proxy (prefix)")
check(profiles.match_proxy_label(profiles.get("in-desktop-chrome"), pstats) is None, "no matching geo -> None (don't exit from the wrong country)")

# ---- quarantine ----
ticks = [1000.0]
q = profiles.Quarantine(cooldown_s=300)
q.now = lambda: ticks[0]
check(q.available("us-desktop-chrome"), "fresh identity is available")
q.report_blocked("us-desktop-chrome")
check(not q.available("us-desktop-chrome"), "blocked identity is quarantined")
check("us-desktop-chrome" in q.stats()["quarantined"], "quarantine stats list the burned id")
check(q.pick(prefer_geo="us") == "us-mac-chrome", "pick skips the burned us id, returns another us one")
ticks[0] += 301
check(q.available("us-desktop-chrome"), "identity recovers after the cooldown")

print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
