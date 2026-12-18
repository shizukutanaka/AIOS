"""Host and Origin validation shared by the local HTTP daemons."""

from __future__ import annotations

import ipaddress
import socket
from typing import Any
from urllib.parse import urlparse

from aictl.core.constants import (
    HTTP_DEFAULT_PORT,
    HTTPS_DEFAULT_PORT,
    TCP_PORT_MAX,
    TCP_PORT_MIN,
)


def _header(handler: Any, name: str) -> str:
    headers = getattr(handler, "headers", None)
    if headers is None:
        return ""
    value = headers.get(name, "")
    return value if isinstance(value, str) else ""


def _normalise_hostname(host: str) -> str:
    return host.strip().lower().rstrip(".")


def _ascii_host_text(value: str) -> str | None:
    value = value.strip()
    if not value:
        return None
    try:
        value.encode("ascii")
    except UnicodeEncodeError:
        return None
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return None
    return value


def parse_host_header(raw: str) -> tuple[str, int | None] | None:
    """Parse a Host header into a normalized hostname and optional port."""
    value = _ascii_host_text(raw)
    if value is None:
        return None

    host = ""
    port: int | None = None
    if value.startswith("["):
        end = value.find("]")
        if end < 0:
            return None
        host = value[1:end]
        rest = value[end + 1:]
        if rest:
            if not rest.startswith(":"):
                return None
            port_text = rest[1:]
            if not port_text.isdigit() or len(port_text) > 5:
                return None
            port = int(port_text)
    elif value.count(":") > 1:
        return None
    elif ":" in value:
        host, port_text = value.rsplit(":", 1)
        if not port_text.isdigit() or len(port_text) > 5:
            return None
        port = int(port_text)
    else:
        host = value

    host = _normalise_hostname(host)
    if not host or any(ch in host for ch in "/\\?#@%"):
        return None
    if port is not None and not TCP_PORT_MIN <= port <= TCP_PORT_MAX:
        return None
    return host, port


def _ip_address(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    if ":" in host:
        return None
    try:
        return ipaddress.IPv4Address(socket.inet_aton(host))
    except OSError:
        return None


def is_loopback_host(host: str) -> bool:
    """Return whether a normalized hostname names this machine's loopback."""
    if host == "localhost":
        return True
    address = _ip_address(host)
    if address is None:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_loopback


def _is_unspecified_host(host: str) -> bool:
    address = _ip_address(host)
    return address is not None and address.is_unspecified


def _same_host(left: str, right: str) -> bool:
    left = _normalise_hostname(left)
    right = _normalise_hostname(right)
    if left == right:
        return True
    left_ip = _ip_address(left)
    right_ip = _ip_address(right)
    return left_ip is not None and left_ip == right_ip


def _server_attribute(handler: Any, name: str) -> str:
    server = getattr(handler, "server", None)
    value = getattr(server, name, "")
    return _normalise_hostname(value) if isinstance(value, str) else ""


def _server_bind_host(handler: Any) -> str:
    server = getattr(handler, "server", None)
    configured = getattr(server, "aios_bind_host", "")
    if isinstance(configured, str) and configured:
        return _normalise_hostname(configured)
    address = getattr(server, "server_address", None)
    if isinstance(address, tuple) and address and isinstance(address[0], str):
        return _normalise_hostname(address[0])
    return ""


def host_allowed(handler: Any) -> bool:
    """Return whether the request Host is valid for this server's bind scope."""
    raw_host = _header(handler, "Host")
    if not raw_host:
        return True
    parsed = parse_host_header(raw_host)
    if parsed is None:
        return False
    host, _port = parsed
    if is_loopback_host(host):
        return True

    bind_host = _server_bind_host(handler)
    if not bind_host or is_loopback_host(bind_host):
        return False
    if _same_host(host, bind_host):
        return True
    if _is_unspecified_host(bind_host):
        return _ip_address(host) is not None

    server_name = _server_attribute(handler, "server_name")
    return bool(
        server_name
        and not is_loopback_host(server_name)
        and _same_host(host, server_name)
    )


def _parse_origin(raw: str) -> tuple[str, str, int] | None:
    value = _ascii_host_text(raw)
    if value is None:
        return None
    try:
        parsed = urlparse(value)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if parsed.path or parsed.params or parsed.query or parsed.fragment:
        return None
    host = parsed.hostname
    if not host:
        return None
    host = _normalise_hostname(host)
    if not host or any(ch in host for ch in "/\\?#@%"):
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = HTTPS_DEFAULT_PORT if parsed.scheme == "https" else HTTP_DEFAULT_PORT
    elif not TCP_PORT_MIN <= port <= TCP_PORT_MAX:
        return None
    return parsed.scheme, host, port


def origin_allowed(handler: Any) -> bool:
    """Return whether an Origin is the same origin as the request Host."""
    raw_origin = _header(handler, "Origin")
    if not raw_origin:
        return True
    parsed_origin = _parse_origin(raw_origin)
    if parsed_origin is None:
        return False
    scheme, origin_host, origin_port = parsed_origin

    raw_host = _header(handler, "Host")
    parsed_host = parse_host_header(raw_host) if raw_host else None
    if parsed_host is None:
        return False
    host, host_port = parsed_host
    effective_host_port = host_port if host_port is not None else HTTP_DEFAULT_PORT
    return (
        scheme == "http"
        and origin_port == effective_host_port
        and _same_host(origin_host, host)
    )


def validate_host_origin(handler: Any) -> tuple[bool, str]:
    """Validate Host first, then Origin, for an HTTP request handler."""
    if not host_allowed(handler):
        return False, "Host header is not allowed"
    if not origin_allowed(handler):
        return False, "Origin header is not allowed"
    return True, ""


def cors_origin(handler: Any) -> str | None:
    """Return the validated Origin to echo, or None when CORS does not apply."""
    raw_origin = _header(handler, "Origin")
    if not raw_origin:
        return None
    if not host_allowed(handler) or not origin_allowed(handler):
        return None
    return raw_origin.strip()
