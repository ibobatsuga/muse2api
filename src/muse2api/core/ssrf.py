"""SSRF guard for outbound webhooks and server-side URL fetches (REQ-WHK-05, NFR-SEC-03)."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import urllib.parse

from ..errors import InvalidRequest

_LOCAL_HOSTNAMES = {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"}


def is_non_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_webhook_url(url: str, *, allow_private: bool = False) -> str:
    """Synchronously validate ``webhook_url`` syntax and literal IP/localhost rules.

    Raises ``InvalidRequest`` (HTTP 400) immediately at request validation time
    when a non-http(s) scheme or disallowed loopback/private/link-local literal
    host (e.g. ``http://169.254.169.254/...`` or ``http://localhost:3000/...``)
    is supplied without ``allow_private=True``.
    """
    clean = url.strip()
    parsed = urllib.parse.urlparse(clean)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise InvalidRequest("webhook_url must be a valid http(s) URL", code="ssrf_blocked")

    host = parsed.hostname.lower().rstrip(".")
    if not allow_private:
        if host in _LOCAL_HOSTNAMES or host.endswith(".local") or host.endswith(".internal"):
            raise InvalidRequest(
                "webhook_url cannot target localhost or internal hosts",
                code="ssrf_blocked",
            )
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            if is_non_public_ip(ip):
                raise InvalidRequest(
                    "webhook_url cannot target private, loopback, or link-local IPs",
                    code="ssrf_blocked",
                )
    return clean


async def assert_dialable_url(url: str, *, allow_private: bool = False) -> str:
    """Validate URL and resolve DNS to block private/loopback/metadata targets before dialing."""
    clean = validate_webhook_url(url, allow_private=allow_private)
    if allow_private:
        return clean

    hostname = urllib.parse.urlparse(clean).hostname or ""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            hostname, None, type=socket.SOCK_STREAM,
        )
    except socket.gaierror as exc:
        raise InvalidRequest(
            f"webhook_url host '{hostname}' does not resolve", code="ssrf_blocked",
        ) from exc

    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if is_non_public_ip(ip):
            raise InvalidRequest(
                "webhook_url resolves to a non-public IP address", code="ssrf_blocked",
            )
    return clean
