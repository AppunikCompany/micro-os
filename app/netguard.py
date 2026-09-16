"""Keep MicroOS's server-side fetches on the public internet.

On Railway, MicroOS sits inside the private network next to Lemora's database
and every other service. A URL a customer supplies -- or anything it redirects
to -- must not be able to reach those. Every hop is checked: RFC1918, loopback,
link-local (cloud metadata at 169.254.169.254), CGNAT, IPv6 unique-local
(Railway's own fd12::/16) and `*.internal` names are refused.

Set MICROOS_ALLOW_PRIVATE=1 to switch this off for local use against dev
servers. Not a complete defence against DNS rebinding: the check resolves the
name, then the HTTP client resolves it again.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
from urllib.parse import urlsplit

BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")
CGNAT = ipaddress.ip_network("100.64.0.0/10")


class BlockedTarget(ValueError):
    pass


def guard_enabled() -> bool:
    return os.getenv("MICROOS_ALLOW_PRIVATE", "").strip() not in ("1", "true", "yes")


def is_blocked_ip(raw: str) -> bool:
    try:
        addr = ipaddress.ip_address(raw.strip("[]").split("%")[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    if isinstance(addr, ipaddress.IPv4Address) and addr in CGNAT:
        return True
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


async def _resolve(host: str) -> list[str]:
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return []
    return list({info[4][0] for info in infos})


async def assert_public_url(url: str, resolve=_resolve) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise BlockedTarget("Only http/https URLs are allowed")
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        raise BlockedTarget("URL has no host")
    if host == "localhost" or host.endswith(BLOCKED_SUFFIXES):
        raise BlockedTarget("Localhost / internal hostnames are blocked")
    if is_blocked_ip(host):
        raise BlockedTarget("Private / local IP targets are blocked")
    for ip in await resolve(host):
        if is_blocked_ip(ip):
            raise BlockedTarget("Resolved private IP targets are blocked")
