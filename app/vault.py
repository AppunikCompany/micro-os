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


_MAGIC = b"FERNET1\n"


def seal(raw: bytes, what: str = "sessions") -> tuple[bytes, bool]:
    """Encrypt `raw` when MICROOS_VAULT_KEY is set. Returns (blob, encrypted).
    Shared by anything credential-bearing that lands on disk (vault, flows)."""
    global _warned
    f = _fernet()
    if f:
        return _MAGIC + f.encrypt(raw), True
    if not _warned:
        print(f"[vault] storing {what} UNENCRYPTED (set MICROOS_VAULT_KEY to encrypt)")
        _warned = True
    return raw, False


def unseal(data: bytes, name: str = "entry") -> bytes:
    """Inverse of seal(). Plaintext files pass through, so enabling a key later
    doesn't strand existing entries; they're re-encrypted on next write."""
    if not data.startswith(_MAGIC):
        return data
    f = _fernet()
    if not f:
        raise RuntimeError(f"{name} is encrypted but MICROOS_VAULT_KEY is not set")
    return f.decrypt(data[len(_MAGIC):])


def write_private(path: Path, blob: bytes) -> None:
    """Atomic 0600 write: a crash mid-write can't leave a truncated file."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(blob)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)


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
    entry = {"created": time.time(), "url": url, "storage_state": storage_state}
    path = _tenant_dir(tenant) / f"{_safe(name)}.json"
    blob, encrypted = seal(json.dumps(entry).encode())
    write_private(path, blob)
    return {"name": _safe(name), "url": url, "created": entry["created"], "encrypted": encrypted}


def _read(path: Path) -> dict | None:
    if not path.exists():
        return None
    return json.loads(unseal(path.read_bytes(), path.name))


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
