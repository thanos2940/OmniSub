"""Centralized outbound URL validation to prevent SSRF and disallowed schemes.

All user-supplied or stored URLs used by test endpoints, settings updates,
notification webhooks, and media server integrations are validated here before
any outbound socket connection is opened.
"""

from __future__ import annotations

import functools
import ipaddress
import socket
import ssl
from typing import Any, Iterable, List, Optional, Tuple, Union
from urllib.parse import urlsplit

import anyio
import httpcore
import httpx

IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]

_ALLOWED_SCHEMES = frozenset({"http", "https"})
_DISCORD_ALLOWED_HOSTS = frozenset({"discord.com", "discordapp.com"})
_BLOCKED_HOSTNAMES = frozenset({"metadata.google.internal", "metadata.goog"})
_IPV4_UNSPECIFIED_NET = ipaddress.IPv4Network("0.0.0.0/8")
_IPV4_CGNAT_NET = ipaddress.IPv4Network("100.64.0.0/10")
_DEFAULT_LIMITS = httpx.Limits(
    max_connections=100,
    max_keepalive_connections=20,
    keepalive_expiry=5.0,
)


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


def _normalize_connect_ip(ip_obj: IPAddress) -> IPAddress:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return ip_obj.ipv4_mapped
    return ip_obj


def _validate_and_resolve_host(
    host: str,
    port: int,
    *,
    allow_private_lan: bool,
    allowed_hosts: Optional[Iterable[str]] = None,
) -> List[IPAddress]:
    """Validate a connect-time target host and resolve it once to validated IP literals."""
    if not isinstance(host, str) or not host.strip():
        raise URLValidationError("URL must include a hostname.")
    raw = host.strip()
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise URLValidationError("URL contains invalid control characters.")
    if "%" in raw:
        raise URLValidationError("URL hostname contains an invalid zone identifier.")
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]

    hostname = raw.rstrip(".").lower()
    if not hostname:
        raise URLValidationError("URL must include a hostname.")
    if hostname in _BLOCKED_HOSTNAMES:
        raise URLValidationError("URL host is not allowed.")
    if allowed_hosts is not None and not _is_allowed_host(hostname, allowed_hosts):
        raise URLValidationError("URL host is not allowed.")

    ip_literal = _parse_ip_literal(hostname)
    if ip_literal is not None:
        _check_ip_address(ip_literal, allow_private_lan=allow_private_lan)
        return [_normalize_connect_ip(ip_literal)]

    resolved_ips = _resolve_host(hostname, port)
    validated: List[IPAddress] = []
    seen = set()
    for ip_obj in resolved_ips:
        _check_ip_address(ip_obj, allow_private_lan=allow_private_lan)
        normalized = _normalize_connect_ip(ip_obj)
        key = str(normalized)
        if key not in seen:
            seen.add(key)
            validated.append(normalized)
    return validated


class ValidatingSyncBackend(httpcore.NetworkBackend):
    """Sync httpcore network backend that resolves once, validates every IP, and pins the connect IP."""

    def __init__(
        self,
        *,
        allow_private_lan: bool = True,
        allowed_hosts: Optional[Iterable[str]] = None,
        backend: Optional[httpcore.NetworkBackend] = None,
    ) -> None:
        self._allow_private_lan = allow_private_lan
        self._allowed_hosts: Optional[Tuple[str, ...]] = (
            tuple(allowed_hosts) if allowed_hosts is not None else None
        )
        self._backend: httpcore.NetworkBackend = backend or httpcore.SyncBackend()

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: Optional[float] = None,
        local_address: Optional[str] = None,
        socket_options: Optional[Iterable[Any]] = None,
    ) -> httpcore.NetworkStream:
        validated_ips = _validate_and_resolve_host(
            host,
            port,
            allow_private_lan=self._allow_private_lan,
            allowed_hosts=self._allowed_hosts,
        )
        last_exc: Optional[BaseException] = None
        for ip_obj in validated_ips:
            try:
                return self._backend.connect_tcp(
                    host=str(ip_obj),
                    port=port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    def connect_unix_socket(
        self,
        path: str,
        timeout: Optional[float] = None,
        socket_options: Optional[Iterable[Any]] = None,
    ) -> httpcore.NetworkStream:
        raise URLValidationError("Unix domain sockets are not allowed for outbound HTTP requests.")

    def sleep(self, seconds: float) -> None:
        self._backend.sleep(seconds)


class ValidatingAsyncBackend(httpcore.AsyncNetworkBackend):
    """Async httpcore network backend that resolves once, validates every IP, and pins the connect IP."""

    def __init__(
        self,
        *,
        allow_private_lan: bool = True,
        allowed_hosts: Optional[Iterable[str]] = None,
        backend: Optional[httpcore.AsyncNetworkBackend] = None,
    ) -> None:
        self._allow_private_lan = allow_private_lan
        self._allowed_hosts: Optional[Tuple[str, ...]] = (
            tuple(allowed_hosts) if allowed_hosts is not None else None
        )
        self._backend: httpcore.AsyncNetworkBackend = backend or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: Optional[float] = None,
        local_address: Optional[str] = None,
        socket_options: Optional[Iterable[Any]] = None,
    ) -> httpcore.AsyncNetworkStream:
        validated_ips = await anyio.to_thread.run_sync(
            functools.partial(
                _validate_and_resolve_host,
                host,
                port,
                allow_private_lan=self._allow_private_lan,
                allowed_hosts=self._allowed_hosts,
            )
        )
        last_exc: Optional[BaseException] = None
        for ip_obj in validated_ips:
            try:
                return await self._backend.connect_tcp(
                    host=str(ip_obj),
                    port=port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    async def connect_unix_socket(
        self,
        path: str,
        timeout: Optional[float] = None,
        socket_options: Optional[Iterable[Any]] = None,
    ) -> httpcore.AsyncNetworkStream:
        raise URLValidationError("Unix domain sockets are not allowed for outbound HTTP requests.")

    async def sleep(self, seconds: float) -> None:
        await self._backend.sleep(seconds)


class SafeHTTPTransport(httpx.HTTPTransport):
    """Sync httpx transport that pins validated IPs at connect time while preserving Host and TLS SNI."""

    def __init__(
        self,
        *,
        allow_private_lan: bool = True,
        allowed_hosts: Optional[Iterable[str]] = None,
        allowed_schemes: Iterable[str] = _ALLOWED_SCHEMES,
        network_backend: Optional[httpcore.NetworkBackend] = None,
        verify: Union[ssl.SSLContext, str, bool] = True,
        cert: Any = None,
        trust_env: bool = True,
        http1: bool = True,
        http2: bool = False,
        limits: httpx.Limits = _DEFAULT_LIMITS,
        local_address: Optional[str] = None,
        retries: int = 0,
        socket_options: Optional[Iterable[Any]] = None,
    ) -> None:
        self._allow_private_lan = allow_private_lan
        self._allowed_hosts: Optional[Tuple[str, ...]] = (
            tuple(allowed_hosts) if allowed_hosts is not None else None
        )
        self._allowed_schemes: Tuple[str, ...] = tuple(allowed_schemes)
        ssl_context = httpx.create_ssl_context(verify=verify, cert=cert, trust_env=trust_env)
        validating_backend = ValidatingSyncBackend(
            allow_private_lan=allow_private_lan,
            allowed_hosts=self._allowed_hosts,
            backend=network_backend,
        )
        self._pool = httpcore.ConnectionPool(
            ssl_context=ssl_context,
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
            http1=http1,
            http2=http2,
            local_address=local_address,
            retries=retries,
            network_backend=validating_backend,
            socket_options=socket_options,
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        validate_outbound_url(
            str(request.url),
            allow_private_lan=self._allow_private_lan,
            allowed_hosts=self._allowed_hosts,
            allowed_schemes=self._allowed_schemes,
            resolve_dns=False,
        )
        if request.url.scheme == "https" and "sni_hostname" not in request.extensions:
            request.extensions["sni_hostname"] = request.url.raw_host.decode("ascii")
        return super().handle_request(request)


class SafeAsyncHTTPTransport(httpx.AsyncHTTPTransport):
    """Async httpx transport that pins validated IPs at connect time while preserving Host and TLS SNI."""

    def __init__(
        self,
        *,
        allow_private_lan: bool = True,
        allowed_hosts: Optional[Iterable[str]] = None,
        allowed_schemes: Iterable[str] = _ALLOWED_SCHEMES,
        network_backend: Optional[httpcore.AsyncNetworkBackend] = None,
        verify: Union[ssl.SSLContext, str, bool] = True,
        cert: Any = None,
        trust_env: bool = True,
        http1: bool = True,
        http2: bool = False,
        limits: httpx.Limits = _DEFAULT_LIMITS,
        local_address: Optional[str] = None,
        retries: int = 0,
        socket_options: Optional[Iterable[Any]] = None,
    ) -> None:
        self._allow_private_lan = allow_private_lan
        self._allowed_hosts: Optional[Tuple[str, ...]] = (
            tuple(allowed_hosts) if allowed_hosts is not None else None
        )
        self._allowed_schemes: Tuple[str, ...] = tuple(allowed_schemes)
        ssl_context = httpx.create_ssl_context(verify=verify, cert=cert, trust_env=trust_env)
        validating_backend = ValidatingAsyncBackend(
            allow_private_lan=allow_private_lan,
            allowed_hosts=self._allowed_hosts,
            backend=network_backend,
        )
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
            http1=http1,
            http2=http2,
            local_address=local_address,
            retries=retries,
            network_backend=validating_backend,
            socket_options=socket_options,
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        validate_outbound_url(
            str(request.url),
            allow_private_lan=self._allow_private_lan,
            allowed_hosts=self._allowed_hosts,
            allowed_schemes=self._allowed_schemes,
            resolve_dns=False,
        )
        if request.url.scheme == "https" and "sni_hostname" not in request.extensions:
            request.extensions["sni_hostname"] = request.url.raw_host.decode("ascii")
        return await super().handle_async_request(request)


def create_safe_http_client(
    *,
    allow_private_lan: bool = True,
    allowed_hosts: Optional[Iterable[str]] = None,
    allowed_schemes: Iterable[str] = _ALLOWED_SCHEMES,
    timeout: Any = 10.0,
    limits: Optional[httpx.Limits] = None,
    transport: Optional[httpx.BaseTransport] = None,
    follow_redirects: bool = False,
    **kwargs: Any,
) -> httpx.Client:
    """Create a synchronous ``httpx.Client`` with connect-time IP pinning and redirects disabled."""
    effective_transport = transport
    if effective_transport is None:
        effective_transport = SafeHTTPTransport(
            allow_private_lan=allow_private_lan,
            allowed_hosts=allowed_hosts,
            allowed_schemes=allowed_schemes,
            limits=limits if limits is not None else _DEFAULT_LIMITS,
        )
    return httpx.Client(
        transport=effective_transport,
        timeout=timeout,
        follow_redirects=follow_redirects,
        **kwargs,
    )


def create_safe_async_http_client(
    *,
    allow_private_lan: bool = True,
    allowed_hosts: Optional[Iterable[str]] = None,
    allowed_schemes: Iterable[str] = _ALLOWED_SCHEMES,
    timeout: Any = 10.0,
    limits: Optional[httpx.Limits] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    follow_redirects: bool = False,
    **kwargs: Any,
) -> httpx.AsyncClient:
    """Create an asynchronous ``httpx.AsyncClient`` with connect-time IP pinning and redirects disabled."""
    effective_transport = transport
    if effective_transport is None:
        effective_transport = SafeAsyncHTTPTransport(
            allow_private_lan=allow_private_lan,
            allowed_hosts=allowed_hosts,
            allowed_schemes=allowed_schemes,
            limits=limits if limits is not None else _DEFAULT_LIMITS,
        )
    return httpx.AsyncClient(
        transport=effective_transport,
        timeout=timeout,
        follow_redirects=follow_redirects,
        **kwargs,
    )


def create_safe_discord_http_client(
    *,
    timeout: Any = 10.0,
    limits: Optional[httpx.Limits] = None,
    transport: Optional[httpx.BaseTransport] = None,
    **kwargs: Any,
) -> httpx.Client:
    """Create a sync safe client restricted to HTTPS Discord webhook hosts and public IPs."""
    return create_safe_http_client(
        allow_private_lan=False,
        allowed_hosts=_DISCORD_ALLOWED_HOSTS,
        allowed_schemes=("https",),
        timeout=timeout,
        limits=limits,
        transport=transport,
        follow_redirects=False,
        **kwargs,
    )


def create_safe_discord_async_http_client(
    *,
    timeout: Any = 10.0,
    limits: Optional[httpx.Limits] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    **kwargs: Any,
) -> httpx.AsyncClient:
    """Create an async safe client restricted to HTTPS Discord webhook hosts and public IPs."""
    return create_safe_async_http_client(
        allow_private_lan=False,
        allowed_hosts=_DISCORD_ALLOWED_HOSTS,
        allowed_schemes=("https",),
        timeout=timeout,
        limits=limits,
        transport=transport,
        follow_redirects=False,
        **kwargs,
    )
