"""Centralized outbound URL validation to prevent SSRF and disallowed schemes.

All user-supplied or stored URLs used by test endpoints, settings updates,
notification webhooks, and media server integrations are validated here before
any outbound socket connection is opened.
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Iterable, List, Optional, Union
from urllib.parse import urlsplit

IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]

_ALLOWED_SCHEMES = frozenset({"http", "https"})
_DISCORD_ALLOWED_HOSTS = frozenset({"discord.com", "discordapp.com"})
_BLOCKED_HOSTNAMES = frozenset({"metadata.google.internal", "metadata.goog"})
_IPV4_UNSPECIFIED_NET = ipaddress.IPv4Network("0.0.0.0/8")
_IPV4_CGNAT_NET = ipaddress.IPv4Network("100.64.0.0/10")


class URLValidationError(ValueError):
    """Raised when an outbound URL fails scheme, host, or IP range validation."""


def _is_allowed_host(hostname: str, allowed_hosts: Iterable[str]) -> bool:
    host = hostname.rstrip(".").lower()
    for allowed in allowed_hosts:
        candidate = allowed.strip().rstrip(".").lower()
        if not candidate:
            continue
        if host == candidate or host.endswith("." + candidate):
            return True
    return False


def _parse_ip_literal(hostname: str) -> Optional[IPAddress]:
    # Reject IPv6 zone identifiers (e.g. fe80::1%eth0) so they cannot bypass checks.
    raw = hostname.split("%", 1)[0]
    try:
        return ipaddress.ip_address(raw)
    except ValueError:
        return None


def _check_ip_address(ip_obj: IPAddress, *, allow_private_lan: bool) -> None:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped

    if ip_obj.is_link_local:
        raise URLValidationError("URL resolves to a disallowed link-local address.")

    if ip_obj.is_unspecified or (
        isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _IPV4_UNSPECIFIED_NET
    ):
        raise URLValidationError("URL resolves to a disallowed unspecified address.")

    if ip_obj.is_multicast:
        raise URLValidationError("URL resolves to a disallowed multicast address.")

    if ip_obj.is_loopback:
        if not allow_private_lan:
            raise URLValidationError("URL resolves to a disallowed private or loopback address.")
        return

    if ip_obj.is_reserved:
        raise URLValidationError("URL resolves to a disallowed reserved address.")

    if not allow_private_lan:
        if (
            ip_obj.is_private
            or (isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _IPV4_CGNAT_NET)
        ):
            raise URLValidationError("URL resolves to a disallowed private or loopback address.")


def _resolve_host(hostname: str, port: int) -> List[IPAddress]:
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise URLValidationError("Could not resolve target host.") from exc

    addresses: List[IPAddress] = []
    seen = set()
    for _family, _socktype, _proto, _canonname, sockaddr in infos:
        raw_ip = sockaddr[0].split("%", 1)[0]
        if raw_ip in seen:
            continue
        seen.add(raw_ip)
        try:
            addresses.append(ipaddress.ip_address(raw_ip))
        except ValueError as exc:
            raise URLValidationError("Could not resolve target host.") from exc

    if not addresses:
        raise URLValidationError("Could not resolve target host.")
    return addresses


def validate_outbound_url(
    url: str,
    *,
    allow_private_lan: bool = True,
    allowed_hosts: Optional[Iterable[str]] = None,
    allowed_schemes: Iterable[str] = _ALLOWED_SCHEMES,
    resolve_dns: bool = True,
) -> str:
    """Validate an outbound URL before saving or issuing an HTTP request.

    Args:
        url: The URL string to validate.
        allow_private_lan: When True, allow loopback and RFC 1918 LAN addresses
            (for self-hosted Sonarr, Radarr, Plex, Jellyfin, Emby, Gotify, ntfy).
            Link-local, unspecified, multicast, and reserved ranges are always blocked.
        allowed_hosts: Optional allowlist of exact hostnames or parent domains
            (e.g. ``("discord.com", "discordapp.com")``).
        allowed_schemes: Allowed URL schemes (defaults to ``("http", "https")``).
        resolve_dns: When True, resolve hostnames via ``socket.getaddrinfo`` and
            validate every returned IP address.

    Returns:
        The trimmed URL string if valid.

    Raises:
        URLValidationError: If the URL is malformed or disallowed.
    """
    if not isinstance(url, str):
        raise URLValidationError("URL must be a string.")
    cleaned = url.strip()
    if not cleaned:
        raise URLValidationError("URL must not be empty.")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise URLValidationError("URL contains invalid control characters.")

    try:
        parts = urlsplit(cleaned)
    except ValueError as exc:
        raise URLValidationError("Invalid URL syntax.") from exc

    schemes = {s.lower() for s in allowed_schemes}
    scheme = (parts.scheme or "").lower()
    if scheme not in schemes:
        allowed_list = ", ".join(sorted(schemes))
        raise URLValidationError(f"Unsupported URL scheme: only {allowed_list} URLs are allowed.")

    if parts.username is not None or parts.password is not None:
        raise URLValidationError("URLs with embedded credentials are not allowed.")

    raw_hostname = parts.hostname
    if not raw_hostname:
        raise URLValidationError("URL must include a hostname.")
    if "%" in raw_hostname:
        raise URLValidationError("URL hostname contains an invalid zone identifier.")

    try:
        port = parts.port
    except ValueError as exc:
        raise URLValidationError("Invalid URL port.") from exc

    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    hostname = raw_hostname.rstrip(".").lower()
    if not hostname:
        raise URLValidationError("URL must include a hostname.")

    if hostname in _BLOCKED_HOSTNAMES:
        raise URLValidationError("URL host is not allowed.")

    if allowed_hosts is not None and not _is_allowed_host(hostname, allowed_hosts):
        raise URLValidationError("URL host is not allowed.")

    ip_literal = _parse_ip_literal(hostname)
    if ip_literal is not None:
        _check_ip_address(ip_literal, allow_private_lan=allow_private_lan)
    elif resolve_dns:
        for resolved_ip in _resolve_host(hostname, effective_port):
            _check_ip_address(resolved_ip, allow_private_lan=allow_private_lan)

    return cleaned


def validate_discord_webhook_url(url: str, *, resolve_dns: bool = True) -> str:
    """Validate a Discord webhook URL (HTTPS only, Discord hosts, public IPs only)."""
    return validate_outbound_url(
        url,
        allow_private_lan=False,
        allowed_hosts=_DISCORD_ALLOWED_HOSTS,
        allowed_schemes=("https",),
        resolve_dns=resolve_dns,
    )
