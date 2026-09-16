"""Start MicroOS on one dual-stack socket.

Railway's private network is IPv6-only, but local port mapping, health checks
and most tooling speak IPv4. `uvicorn --host ::` is NOT dual-stack: the socket
is opened IPv6-only, so IPv4 connections are refused. Open the socket here with
IPV6_V6ONLY off and hand it to uvicorn. Hosts without IPv6 fall back to IPv4.

    PORT=8099 python app/serve.py
"""

from __future__ import annotations

import os
import socket
import sys
from pathlib import Path

import uvicorn


def dual_stack_socket(port: int) -> socket.socket:
    try:
        sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        address: tuple = ("::", port)
    except OSError:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        address = ("0.0.0.0", port)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(address)
    sock.set_inheritable(True)
    return sock


def main() -> None:
    port = int(os.getenv("PORT", "8099"))
    sock = dual_stack_socket(port)
    # uvicorn's --app-dir is CLI-only; Config needs the import path set directly.
    sys.path.insert(0, str(Path(__file__).parent))
    config = uvicorn.Config(
        "main:app",
        proxy_headers=True,
        forwarded_allow_ips="*",
        log_level=os.getenv("MICROOS_LOG_LEVEL", "info"),
    )
    print(f"[microos] listening on {sock.getsockname()[0]}:{port} (dual-stack)", flush=True)
    uvicorn.Server(config).run(sockets=[sock])


if __name__ == "__main__":
    main()
