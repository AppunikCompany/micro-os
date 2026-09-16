"""Per-spawn Python REPL.

A spawn's Python is a *namespace*, not a process: ~50 KB of pickled variables
on disk, rehydrated on use. That is what lets 200 boxes coexist in 2 GB.

The contract to remember:

    Your variables survive. Your handles get rebound.

`df`, `totals`, `api_key` are pickled and restored. `page`, open sockets and
DB connections are not -- `page` is freshly bound to your spawn's browser
context on every execution.

Code runs in the service's event loop so that `await page.click(...)` works
naturally. A wall-clock timeout bounds each run; note that a synchronous busy
loop (`while True: pass`) cannot be interrupted by it -- use `await` in loops,
or hand heavy work to `offload()`.
"""

from __future__ import annotations

import ast
import asyncio
import io
import traceback
from concurrent.futures import ProcessPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from typing import Any

import cloudpickle

# Bound fresh each run; never pickled.
EPHEMERAL = {
    "page", "browser", "shared", "spawn", "goto", "read", "click", "type_text",
    "offload", "fetch_fast", "__builtins__",
}

_CPU_POOL: ProcessPoolExecutor | None = None


def cpu_pool() -> ProcessPoolExecutor:
    """Lazily created. Only pay for worker processes if someone offloads."""
    global _CPU_POOL
    if _CPU_POOL is None:
        _CPU_POOL = ProcessPoolExecutor(max_workers=2)
    return _CPU_POOL


def dump_ns(ns: dict) -> bytes:
    """Pickle what we can; silently drop what we can't rather than failing."""
    keep = {}
    for k, v in ns.items():
        if k in EPHEMERAL or k.startswith("__"):
            continue
        try:
            cloudpickle.dumps(v)
            keep[k] = v
        except Exception:  # noqa: BLE001 - unpicklable is expected, not an error
            continue
    return cloudpickle.dumps(keep)


def load_ns(blob: bytes | None) -> dict:
    if not blob:
        return {}
    try:
        return cloudpickle.loads(blob)
    except Exception:  # noqa: BLE001
        return {}


def _toplevel_names(body: list) -> list[str]:
    """Names bound at the top level of a cell.

    They must be declared `global` inside the async wrapper, or they would be
    locals of the wrapper and vanish the moment the cell finishes -- which is
    exactly what a REPL must not do.
    """
    names: list[str] = []

    def add(t) -> None:
        if isinstance(t, ast.Name):
            names.append(t.id)
        elif isinstance(t, (ast.Tuple, ast.List)):
            for e in t.elts:
                add(e)
        elif isinstance(t, ast.Starred):
            add(t.value)

    for node in body:
        if isinstance(node, ast.Assign):
            for t in node.targets:
                add(t)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            add(node.target)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            add(node.target)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    add(item.optional_vars)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for a in node.names:
                names.append(a.asname or a.name.split(".")[0])
    return sorted(set(names))


def _wrap_async(code: str) -> tuple[str, bool]:
    """Wrap user code in an async def so top-level await works, and make the
    final bare expression the return value (REPL semantics)."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return code, False

    if tree.body and isinstance(tree.body[-1], ast.Expr):
        tree.body[-1] = ast.Return(value=tree.body[-1].value)

    body = tree.body or [ast.Pass()]
    if names := _toplevel_names(body):
        body = [ast.Global(names=names), *body]

    func = ast.AsyncFunctionDef(
        name="__repl__",
        args=ast.arguments(
            posonlyargs=[], args=[], kwonlyargs=[], kw_defaults=[], defaults=[]
        ),
        body=body,
        decorator_list=[],
        returns=None,
        type_params=[],
    )
    mod = ast.Module(body=[func], type_ignores=[])
    ast.fix_missing_locations(mod)
    return mod, True


async def run(code: str, ns: dict, timeout: float = 30.0) -> dict:
    """Execute one REPL cell. Returns {ok, stdout, result, error}."""
    buf = io.StringIO()
    result: Any = None
    error = ""

    wrapped, ok = _wrap_async(code)
    if not ok:
        return {"ok": False, "stdout": "", "result": None, "error": "SyntaxError"}

    try:
        with redirect_stdout(buf), redirect_stderr(buf):
            exec(compile(wrapped, "<spawn>", "exec"), ns)  # noqa: S102 - that is the feature
            result = await asyncio.wait_for(ns["__repl__"](), timeout=timeout)
    except asyncio.TimeoutError:
        error = f"TimeoutError: exceeded {timeout}s"
    except Exception:  # noqa: BLE001 - user code; report, never crash the service
        error = traceback.format_exc(limit=6)
    finally:
        ns.pop("__repl__", None)

    out = buf.getvalue()
    if len(out) > 20000:
        out = out[:20000] + f"\n... [{len(out) - 20000} more chars truncated]"

    return {
        "ok": not error,
        "stdout": out,
        "result": None if result is None else repr(result)[:4000],
        "error": error,
    }


async def offload(fn, *args, **kwargs):
    """Run a blocking/CPU-bound function in a worker process.

    No `page` access there -- it is a different process. Use it for the heavy
    calculation, then act on the result back in the REPL.
    """
    loop = asyncio.get_running_loop()
    payload = cloudpickle.dumps((fn, args, kwargs))
    return await loop.run_in_executor(cpu_pool(), _run_pickled, payload)


def _run_pickled(payload: bytes):
    fn, args, kwargs = cloudpickle.loads(payload)
    return fn(*args, **kwargs)
