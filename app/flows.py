"""Record & replay: compile an agent's one-time exploration into a fast flow.

An agent spends tokens and round-trips figuring out a task once (go here, click
that, fill this, extract). Record those high-level steps as a named flow, then
replay them with NO LLM in the loop -- fast and cheap for anything repeated.

A flow is a list of steps: goto / act. Click/fill steps also
record a DESCRIPTOR of the element (role + label) so replay can re-find it on
the current page even if its index shifted -- flows survive small drift. When a
descriptor no longer matches, the step reports it instead of clicking the wrong
thing.

Flows are stored per tenant (like the vault) and, because a fill step can carry
typed text, are encrypted at rest with MICROOS_VAULT_KEY exactly as the vault is.
Password fields are never recorded: the step is marked `secret` and the text is
supplied at replay time (`vars`, keyed by the field's label), so it never touches
disk. Executing a flow is done by main.py, which owns the browser; this module is the store + the step model +
the recorder + the pure descriptor matcher.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

import vault
from registry import DATA

FLOWS_DIR = DATA / "flows"


def _safe(name: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_.-]+", "_", name.strip())[:80].strip("._")
    if not s:
        raise ValueError("empty name")
    return s


def _dir(tenant: str) -> Path:
    d = FLOWS_DIR / _safe(tenant or "default")
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


class Recorder:
    """Accumulates the steps performed on a spawn, until saved as a flow."""

    def __init__(self) -> None:
        self.steps: list[dict] = []

    def record(self, op: str, **args) -> None:
        self.steps.append({"op": op, **args})


def save(tenant: str, name: str, steps: list[dict]) -> dict:
    flow = {"name": _safe(name), "created": time.time(), "steps": steps}
    path = _dir(tenant) / f"{_safe(name)}.json"
    blob, encrypted = vault.seal(json.dumps(flow, indent=2).encode(), "flows")
    vault.write_private(path, blob)
    return {"name": flow["name"], "steps": len(steps), "created": flow["created"],
            "encrypted": encrypted}


def load(tenant: str, name: str) -> dict | None:
    path = _dir(tenant) / f"{_safe(name)}.json"
    if not path.exists():
        return None
    return json.loads(vault.unseal(path.read_bytes(), path.name))


def listing(tenant: str) -> list[dict]:
    out = []
    for path in sorted(_dir(tenant).glob("*.json")):
        try:
            f = json.loads(vault.unseal(path.read_bytes(), path.name))
            out.append({"name": path.stem, "steps": len(f.get("steps", [])), "created": f.get("created")})
        except Exception:  # noqa: BLE001
            out.append({"name": path.stem, "steps": None, "created": None})
    return out


def delete(tenant: str, name: str) -> bool:
    path = _dir(tenant) / f"{_safe(name)}.json"
    if path.exists():
        path.unlink()
        return True
    return False


def descriptor_of(element: dict) -> dict:
    """A stable-ish handle for a page element, recorded with a click/fill step."""
    return {
        "role": element.get("role", ""),
        "label": (element.get("label", "") or "")[:120],
        "href": element.get("href", "") or "",
        "name": element.get("name", "") or "",
    }


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def resolve(descriptor: dict, elements: list[dict]) -> dict | None:
    """Re-find the element a recorded step refers to, on the current page.

    Prefers an exact role+label match, then href/name, then label contains.
    Returns the element (with its current x/y/i) or None if nothing matches.
    """
    role = descriptor.get("role", "")
    label = _norm(descriptor.get("label", ""))
    href = descriptor.get("href", "")
    nm = descriptor.get("name", "")

    def same_role(e):
        return not role or e.get("role") == role

    # 1. exact role + label
    for e in elements:
        if same_role(e) and _norm(e.get("label", "")) == label and label:
            return e
    # 2. href or name match (links / inputs)
    for e in elements:
        if href and e.get("href") == href:
            return e
        if nm and e.get("name") == nm and same_role(e):
            return e
    # 3. label contains (last resort, same role)
    if label:
        for e in elements:
            if same_role(e) and label in _norm(e.get("label", "")):
                return e
    return None
