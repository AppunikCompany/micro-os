"""Egress proxy for the shared Chromium.

Chromium is launched with `--proxy-server` pointing here, so every request it
makes -- navigations, redirect hops, subresources, websockets -- is checked
before a connection is opened. Playwright forces loopback through a
launch-level proxy too, so `http://127.0.0.1:9333/json` is checked like
anything else.

Why not a route handler in the client: Playwright never calls route handlers
for redirect hops, so a public page answering `302 Location: http://10.0.0.5/`
would be loaded unchecked. A proxy sees every hop.

The proxy resolves the host itself, refuses the request if ANY resolved
address is private (netguard.is_blocked_ip), and connects to the address it
checked -- so DNS rebinding between check and connect is not possible.

Listens on 127.0.0.1 only. Disabled with MICROOS_ALLOW_PRIVATE=1 (local dev).
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from netguard import BLOCKED_SUFFIXES, is_blocked_ip

MAX_HEAD = 64 * 1024
HOP_BY_HOP = {b"proxy-connection", b"proxy-authorization", b"connection", b"keep-alive", b"upgrade", b"te", b"trailer"}


class Blocked(Exception):
    pass


async def _resolve(host: str) -> list[str]:
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return []
    return list(dict.fromkeys(info[4][0] for info in infos))


@dataclass
class Policy:
    """Test seam: what counts as private, and how names resolve."""

    is_blocked_ip: object = is_blocked_ip
    resolve: object = _resolve


async def public_address(host: str, policy: Policy) -> str:
    host = host.strip("[]").lower().rstrip(".")
    if not host:
        raise Blocked("no host")
    if host == "localhost" or host.endswith(BLOCKED_SUFFIXES):
        raise Blocked("Localhost / internal hostnames are blocked")
    try:
        ipaddress.ip_address(host.split("%")[0])
        literal = True
    except ValueError:
        literal = False
    if literal:
        if policy.is_blocked_ip(host):
            raise Blocked("Private / local IP targets are blocked")
        return host
    addrs = await policy.resolve(host)
    if not addrs:
        raise OSError(f"could not resolve {host}")
    if any(policy.is_blocked_ip(a) for a in addrs):
        raise Blocked("Resolved private IP targets are blocked")
    return addrs[0]


def _split_authority(authority: str, default_port: int) -> tuple[str, int]:
    parts = urlsplit(f"//{authority}")
    return parts.hostname or "", parts.port or default_port


@dataclass
class EgressProxy:
    policy: Policy = field(default_factory=Policy)
    allowed: int = 0
    blocked: int = 0
    port: int = 0
    _server: asyncio.base_events.Server | None = None

    @property
    def server_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0, limit=MAX_HEAD)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server:
            self._server.close()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream_writer = None
        try:
            try:
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=30)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
                return
            lines = head.split(b"\r\n")
            try:
                method, target, version = lines[0].split(b" ", 2)
            except ValueError:
                writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                return

            if method == b"CONNECT":
                host, port = _split_authority(target.decode("latin-1"), 443)
                first = b""
            else:
                url = urlsplit(target.decode("latin-1"))
                if url.scheme != "http" or not url.hostname:
                    writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                    return
                host, port = url.hostname, url.port or 80
                path = (url.path or "/") + (f"?{url.query}" if url.query else "")
                headers = [
                    ln for ln in lines[1:]
                    if ln and ln.split(b":", 1)[0].strip().lower() not in HOP_BY_HOP
                ]
                # One request per connection keeps forwarding a plain byte pipe.
                first = b"\r\n".join(
                    [b" ".join([method, path.encode("latin-1"), version]), *headers, b"Connection: close", b"", b""]
                )

            try:
                address = await public_address(host, self.policy)
            except Blocked as e:
                self.blocked += 1
                print(f"[egress] blocked {host}:{port}: {e}")
                writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            except OSError:
                writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return

            try:
                up_reader, upstream_writer = await asyncio.wait_for(asyncio.open_connection(address, port), timeout=20)
            except (OSError, asyncio.TimeoutError):
                writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            self.allowed += 1

            if method == b"CONNECT":
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            else:
                upstream_writer.write(first)
            await writer.drain()
            await upstream_writer.drain()
            # Bytes the client sent past the head (a request body) are still
            # buffered in `reader`; the pipe forwards them first.

            await _pipe_both(reader, writer, up_reader, upstream_writer)
        except Exception as e:  # noqa: BLE001 - one bad connection must not hurt the proxy
            print(f"[egress] connection error: {e}")
        finally:
            for w in (writer, upstream_writer):
                if w is not None:
                    try:
                        w.close()
                    except Exception:  # noqa: BLE001
                        pass


async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
    try:
        while chunk := await src.read(65536):
            dst.write(chunk)
            await dst.drain()
    finally:
        try:
            if dst.can_write_eof():
                dst.write_eof()
        except Exception:  # noqa: BLE001
            pass


async def _pipe_both(cr, cw, ur, uw) -> None:
    tasks = [asyncio.create_task(_pipe(cr, uw)), asyncio.create_task(_pipe(ur, cw))]
    _done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    # One side ended: give the other a moment to flush, then tear down.
    if pending:
        await asyncio.wait(pending, timeout=5)
    for t in tasks:
        t.cancel()


def proxy_enabled() -> bool:
    return os.getenv("MICROOS_ALLOW_PRIVATE", "").strip() not in ("1", "true", "yes")
