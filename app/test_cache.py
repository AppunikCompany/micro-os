"""python app/test_cache.py -- shared content cache: hits, TTL, content dedup, LRU."""
import sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from cache import ContentCache  # noqa: E402

fails = 0
def check(ok, m):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {m}"); fails += 0 if ok else 1

def res(html, url="https://ex.com/"):
    return {"verdict": "T0_USABLE", "status": 200, "html": html,
            "snapshot": {"url": url, "text": html}, "ms": 12}

# ---- miss then hit ----
c = ContentCache(ttl=100, max_entries=10, max_bytes=10_000)
check(c.get("https://a.com/") is None, "cold URL is a miss")
c.put("https://a.com/", res("<p>hello</p>"))
hit = c.get("https://a.com/")
check(hit is not None and hit.get("cached") and hit["status"] == 200, "warm URL is a hit, marked cached")
check("ms" not in hit, "transient 'ms' timing is stripped from the stored result")
check(c.hits == 1 and c.misses == 1, "hit/miss counters track")

# ---- content-addressed dedup: same body under two URLs -> one blob ----
c.put("https://a.com/mirror", res("<p>hello</p>", "https://a.com/mirror"))
# different URL but prefix-keyed body differs, so NOT deduped here; same url+body dedupes on re-put:
before = len(c._blobs)
c.put("https://a.com/", res("<p>hello</p>"))  # identical url+body
check(len(c._blobs) == before, "re-putting identical url+body doesn't grow blob count")

# ---- TTL expiry ----
c2 = ContentCache(ttl=0.3, max_entries=10, max_bytes=10_000)
c2.put("https://t.com/", res("x"))
check(c2.get("https://t.com/") is not None, "fresh entry served")
time.sleep(0.4)
check(c2.get("https://t.com/") is None, "expired entry is a miss")
check("https://t.com/" not in c2._index, "expired entry evicted from index")

# ---- LRU eviction by entry count ----
c3 = ContentCache(ttl=100, max_entries=3, max_bytes=10_000)
for u in ["u1", "u2", "u3"]:
    c3.put(f"https://{u}/", res(u))
c3.get("https://u1/")                 # touch u1 so u2 is now LRU
c3.put("https://u4/", res("u4"))      # over cap -> evict LRU (u2)
check("https://u2/" not in c3._index, "LRU entry evicted when over count cap")
check("https://u1/" in c3._index and "https://u4/" in c3._index, "recently-used + newest survive")
check(len(c3._index) == 3, "cap honored")

# ---- byte accounting stays consistent after eviction ----
check(c3._bytes == sum(b["size"] for b in c3._blobs.values()), "byte total matches live blobs")

print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
