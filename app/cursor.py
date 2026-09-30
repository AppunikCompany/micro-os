"""A synthetic cursor for the watch view.

Headless Chromium draws no pointer. But MicroOS's mouse moves DO dispatch real
mousemove/mousedown events in the page, so an injected overlay can render a dot
that follows them -- and a human watching the screencast sees the cursor move,
hover and click. Purely cosmetic (position:fixed, pointer-events:none); it never
intercepts input. Enable with MICROOS_CURSOR=1.
"""

from __future__ import annotations

import os

CURSOR_JS = r"""
(() => {
  const draw = () => {
    if (document.getElementById('__microos_cursor')) return;
    const c = document.createElement('div');
    c.id = '__microos_cursor';
    c.style.cssText =
      'position:fixed;top:0;left:0;width:18px;height:18px;z-index:2147483647;' +
      'pointer-events:none;margin:-2px 0 0 -2px;transition:transform .04s linear;' +
      'background:no-repeat center/contain;' +
      "background-image:url('data:image/svg+xml;utf8," +
      encodeURIComponent(
        '<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 24 24\">' +
        '<path d=\"M4 2 L4 20 L9 15 L12 22 L15 21 L12 14 L19 14 Z\" ' +
        'fill=\"black\" stroke=\"white\" stroke-width=\"1.5\"/></svg>') + "');";
    (document.body || document.documentElement).appendChild(c);
    let x = window.innerWidth / 2, y = window.innerHeight / 2;
    const move = (e) => { x = e.clientX; y = e.clientY; c.style.transform = `translate(${x}px,${y}px)`; };
    addEventListener('mousemove', move, true);
    addEventListener('pointermove', move, true);
    const flash = () => {
      c.animate([{ transform: `translate(${x}px,${y}px) scale(1)` },
                 { transform: `translate(${x}px,${y}px) scale(0.6)` },
                 { transform: `translate(${x}px,${y}px) scale(1)` }], { duration: 180 });
    };
    addEventListener('mousedown', flash, true);
  };
  if (document.readyState === 'loading') addEventListener('DOMContentLoaded', draw);
  else draw();
})();
"""


def cursor_enabled() -> bool:
    return os.getenv("MICROOS_CURSOR", "").strip().lower() in ("1", "true", "yes")
