"""python app/test_vault.py -- vault save/load/list/delete, tenant scoping, encryption."""
import importlib, os, sys, tempfile
from pathlib import Path

tmp = tempfile.mkdtemp(prefix="vault-test-")
os.environ.pop("MICROOS_VAULT_KEY", None)
sys.path.insert(0, str(Path(__file__).parent))
import registry as reg_mod  # noqa: E402
reg_mod.DATA = Path(tmp)  # redirect vault storage
import vault  # noqa: E402
importlib.reload(vault)

fails = 0
def check(ok, m):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {m}"); fails += 0 if ok else 1

STATE = {"cookies": [{"name": "sid", "value": "sekret", "domain": "ex.com", "path": "/"}],
         "origins": [{"origin": "https://ex.com", "localStorage": [{"name": "t", "value": "1"}]}]}

# ---- save / load / list / delete (plaintext) ----
vault.save("acme", "example-login", STATE, "https://ex.com/app")
loaded = vault.load("acme", "example-login")
check(loaded == STATE, "round-trips the storage_state")
names = [e["name"] for e in vault.listing("acme")]
check(names == ["example-login"], f"listing shows the saved session ({names})")
check(vault.listing("acme")[0]["url"] == "https://ex.com/app", "listing keeps the url")

# ---- tenant isolation ----
check(vault.load("globex", "example-login") is None, "another tenant can't load acme's session")
vault.save("globex", "example-login", {"cookies": [], "origins": []}, "")
check(len(vault.listing("acme")) == 1 and len(vault.listing("globex")) == 1, "same name under two tenants stays separate")

# ---- file perms + not plaintext-readable when encrypted ----
plain_file = Path(tmp) / "vault" / "acme" / "example-login.json"
check(oct(plain_file.stat().st_mode)[-3:] == "600", "plaintext file is 0600")
check(b"sekret" in plain_file.read_bytes(), "plaintext really is plaintext (documented posture)")

# ---- delete ----
check(vault.delete("acme", "example-login") and vault.load("acme", "example-login") is None, "delete removes it")
check(not vault.delete("acme", "nope"), "deleting a missing session is False")

# ---- name sanitisation (no path traversal) ----
vault.save("acme", "../../etc/passwd", STATE)
escaped = list((Path(tmp) / "vault" / "acme").glob("*.json"))
check(all(".." not in f.name for f in escaped), "dangerous names are sanitised, no traversal")

# ---- encryption round-trip (only if cryptography is present) ----
try:
    import cryptography  # noqa: F401
    os.environ["MICROOS_VAULT_KEY"] = "a-strong-passphrase"
    vault.save("acme", "enc-login", STATE, "https://ex.com")
    enc_file = Path(tmp) / "vault" / "acme" / "enc-login.json"
    check(enc_file.read_bytes().startswith(b"FERNET1\n") and b"sekret" not in enc_file.read_bytes(), "encrypted at rest, no plaintext cookie")
    check(vault.load("acme", "enc-login") == STATE, "decrypts back to the original with the key")
    os.environ.pop("MICROOS_VAULT_KEY")
    listed = {e["name"]: e["readable"] for e in vault.listing("acme")}
    check(listed.get("enc-login") is False, "without the key, an encrypted entry lists but is unreadable")
except ImportError:
    print("  SKIP  encryption (cryptography not installed)")

print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
