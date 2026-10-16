"""Usage tracking + billing estimate, per tenant.

Every billable thing a tenant does -- open a page, run a browser action, read a
page on the fast tier, run the agent loop -- is counted into a monthly bucket on
disk, so counts survive restarts and can be summed for an invoice. A rate card
(defaults, overridable by env) turns counts into an estimated cost.

Buckets are plain JSON per tenant per month under DATA/usage, 0600. This is
metering for billing and a dashboard, not an audit log: it stores counts, never
the URLs or content a tenant touched.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from registry import DATA

USAGE_DIR = DATA / "usage"

# What each metered event costs, in whatever currency the operator prices in.
# Defaults are illustrative; override per deployment.
RATE_CARD = {
    "page_opens": float(os.getenv("MICROOS_RATE_PAGE_OPEN", "0.0")),
    "browser_opens": float(os.getenv("MICROOS_RATE_BROWSER_OPEN", "0.002")),
    "actions": float(os.getenv("MICROOS_RATE_ACTION", "0.0005")),
    "reads": float(os.getenv("MICROOS_RATE_READ", "0.0002")),
    "agent_runs": float(os.getenv("MICROOS_RATE_AGENT_RUN", "0.01")),
    "agent_steps": float(os.getenv("MICROOS_RATE_AGENT_STEP", "0.001")),
}
METRICS = tuple(RATE_CARD.keys())

_lock = threading.Lock()


def _safe(name: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_.-]+", "_", (name or "").strip())[:80].strip("._")
    return s or "default"


def _month() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def _path(tenant: str, month: str) -> Path:
    d = USAGE_DIR / _safe(tenant)
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d / f"{month}.json"


def _read(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except Exception:  # noqa: BLE001
        return {}


def record(tenant: str, metric: str, n: int = 1) -> None:
    """Add n to a tenant's count of `metric` for the current month."""
    if metric not in RATE_CARD or n <= 0:
        return
    month = _month()
    path = _path(tenant, month)
    with _lock:
        data = _read(path)
        data[metric] = int(data.get(metric, 0)) + int(n)
        data["updated"] = time.time()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(path)


def _cost(counts: dict) -> float:
    return round(sum(RATE_CARD[m] * int(counts.get(m, 0)) for m in RATE_CARD), 6)


def summary(tenant: str, month: str | None = None) -> dict:
    month = month or _month()
    counts = _read(_path(tenant, month))
    metered = {m: int(counts.get(m, 0)) for m in METRICS}
    return {"tenant": _safe(tenant), "month": month, "counts": metered,
            "estimated_cost": _cost(metered)}


def all_summary(month: str | None = None) -> dict:
    month = month or _month()
    base = USAGE_DIR
    tenants = sorted(d.name for d in base.iterdir() if d.is_dir()) if base.exists() else []
    rows = [summary(t, month) for t in tenants]
    totals = {m: sum(r["counts"][m] for r in rows) for m in METRICS}
    return {"month": month, "rate_card": RATE_CARD, "tenants": rows,
            "totals": {"counts": totals, "estimated_cost": _cost(totals)}}
