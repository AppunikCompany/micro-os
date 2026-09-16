# MicroOS MCP connector

Plug MicroOS into any MCP agent — Claude Desktop, Claude Code, or your own — as
browsing tools. No code, no browser in the agent's process.

The server is a thin stdio bridge to a running MicroOS over HTTP (standard
library + httpx only), so the agent side stays tiny; the real browser lives in
the shared MicroOS.

## Tools the agent gets

| tool | what it does |
|---|---|
| `read_page(url)` | fast, browserless read — title, text, links. Best for docs and content sites. Says so if a page needs JavaScript. |
| `open(url)` | open a real shared browser tab; returns the page's controls as a numbered list |
| `act(action, ref?, text?, key?, dy?)` | one action — `click`/`fill`/`type`/`key`/`scroll`/`back`/`reload` — then the updated page |
| `read()` | re-read the current tab |
| `close()` | release the tab and free the shared slot |

## Setup

1. Run MicroOS (see the main README). Note its URL and token.
2. Register the connector. Claude Desktop (`claude_desktop_config.json`) or any
   MCP client:

```json
{
  "mcpServers": {
    "microos": {
      "command": "python3",
      "args": ["/abs/path/to/mcp/microos_mcp.py"],
      "env": {
        "MICROOS_URL": "http://127.0.0.1:8099",
        "MICROOS_TOKEN": "your-token"
      }
    }
  }
}
```

Needs `httpx` on the Python that runs it (`pip install httpx`).

## Why this shape

The agent stays light: browserless reads (~40 MB of engine, shared MicroOS side)
cover most pages; the heavy Chromium is one shared instance the agent reaches
only for JavaScript sites. Many agents, one browser.
