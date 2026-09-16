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
import base64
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
class Upstream:
    """A datacenter proxy to forward through, after the public-address check."""

    host: str
    port: int
    auth: tuple[str, str] | None = None

    def proxy_auth_header(self) -> bytes:
        if not self.auth:
            return b""
        raw = base64.b64encode(f"{self.auth[0]}:{self.auth[1]}".encode()).decode()
        return f"Proxy-Authorization: Basic {raw}\r\n".encode()


@dataclass
class EgressProxy:
    policy: Policy = field(default_factory=Policy)
    # When set, forward every allowed request through this datacenter proxy so
    # the browser exits from its IP. The public-address check still runs first,
    # so SSRF protection holds whether or not there is an upstream.
    upstream: Upstream | None = None
    on_upstream_error: object = None  # called (once) if the upstream is unreachable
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
                # Direct: origin-form (/path) to the origin server. Through an
                # upstream proxy: absolute-URI form, which is what proxies expect,
                # plus proxy auth. The destination host was checked public either way.
                if self.upstream is not None:
                    host_port = host if port == 80 else f"{host}:{port}"
                    request_target = f"http://{host_port}{path}"
                    extra = [self.upstream.proxy_auth_header().rstrip(b"\r\n")] if self.upstream.auth else []
                else:
                    request_target = path
                    extra = []
                first = b"\r\n".join(
                    [b" ".join([method, request_target.encode("latin-1"), version]), *headers, *extra, b"Connection: close", b"", b""]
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
                if self.upstream is not None:
                    # We already verified `host` resolves public; go out through
                    # the datacenter proxy, addressing it by the original host so
                    # the proxy does its own (public) DNS. `first` for plain HTTP
                    # was built in absolute-URI form, which proxies expect.
                    up_reader, upstream_writer = await self._connect_upstream(method, host, port)
                else:
                    up_reader, upstream_writer = await asyncio.wait_for(
                        asyncio.open_connection(address, port), timeout=20
                    )
            except (OSError, asyncio.TimeoutError) as e:
                if self.upstream is not None and self.on_upstream_error is not None:
                    try:
                        self.on_upstream_error(e)
                    except Exception:  # noqa: BLE001
                        pass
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


    async def _connect_upstream(self, method: bytes, host: str, port: int):
        """Open a tunnel to `host:port` through the datacenter proxy.

        For CONNECT (https) we send our own CONNECT to the upstream and wait for
        its 200, then the caller pipes raw bytes (the browser's TLS) through.
        For plain http the request was already rewritten to absolute-URI form,
        which the upstream forwards directly; we just add proxy auth if needed by
        prepending it -- but the request line is sent by the caller, so http
        upstream auth is injected into `first` by the caller path below.
        """
        up = self.upstream
        assert up is not None
        up_reader, up_writer = await asyncio.wait_for(
            asyncio.open_connection(up.host, up.port), timeout=20
        )
        if method == b"CONNECT":
            req = b"CONNECT %b:%d HTTP/1.1\r\nHost: %b:%d\r\n%b\r\n" % (
                host.encode("latin-1"), port, host.encode("latin-1"), port, up.proxy_auth_header(),
            )
            up_writer.write(req)
            await up_writer.drain()
            status = await asyncio.wait_for(up_reader.readuntil(b"\r\n\r\n"), timeout=20)
            if b" 200 " not in status.split(b"\r\n", 1)[0]:
                up_writer.close()
                raise OSError(f"upstream refused CONNECT: {status[:60]!r}")
        return up_reader, up_writer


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
