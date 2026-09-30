"""Stealth: make an automated Chromium look like an ordinary one.

Most sites flag automation BEFORE any interaction -- navigator.webdriver, a
missing window.chrome, empty plugins, a HeadlessChrome UA, WebGL that reports a
software renderer. This patches those tells. It is the higher-leverage half of
"looks human"; natural mouse/keyboard (humanize.py) is the rest.

Honest scope: this beats common checks, not top-tier systems (Cloudflare
Turnstile, DataDome fully). It is an arms race, not a cloak. Opt in with
MICROOS_STEALTH=1.

For MicroOS's own spawns the init script is added via Playwright
`context.add_init_script`. Borrowed (CDP-leased) browsers get the launch flags
globally; a client wanting the JS patches too can add its own init script, or
lease with {"stealth": true} to have the gateway inject it.
"""

from __future__ import annotations

import os

# A believable desktop Chrome UA (no "HeadlessChrome").
DEFAULT_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

# Runs before any page script on every navigation.
STEALTH_JS = r"""
(() => {
  const patch = (obj, prop, value) => {
    try { Object.defineProperty(obj, prop, { get: () => value, configurable: true }); } catch (e) {}
  };

  // 1. navigator.webdriver -> false (the single biggest tell)
  patch(Navigator.prototype, 'webdriver', false);

  // 2. window.chrome present, like a real Chrome
  if (!window.chrome) window.chrome = {};
  if (!window.chrome.runtime) window.chrome.runtime = {};

  // 3. plugins / mimeTypes look populated
  const fakePlugins = [
    { name: 'Chrome PDF Plugin', filename: 'internal-pdf-viewer' },
    { name: 'Chrome PDF Viewer', filename: 'mhjfbmdgcfjbbpaeojofohoefgiehjai' },
    { name: 'Native Client', filename: 'internal-nacl-plugin' },
  ];
  patch(Navigator.prototype, 'plugins', Object.freeze(fakePlugins.map((p) => Object.freeze(p))));
  patch(Navigator.prototype, 'languages', Object.freeze(['en-US', 'en']));

  // 4. permissions.query for notifications matches Notification.permission
  try {
    const orig = navigator.permissions.query.bind(navigator.permissions);
    navigator.permissions.query = (p) =>
      p && p.name === 'notifications'
        ? Promise.resolve({ state: Notification.permission, onchange: null })
        : orig(p);
  } catch (e) {}

  // 5. WebGL vendor/renderer -> a real GPU, not SwiftShader/software
  const spoofGL = (proto) => {
    if (!proto) return;
    const getParam = proto.getParameter;
    proto.getParameter = function (p) {
      if (p === 37445) return 'Intel Inc.';               // UNMASKED_VENDOR_WEBGL
      if (p === 37446) return 'Intel Iris OpenGL Engine';  // UNMASKED_RENDERER_WEBGL
      return getParam.call(this, p);
    };
  };
  spoofGL(window.WebGLRenderingContext && WebGLRenderingContext.prototype);
  spoofGL(window.WebGL2RenderingContext && WebGL2RenderingContext.prototype);

  // 6. plausible hardware
  if (navigator.hardwareConcurrency < 4) patch(Navigator.prototype, 'hardwareConcurrency', 8);
  if (!navigator.deviceMemory) patch(Navigator.prototype, 'deviceMemory', 8);
})();
"""


def stealth_enabled() -> bool:
    return os.getenv("MICROOS_STEALTH", "").strip().lower() in ("1", "true", "yes")


def stealth_launch_flags() -> list[str]:
    """Chromium flags that remove automation tells. Safe to always pass when
    stealth is on; they don't change how normal pages behave."""
    if not stealth_enabled():
        return []
    return [
        "--disable-blink-features=AutomationControlled",
        "--disable-features=IsolateOrigins,site-per-process,AutomationControlled",
    ]
