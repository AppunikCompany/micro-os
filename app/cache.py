"""Shared content cache for the fast tier.

Many spawns fetch the same pages -- a shared product listing, a docs site, a
pricing page polled by a dozen watches. Fetching each one once and serving the
rest from memory turns repeated reads into ~0 ms and saves the bandwidth.

Content-addressed: the page body is stored once per sha256(body), and every URL
that returns those identical bytes points at the same blob. A CDN serving the
same asset under many URLs costs one copy, not many.

Shared across tenants on purpose: the fast tier sends no credentials, so a
cached public page is the same page for everyone. A fetch that carries cookies
is personalized and is never cached or served from cache.
"""

from __future__ import annotations

import hashlib
import os
import time
from collections import OrderedDict

ENABLED = os.getenv("MICROOS_CACHE", "1").strip().lower() not in ("0", "false", "no")
TTL = float(os.getenv("MICROOS_CACHE_TTL", "60"))
MAX_ENTRIES = int(os.getenv("MICROOS_CACHE_ENTRIES", "500"))
MAX_BYTES = int(os.getenv("MICROOS_CACHE_BYTES", str(64 * 1024 * 1024)))


class ContentCache:
    def __init__(self, ttl: float = TTL, max_entries: int = MAX_ENTRIES, max_bytes: int = MAX_BYTES):
        self.ttl = ttl
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        # url -> (expires, body_hash). LRU by insertion/access order.
        self._index: OrderedDict[str, tuple[float, str]] = OrderedDict()
        # body_hash -> {"result": dict, "size": int, "refs": int}
        self._blobs: dict[str, dict] = {}
        self._bytes = 0
        self.hits = 0
        self.misses = 0

    def get(self, url: str) -> dict | None:
        ent = self._index.get(url)
        if not ent:
            self.misses += 1
            return None
        expires, h = ent
        if time.time() >= expires:
            self._evict_url(url)
            self.misses += 1
            return None
        self._index.move_to_end(url)
        self.hits += 1
        # Hand back a shallow copy so a caller mutating its result (e.g. adding
        # ms) can't corrupt the shared entry.
        res = dict(self._blobs[h]["result"])
        res["cached"] = True
        return res

    def put(self, url: str, result: dict) -> None:
        body = result.get("html")
        if body is None:
            # Key on the snapshot text when the raw HTML wasn't requested.
            body = (result.get("snapshot") or {}).get("text", "")
        h = hashlib.sha256((url + "\n" + body).encode("utf-8", "replace")).hexdigest()
        size = len(body.encode("utf-8", "replace"))
        if size > self.max_bytes:
            return  # a single page bigger than the whole budget: don't cache it
        if url in self._index:
            self._evict_url(url)
        stored = {k: v for k, v in result.items() if k != "ms"}
        blob = self._blobs.get(h)
        if blob:
            blob["refs"] += 1
        else:
            self._blobs[h] = {"result": stored, "size": size, "refs": 1}
            self._bytes += size
        self._index[url] = (time.time() + self.ttl, h)
        self._index.move_to_end(url)
        self._enforce()

    def _evict_url(self, url: str) -> None:
        ent = self._index.pop(url, None)
        if not ent:
            return
        h = ent[1]
        blob = self._blobs.get(h)
        if not blob:
            return
        blob["refs"] -= 1
        if blob["refs"] <= 0:
            self._bytes -= blob["size"]
            self._blobs.pop(h, None)

    def _enforce(self) -> None:
        while self._index and (len(self._index) > self.max_entries or self._bytes > self.max_bytes):
            oldest = next(iter(self._index))
            self._evict_url(oldest)

    def clear(self) -> None:
        self._index.clear()
        self._blobs.clear()
        self._bytes = 0

    def stats(self) -> dict:
        total = self.hits + self.misses
        return {
            "enabled": ENABLED,
            "entries": len(self._index),
            "blobs": len(self._blobs),
            "bytes": self._bytes,
            "hits": self.hits,
            "misses": self.misses,
            "hit_rate": round(self.hits / total, 3) if total else 0.0,
            "ttl_s": self.ttl,
        }


# Process-wide shared cache.
_cache = ContentCache()


def get(url: str) -> dict | None:
    return _cache.get(url) if ENABLED else None


def put(url: str, result: dict) -> None:
    if ENABLED:
        _cache.put(url, result)


def stats() -> dict:
    return _cache.stats()


def clear() -> None:
    _cache.clear()
