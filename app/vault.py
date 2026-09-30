"""Login vault: save and reuse per-site browser sessions.

A spawn's storage_state (cookies + localStorage) already persists to disk. The
vault gives it a named front door, scoped per tenant, so an agent can log in
once and reuse that session later or from a fresh spawn.

Cookies are credential-equivalent, so:
- files are written 0600 (owner only),
- if MICROOS_VAULT_KEY is set they are ENCRYPTED at rest (needs `cryptography`;
  MicroOS refuses to store plaintext once a key is set),
- without a key they are stored plaintext at 0600, same posture as the existing
  per-spawn storage, with a one-time warning.

Vault entries never cross tenants.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from registry import DATA

VAULT_DIR = DATA / "vault"
_warned = False


def _fernet():
    key = os.getenv("MICROOS_VAULT_KEY", "").strip()
    if not key:
        return None
    try:
        import base64
        import hashlib

        from cryptography.fernet import Fernet  # noqa: PLC0415
    except ImportError as e:
        raise RuntimeError(
            "MICROOS_VAULT_KEY is set but `cryptography` isn't installed. "
            "Install it, or unset the key to store sessions unencrypted."
        ) from e
    # Any passphrase -> a valid Fernet key.
    digest = hashlib.sha256(key.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _safe(name: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_.-]+", "_", name.strip())[:80].strip("._")
    if not s:
        raise ValueError("empty session name")
    return s


def _tenant_dir(tenant: str) -> Path:
    d = VAULT_DIR / _safe(tenant or "default")
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def save(tenant: str, name: str, storage_state: dict, url: str = "") -> dict:
    global _warned
    f = _fernet()
    entry = {"created": time.time(), "url": url, "storage_state": storage_state}
    raw = json.dumps(entry).encode()
    path = _tenant_dir(tenant) / f"{_safe(name)}.json"
    if f:
        blob = b"FERNET1\n" + f.encrypt(raw)
        path.write_bytes(blob)
    else:
        if not _warned:
            print("[vault] storing sessions UNENCRYPTED (set MICROOS_VAULT_KEY to encrypt)")
            _warned = True
        path.write_bytes(raw)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return {"name": _safe(name), "url": url, "created": entry["created"], "encrypted": bool(f)}


def _read(path: Path) -> dict | None:
    if not path.exists():
        return None
    data = path.read_bytes()
    if data.startswith(b"FERNET1\n"):
        f = _fernet()
        if not f:
            raise RuntimeError(f"{path.name} is encrypted but MICROOS_VAULT_KEY is not set")
        data = f.decrypt(data[len(b"FERNET1\n"):])
    return json.loads(data)


def load(tenant: str, name: str) -> dict | None:
    """Return the saved storage_state dict, or None if there's no such entry."""
    entry = _read(_tenant_dir(tenant) / f"{_safe(name)}.json")
    return entry["storage_state"] if entry else None


def listing(tenant: str) -> list[dict]:
    out = []
    for path in sorted(_tenant_dir(tenant).glob("*.json")):
        try:
            entry = _read(path)
        except Exception:  # noqa: BLE001 - a wrong/rotated key shouldn't hide the name
            entry = None
        out.append({
            "name": path.stem,
            "url": (entry or {}).get("url", ""),
            "created": (entry or {}).get("created"),
            "readable": entry is not None,
        })
    return out


def delete(tenant: str, name: str) -> bool:
    path = _tenant_dir(tenant) / f"{_safe(name)}.json"
    if path.exists():
        path.unlink()
        return True
    return False
