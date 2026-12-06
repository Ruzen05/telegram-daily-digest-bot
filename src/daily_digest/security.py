"""URL validation helpers to prevent Server-Side Request Forgery (SSRF)."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Callable
from urllib.parse import urlparse

BLOCKED_HOSTNAMES = {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"}
BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")


class UnsafeURLError(ValueError):
    """Raised when a URL fails SSRF safety validation."""


def _is_disallowed_ip(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str.split("%", 1)[0])
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _default_dns_lookup(hostname: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr:
            ips.append(str(sockaddr[0]))
    return ips


def validate_public_url(
    url: str,
    *,
    allow_private: bool = False,
    dns_lookup: Callable[[str, int], list[str]] | None = None,
) -> str:
    """Validate that a URL is safe to fetch from external hosts.

    Rejects non-HTTP(S) schemes, embedded credentials, local hostnames, and
    private/loopback/link-local IP addresses unless `allow_private` is True.
    """
    cleaned = url.strip()
    if not cleaned:
        raise UnsafeURLError("URL cannot be empty.")

    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise UnsafeURLError(f"Unsupported URL scheme {parsed.scheme!r}; only http/https allowed.")
    if parsed.username is not None or parsed.password is not None:
        raise UnsafeURLError("URLs with embedded credentials are not allowed.")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise UnsafeURLError("URL must include a valid hostname.")

    if allow_private:
        return cleaned

    if hostname in BLOCKED_HOSTNAMES or any(hostname.endswith(s) for s in BLOCKED_SUFFIXES):
        raise UnsafeURLError(f"Blocked local/internal hostname: {hostname!r}")

    try:
        ipaddress.ip_address(hostname.split("%", 1)[0])
        is_ip_literal = True
    except ValueError:
        is_ip_literal = False

    if is_ip_literal:
        if _is_disallowed_ip(hostname):
            raise UnsafeURLError(f"Blocked private or non-public IP address: {hostname!r}")
        return cleaned

    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    lookup = dns_lookup or _default_dns_lookup
    try:
        resolved_ips = lookup(hostname, port)
    except socket.gaierror:
        return cleaned

    for ip_str in resolved_ips:
        if _is_disallowed_ip(ip_str):
            raise UnsafeURLError(
                f"Hostname {hostname!r} resolved to disallowed IP address {ip_str!r}"
            )
    return cleaned


async def validate_public_url_async(
    url: str,
    *,
    allow_private: bool = False,
    dns_lookup: Callable[[str, int], list[str]] | None = None,
) -> str:
    """Asynchronous wrapper around `validate_public_url`."""
    return await asyncio.to_thread(
        validate_public_url,
        url,
        allow_private=allow_private,
        dns_lookup=dns_lookup,
    )
