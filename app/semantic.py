"""Agent-readable page projection.

The MicroOS agent-readable interface, rendered from a real
Chromium DOM instead of a hand-rolled one. The agent reads this, not
screenshots: it is precise, and it costs ~1% of the tokens a screenshot does.

    [1] input  "Username or email"  #login_field
    [2] button "Sign in"            form=login
"""

from __future__ import annotations

# Collected in-page so we see computed visibility, not just markup.
COLLECT_JS = r"""
() => {
  const SEL = 'a[href],button,input,select,textarea,[role=button],[role=link],' +
              '[role=textbox],[role=checkbox],[role=tab],[onclick],[contenteditable=true]';
  const visible = (el) => {
    const s = getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden' || +s.opacity === 0) return false;
    if (el.getAttribute('aria-hidden') === 'true') return false;
    const r = el.getBoundingClientRect();
    return r.width > 1 && r.height > 1;
  };
  const label = (el) => {
    const cands = [
      el.getAttribute('aria-label'),
      el.getAttribute('placeholder'),
      el.labels && el.labels[0] && el.labels[0].innerText,
      el.innerText, el.value, el.getAttribute('title'),
      el.getAttribute('name'), el.getAttribute('alt'),
    ];
    for (const c of cands) {
      const t = (c || '').trim().replace(/\s+/g, ' ');
      if (t) return t.slice(0, 120);
    }
    return '';
  };
  const role = (el) => {
    const r = el.getAttribute('role');
    if (r) return r;
    const t = el.tagName.toLowerCase();
    if (t === 'a') return 'link';
    if (t === 'input') {
      const ty = (el.type || 'text').toLowerCase();
      if (ty === 'submit' || ty === 'button') return 'button';
      if (ty === 'checkbox' || ty === 'radio') return ty;
      return 'input';
    }
    if (t === 'select' || t === 'textarea') return 'input';
    return t === 'button' ? 'button' : 'control';
  };

  const out = [];
  let i = 0;
  for (const el of document.querySelectorAll(SEL)) {
    if (!visible(el)) continue;
    if (el.disabled) continue;
    const r = el.getBoundingClientRect();
    const rec = {
      i: ++i,
      role: role(el),
      label: label(el),
      type: (el.type || '').toLowerCase(),
      href: el.getAttribute('href') || '',
      id: el.id || '',
      name: el.getAttribute('name') || '',
      form: (el.form && (el.form.id || el.form.name)) || '',
      x: Math.round(r.x + r.width / 2),
      y: Math.round(r.y + r.height / 2),
      inView: r.top >= 0 && r.top < innerHeight,
    };
    if (!rec.label && !rec.href) continue;   // unnameable: the agent can't ask for it
    out.push(rec);
    if (i >= 300) break;                      // hard cap; we report truncation
  }

  const clone = document.body.cloneNode(true);
  clone.querySelectorAll('script,style,noscript,svg,template').forEach(n => n.remove());
  const text = (clone.innerText || '').replace(/\s+/g, ' ').trim();

  return {
    url: location.href,
    title: document.title,
    text: text.slice(0, 12000),
    textLen: text.length,
    elements: out,
    truncated: out.length >= 300,
  };
}
"""


async def snapshot(page) -> dict:
    """Project a live Chromium page into the agent-readable form."""
    return await page.evaluate(COLLECT_JS)


async def snapshot_settled(page, timeout: float = 6.0) -> dict:
    """Snapshot once the page has actually rendered.

    `domcontentloaded` fires before a React/Vue app mounts, so an immediate
    snapshot of an SPA returns an empty element list -- the agent would
    conclude the page has no controls and give up. Wait for the network to
    quiet, then poll until controls appear.
    """
    import asyncio

    try:
        await page.wait_for_load_state("networkidle", timeout=int(timeout * 1000))
    except Exception:  # noqa: BLE001 - chatty pages never go idle; poll anyway
        pass

    async def _snap_safe():
        # A click/submit can navigate while we evaluate, destroying the context
        # mid-call. That's not a failure -- wait for the new document, then retry.
        for _ in range(3):
            try:
                return await snapshot(page)
            except Exception as e:  # noqa: BLE001
                if "context was destroyed" not in str(e) and "navigation" not in str(e):
                    raise
                try:
                    await page.wait_for_load_state("domcontentloaded", timeout=int(timeout * 1000))
                except Exception:  # noqa: BLE001
                    pass
        return await snapshot(page)

    snap = await _snap_safe()
    deadline = asyncio.get_running_loop().time() + timeout
    while not snap["elements"] and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.4)
        snap = await _snap_safe()
    return snap


def render(snap: dict, max_elements: int = 120, with_text: bool = True) -> str:
    """Format a snapshot as the text an agent actually reads."""
    lines = [
        f"url: {snap['url']}",
        f"title: {snap.get('title', '')}",
        f"truncated: {str(snap.get('truncated', False)).lower()}",
        "",
    ]
    for e in snap.get("elements", [])[:max_elements]:
        bits = [f"[{e['i']}]", f"{e['role']:<8}", f'"{e["label"]}"' if e["label"] else '""']
        if e["type"] in ("password", "email", "checkbox", "radio"):
            bits.append(f"({e['type']})")
        if e["id"]:
            bits.append(f"#{e['id']}")
        elif e["name"]:
            bits.append(f"name={e['name']}")
        if e["role"] == "link" and e["href"]:
            bits.append(f"-> {e['href'][:70]}")
        if e["form"]:
            bits.append(f"form={e['form']}")
        if not e.get("inView", True):
            bits.append("(offscreen)")
        lines.append("  ".join(bits))

    if with_text and snap.get("text"):
        lines += ["", "--- text ---", snap["text"][:4000]]
    return "\n".join(lines)
