#!/usr/bin/env python3
"""MicroOS MCP server -- plug MicroOS into any MCP agent (Claude Desktop, Claude
Code, …) as browsing tools.

It is a thin stdio JSON-RPC bridge to a running MicroOS over HTTP: no browser and
no heavy deps in this process (just the standard library + httpx), so the agent's
own footprint stays tiny. The real browser lives in the shared MicroOS.

Tools exposed to the agent:
  read_page(url)                cheap fast-tier read (no browser): title, text, links
  open(url)                     open a real browser tab, return the page's controls
  act(action, ref?, text?, …)   click / fill / type / key / scroll / back / reload
  read()                        re-read the current tab's controls and text
  close()                       release the browser tab

Config (env):
  MICROOS_URL     default http://127.0.0.1:8099
  MICROOS_TOKEN   required if MicroOS has one

Register in Claude Desktop / Code (claude_desktop_config.json or MCP settings):
  {
    "mcpServers": {
      "microos": {
        "command": "python3",
        "args": ["/abs/path/to/mcp/microos_mcp.py"],
        "env": { "MICROOS_URL": "http://127.0.0.1:8099", "MICROOS_TOKEN": "…" }
      }
    }
  }
"""

from __future__ import annotations

import json
import os
import sys

import httpx

BASE = os.getenv("MICROOS_URL", "http://127.0.0.1:8099").rstrip("/")
TOKEN = os.getenv("MICROOS_TOKEN", "").strip()
HEADERS = {"Authorization": f"Bearer {TOKEN}"} if TOKEN else {}
PROTOCOL = "2024-11-05"

# One agent session = one MicroOS spawn, created lazily and reused.
_state: dict[str, str | None] = {"sid": None}


def _client() -> httpx.Client:
    return httpx.Client(base_url=BASE, headers=HEADERS, timeout=60.0)


def _ensure_spawn(c: httpx.Client) -> str:
    if _state["sid"]:
        return _state["sid"]
    r = c.post("/api/spawns", json={"name": "mcp"})
    r.raise_for_status()
    _state["sid"] = r.json()["ids"][0]
    return _state["sid"]


# ---- tools ----------------------------------------------------------------
def tool_read_page(url: str) -> str:
    """Fast, browserless read as clean Markdown -- best for docs, articles, most content sites."""
    with _client() as c:
        r = c.post("/api/read", json={"url": url, "format": "json", "max_chars": 4000})
        if r.status_code == 400:
            return f"Blocked: {r.json().get('detail', 'private/invalid URL')}"
        r.raise_for_status()
        d = r.json()
        if d.get("verdict") != "T0_USABLE":
            return (f"{url} needs a real browser (it renders with JavaScript). "
                    f"Use `open` instead.")
        links = "\n".join(f"[{l['i']}] {l['label']} -> {l['href']}" for l in d.get("links", [])[:30])
        head = f"# {d.get('title','')}"
        if d.get("byline"):
            head += f"\n_by {d['byline']}_"
        return f"{head}\n{d['url']}\n\n{d.get('markdown','')}\n\n## Links\n{links}"


def tool_open(url: str) -> str:
    """Open a real browser tab (shared MicroOS Chromium) and return its controls."""
    with _client() as c:
        sid = _ensure_spawn(c)
        r = c.post(f"/api/spawns/{sid}/goto", json={"url": url, "browser": True})
        r.raise_for_status()
        return r.json()["text"]


def tool_act(action: str, ref: int | None = None, text: str = "", key: str = "Enter", dy: int = 600, humanize: bool = False) -> str:
    with _client() as c:
        sid = _state["sid"]
        if not sid:
            return "No open tab. Call `open(url)` first."
        body: dict = {"action": action, "humanize": humanize}
        if ref is not None:
            body["ref"] = ref
        if text:
            body["text"] = text
        if action == "key":
            body["key"] = key
        if action == "scroll":
            body["dy"] = dy
        r = c.post(f"/api/spawns/{sid}/act", json=body)
        if r.status_code >= 400:
            return f"Error: {r.json().get('detail', r.text)}"
        return r.json()["text"]


def tool_read() -> str:
    with _client() as c:
        sid = _state["sid"]
        if not sid:
            return "No open tab. Call `open(url)` first."
        r = c.get(f"/api/spawns/{sid}/semantic")
        if r.status_code >= 400:
            return f"Error: {r.json().get('detail', r.text)}"
        return r.json()["text"]


def tool_close() -> str:
    with _client() as c:
        sid = _state["sid"]
        if sid:
            c.delete(f"/api/spawns/{sid}")
            _state["sid"] = None
        return "Closed."


TOOLS = [
    {
        "name": "read_page",
        "description": "Read a web page WITHOUT a browser (fast, cheap). Best for docs, articles, "
                       "and most content sites. Returns title, text and links. If the page needs "
                       "JavaScript it says so -- then use `open`.",
        "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
        "fn": lambda a: tool_read_page(a["url"]),
    },
    {
        "name": "open",
        "description": "Open a URL in a real shared browser and return the page's interactive "
                       "controls as a numbered list (for JavaScript apps, logins, dynamic sites).",
        "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
        "fn": lambda a: tool_open(a["url"]),
    },
    {
        "name": "act",
        "description": "Do one action on the open browser tab, then return the updated page. "
                       "action: click|fill|type|key|scroll|back|reload. Use the [N] refs from the "
                       "last read for click/fill.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["click", "fill", "type", "key", "scroll", "back", "reload"]},
                "ref": {"type": "integer", "description": "element number for click/fill"},
                "text": {"type": "string", "description": "text for fill/type"},
                "key": {"type": "string", "description": "key for action=key (Enter, Tab, …)"},
                "dy": {"type": "integer", "description": "pixels for action=scroll"},
                "humanize": {"type": "boolean", "description": "natural (unhurried) mouse/typing motion"},
            },
            "required": ["action"],
        },
        "fn": lambda a: tool_act(a["action"], a.get("ref"), a.get("text", ""), a.get("key", "Enter"), a.get("dy", 600), a.get("humanize", False)),
    },
    {
        "name": "read",
        "description": "Re-read the current browser tab's controls and text.",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": lambda a: tool_read(),
    },
    {
        "name": "close",
        "description": "Close the browser tab and free the shared slot.",
        "inputSchema": {"type": "object", "properties": {}},
        "fn": lambda a: tool_close(),
    },
]
BY_NAME = {t["name"]: t for t in TOOLS}


# ---- JSON-RPC over stdio (minimal MCP) ------------------------------------
def _send(msg: dict) -> None:
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def _result(id_, result) -> None:
    _send({"jsonrpc": "2.0", "id": id_, "result": result})


def _error(id_, code, message) -> None:
    _send({"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}})


def handle(msg: dict) -> None:
    method = msg.get("method")
    id_ = msg.get("id")
    if method == "initialize":
        _result(id_, {
            "protocolVersion": PROTOCOL,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "microos", "version": "1.0.0"},
        })
    elif method == "notifications/initialized":
        return  # no reply to notifications
    elif method == "tools/list":
        _result(id_, {"tools": [{k: t[k] for k in ("name", "description", "inputSchema")} for t in TOOLS]})
    elif method == "tools/call":
        params = msg.get("params", {})
        tool = BY_NAME.get(params.get("name"))
        if not tool:
            _error(id_, -32601, f"unknown tool {params.get('name')!r}")
            return
        try:
            text = tool["fn"](params.get("arguments", {}) or {})
            _result(id_, {"content": [{"type": "text", "text": str(text)}]})
        except httpx.HTTPError as e:
            _result(id_, {"content": [{"type": "text", "text": f"MicroOS unreachable at {BASE}: {e}"}], "isError": True})
        except Exception as e:  # noqa: BLE001
            _result(id_, {"content": [{"type": "text", "text": f"Error: {e}"}], "isError": True})
    elif id_ is not None:
        _error(id_, -32601, f"method not found: {method}")


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        try:
            handle(msg)
        except Exception as e:  # noqa: BLE001 - never crash the server on one message
            if msg.get("id") is not None:
                _error(msg["id"], -32603, str(e))


if __name__ == "__main__":
    main()
