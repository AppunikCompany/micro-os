"""Coherent identity profiles.

A believable browser isn't one spoofed value -- it's a set that agrees with
itself. A UA that says Windows with a MacIntel platform, en-US languages on a
Berlin IP, or a Europe/Berlin timezone with an America proxy: each mismatch is
a cheap tell. A profile bundles a UA, platform, languages, locale, timezone,
viewport and WebGL identity that all belong to the same plausible machine, and
names the geo its traffic should exit from so it can be paired with a matching
proxy.

Profiles are static, self-consistent presets -- not random per-field noise,
which tends to produce impossible combinations. Pick one and everything lines
up. When an identity gets burned (a site blocks it), quarantine it for a cooldown
so the next spawn reaches for a fresh one instead.

This does not defeat top-tier fingerprinting (canvas/audio entropy, TLS/JA3,
behavioral models). It removes the coarse contradictions that get an automated
browser flagged before it does anything. Opt in by giving a spawn a profile.
"""

from __future__ import annotations

import os
import time

# Each profile is one coherent machine. geo is an ISO-ish region tag used to
# match a proxy whose label names the same region.
PROFILES: dict[str, dict] = {
    "us-desktop-chrome": {
        "geo": "us",
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "platform": "Win32",
        "languages": ["en-US", "en"],
        "locale": "en-US",
        "timezone": "America/New_York",
        "viewport": {"width": 1280, "height": 800},
        "webgl_vendor": "Google Inc. (NVIDIA)",
        "webgl_renderer": "ANGLE (NVIDIA, NVIDIA GeForce GTX 1660 Direct3D11 vs_5_0 ps_5_0, D3D11)",
        "hardware_concurrency": 8,
        "device_memory": 8,
    },
    "us-mac-chrome": {
        "geo": "us",
        "ua": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "platform": "MacIntel",
        "languages": ["en-US", "en"],
        "locale": "en-US",
        "timezone": "America/Los_Angeles",
        "viewport": {"width": 1440, "height": 900},
        "webgl_vendor": "Google Inc. (Apple)",
        "webgl_renderer": "ANGLE (Apple, Apple M1, OpenGL 4.1)",
        "hardware_concurrency": 8,
        "device_memory": 8,
    },
    "gb-desktop-chrome": {
        "geo": "gb",
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "platform": "Win32",
        "languages": ["en-GB", "en"],
        "locale": "en-GB",
        "timezone": "Europe/London",
        "viewport": {"width": 1366, "height": 768},
        "webgl_vendor": "Google Inc. (Intel)",
        "webgl_renderer": "ANGLE (Intel, Intel(R) UHD Graphics 630 Direct3D11 vs_5_0 ps_5_0, D3D11)",
        "hardware_concurrency": 4,
        "device_memory": 8,
    },
    "de-desktop-chrome": {
        "geo": "de",
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "platform": "Win32",
        "languages": ["de-DE", "de", "en"],
        "locale": "de-DE",
        "timezone": "Europe/Berlin",
        "viewport": {"width": 1536, "height": 864},
        "webgl_vendor": "Google Inc. (Intel)",
        "webgl_renderer": "ANGLE (Intel, Intel(R) UHD Graphics 630 Direct3D11 vs_5_0 ps_5_0, D3D11)",
        "hardware_concurrency": 8,
        "device_memory": 16,
    },
    "in-desktop-chrome": {
        "geo": "in",
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "platform": "Win32",
        "languages": ["en-IN", "en", "hi"],
        "locale": "en-IN",
        "timezone": "Asia/Kolkata",
        "viewport": {"width": 1366, "height": 768},
        "webgl_vendor": "Google Inc. (Intel)",
        "webgl_renderer": "ANGLE (Intel, Intel(R) UHD Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)",
        "hardware_concurrency": 4,
        "device_memory": 8,
    },
    "linux-desktop-chrome": {
        "geo": "us",
        "ua": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "platform": "Linux x86_64",
        "languages": ["en-US", "en"],
        "locale": "en-US",
        "timezone": "America/Chicago",
        "viewport": {"width": 1280, "height": 800},
        "webgl_vendor": "Google Inc. (Intel)",
        "webgl_renderer": "ANGLE (Intel, Mesa Intel(R) UHD Graphics (CML GT2), OpenGL 4.6)",
        "hardware_concurrency": 8,
        "device_memory": 8,
    },
}


def get(profile_id: str) -> dict | None:
    p = PROFILES.get(profile_id)
    return {"id": profile_id, **p} if p else None


def ids() -> list[str]:
    return list(PROFILES)


def context_kwargs(p: dict) -> dict:
    """Playwright new_context kwargs that match the profile."""
    return {
        "user_agent": p["ua"],
        "locale": p["locale"],
        "timezone_id": p["timezone"],
        "viewport": p["viewport"],
    }


def init_js(p: dict) -> str:
    """A stealth init script whose spoofed values match this profile, so the
    JS-visible fingerprint agrees with the HTTP headers and context settings."""
    import json

    return (
        "(() => {\n"
        "  const patch = (o,k,v)=>{try{Object.defineProperty(o,k,{get:()=>v,configurable:true});}catch(e){}};\n"
        "  patch(Navigator.prototype,'webdriver',false);\n"
        "  if(!window.chrome) window.chrome={}; if(!window.chrome.runtime) window.chrome.runtime={};\n"
        "  const plugins=[{name:'Chrome PDF Plugin',filename:'internal-pdf-viewer'},"
        "{name:'Chrome PDF Viewer',filename:'mhjfbmdgcfjbbpaeojofohoefgiehjai'},"
        "{name:'Native Client',filename:'internal-nacl-plugin'}];\n"
        "  patch(Navigator.prototype,'plugins',Object.freeze(plugins.map(p=>Object.freeze(p))));\n"
        f"  patch(Navigator.prototype,'languages',Object.freeze({json.dumps(p['languages'])}));\n"
        f"  patch(Navigator.prototype,'platform',{json.dumps(p['platform'])});\n"
        f"  patch(Navigator.prototype,'hardwareConcurrency',{int(p['hardware_concurrency'])});\n"
        f"  patch(Navigator.prototype,'deviceMemory',{int(p['device_memory'])});\n"
        "  try{const q=navigator.permissions.query.bind(navigator.permissions);"
        "navigator.permissions.query=(p)=>p&&p.name==='notifications'"
        "?Promise.resolve({state:Notification.permission,onchange:null}):q(p);}catch(e){}\n"
        "  const gl=(proto)=>{if(!proto)return;const g=proto.getParameter;proto.getParameter=function(x){"
        f"if(x===37445)return {json.dumps(p['webgl_vendor'])};"
        f"if(x===37446)return {json.dumps(p['webgl_renderer'])};"
        "return g.call(this,x);};};\n"
        "  gl(window.WebGLRenderingContext&&WebGLRenderingContext.prototype);\n"
        "  gl(window.WebGL2RenderingContext&&WebGL2RenderingContext.prototype);\n"
        "})();\n"
    )


def match_proxy_label(p: dict, proxy_stats: dict) -> str | None:
    """Pick the configured proxy whose label names the profile's geo, so the
    exit IP's country matches the identity. Returns None if none matches."""
    geo = (p.get("geo") or "").lower()
    if not geo:
        return None
    for entry in proxy_stats.get("proxies", []):
        label = str(entry.get("label", "")).lower()
        if label == geo or label.startswith(geo + "-") or label.startswith(geo):
            return entry["label"]
    return None


class Quarantine:
    """Burned identities: when a site blocks a profile, cool it off so the next
    spawn doesn't reuse an IP+fingerprint the site has already flagged."""

    def __init__(self, cooldown_s: float | None = None) -> None:
        self.cooldown_s = cooldown_s if cooldown_s is not None else float(
            os.getenv("MICROOS_IDENTITY_COOLDOWN_S", "900") or 900
        )
        self._until: dict[str, float] = {}
        self.now = time.monotonic

    def report_blocked(self, profile_id: str) -> None:
        self._until[profile_id] = self.now() + self.cooldown_s

    def available(self, profile_id: str) -> bool:
        return self._until.get(profile_id, 0.0) <= self.now()

    def pick(self, prefer_geo: str | None = None) -> str | None:
        """A profile that isn't quarantined, preferring one in a given geo."""
        candidates = [pid for pid in PROFILES if self.available(pid)]
        if not candidates:
            return None
        if prefer_geo:
            geo = prefer_geo.lower()
            for pid in candidates:
                if PROFILES[pid]["geo"] == geo:
                    return pid
        return candidates[0]

    def stats(self) -> dict:
        now = self.now()
        return {
            "cooldown_s": self.cooldown_s,
            "quarantined": sorted(pid for pid, t in self._until.items() if t > now),
        }
