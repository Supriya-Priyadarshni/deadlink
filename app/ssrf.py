"""SSRF guard.

Anyone can register a URL (there is no login), so every outbound request must be
checked. Rules:
  * only http/https, a host, no credentials in the URL;
  * the host is RESOLVED and every returned address must be public. Checking the
    resolved address (not the text) defeats decimal/hex/short IP forms such as
    http://2130706433/, http://0x7f000001/ or http://127.1/;
  * the guard runs again on EVERY redirect hop (see safe_http.SafeFetcher);
  * the validated address is then pinned for the connection (DNS-rebinding defence).
"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable

import httpx


class BlockedURLError(ValueError):
    """The URL points somewhere we refuse to connect to."""


Resolver = Callable[[str, int], Awaitable[list[str]]]


async def system_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    seen: list[str] = []
    for info in infos:
        ip = str(info[4][0]).split("%")[0]
        if ip not in seen:
            seen.append(ip)
    return seen


_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_SIX_TO_FOUR = ipaddress.ip_network("2002::/16")


def ip_is_public(value: str) -> bool:
    """True only for globally routable unicast addresses."""
    try:
        ip = ipaddress.ip_address(value.split("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:              # ::ffff:127.0.0.1
            return ip_is_public(str(ip.ipv4_mapped))
        if ip in _NAT64:                             # 64:ff9b::7f00:1 -> 127.0.0.1 through a NAT64 gateway
            return ip_is_public(str(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)))
        if ip in _SIX_TO_FOUR:                       # 2002:7f00:1:: embeds 127.0.0.1
            return ip_is_public(str(ipaddress.IPv4Address((int(ip) >> 80) & 0xFFFFFFFF)))
    return bool(ip.is_global) and not (ip.is_multicast or ip.is_loopback or ip.is_link_local
                                       or ip.is_reserved or ip.is_unspecified)


def validate_url_shape(url: str) -> httpx.URL:
    try:
        u = httpx.URL(url)
    except httpx.InvalidURL as e:
        raise BlockedURLError(f"invalid URL: {e}") from e
    if u.scheme not in ("http", "https"):
        raise BlockedURLError(f"scheme '{u.scheme}' is not allowed (http/https only)")
    if not u.host:
        raise BlockedURLError("URL has no host")
    if u.userinfo:
        raise BlockedURLError("credentials in the URL are not allowed")
    return u


class SSRFGuard:
    def __init__(self, allow_private: bool = False, resolver: Resolver = system_resolver):
        self.allow_private = allow_private
        self.resolver = resolver

    async def resolve(self, url: str) -> tuple[httpx.URL, list[str]]:
        """Validate ``url`` and return it with the (safe) addresses to connect to.

        Raises BlockedURLError for a forbidden target; socket.gaierror propagates
        when DNS fails (that is an "error" result, not a security block).
        """
        u = validate_url_shape(url)
        host = u.host
        port = u.port or (443 if u.scheme == "https" else 80)
        try:
            ipaddress.ip_address(host)
            ips = [host]
        except ValueError:
            ips = await self.resolver(host, port)
        if not ips:
            raise BlockedURLError(f"{host} did not resolve to any address")
        if not self.allow_private:
            bad = [ip for ip in ips if not ip_is_public(ip)]
            if bad:
                raise BlockedURLError(f"{host} resolves to a non-public address ({bad[0]})")
        # IPv4 first: many hosts publish AAAA records that are unreachable from containers.
        ips.sort(key=lambda s: ":" in s)
        return u, ips
