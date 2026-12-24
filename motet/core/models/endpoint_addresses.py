"""
Motet - Model Endpoint Addresses

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Which addresses a model endpoint may be at. Every address its name
    resolves to must be public, or inside a private range the operator listed
    with its port. A listed range may not cover a metadata or loopback
    address, or a server Motet's own settings name.

Dependencies:
    - motet_sdk.process.egress_proxy: the public-address rule

Usage:
    ranges = parse_private_ranges("10.20.0.0/24:8000")
    why = endpoint_address_refusal("http://10.20.0.5:8000/v1", ranges)     # None, or the reason

Notes:
    - An organization's endpoint gets no ranges: public addresses over HTTPS.
    - Every address a name resolves to is checked, and only a checked one is dialled.
    - ``http`` is accepted only when every address is inside a listed range.
    - Stdlib only: the API, the platform worker and seats all read it. The
      client that dials is ``endpoint_client``, on worker seats alone.
"""

from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from typing import Any, Callable, List, Mapping, Optional, Sequence, Tuple, Union
from urllib.parse import urlsplit

from motet_sdk.process.egress_proxy import refused_address

_Network = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]


class AddressRefused(Exception):
    """A connection not made because of where it would have gone."""


@dataclass(frozen=True)
class PrivateRange:
    """A private address range and the one port the operator opened on it."""

    network: _Network
    port: int

    def holds(self, address: str, port: int) -> bool:
        if port != self.port:
            return False
        ip = ipaddress.ip_address(address.split("%", 1)[0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        return ip.version == self.network.version and ip in self.network

    def __str__(self) -> str:
        if self.network.version == 6:
            return f"[{self.network}]:{self.port}"
        return f"{self.network}:{self.port}"


def parse_private_range(text: str) -> PrivateRange:
    """``10.0.0.0/24:8000`` or ``[fd00::/8]:8000``; ValueError naming what is wrong."""
    value = (text or "").strip()
    host, separator, port_text = value.rpartition(":")
    if not separator or not port_text.isdigit() or not host:
        raise ValueError(f"{value!r} is not a range with a port, such as 10.0.0.0/24:8000")
    port = int(port_text)
    if not 0 < port < 65536:
        raise ValueError(f"{value!r} has no usable port")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    elif ":" in host:
        raise ValueError(f"{value!r}: write an IPv6 range in brackets, such as [fd00::/8]:8000")
    try:
        network = ipaddress.ip_network(host, strict=True)
    except ValueError as exc:
        raise ValueError(f"{value!r} is not an address range ({exc})") from None
    return PrivateRange(network, port)


def parse_private_ranges(text: Union[str, Sequence[str], None]) -> Tuple[PrivateRange, ...]:
    items = text.split(",") if isinstance(text, str) else list(text or [])
    return tuple(parse_private_range(item) for item in items if str(item).strip())


def address_refusal(address: str, port: int, ranges: Sequence[PrivateRange]) -> Optional[str]:
    """Why ``address:port`` may not be dialled, or None."""
    if any(listed.holds(address, port) for listed in ranges):
        return None
    return refused_address(address)


def checked_addresses(host: str, port: int, ranges: Sequence[PrivateRange], infos: Sequence[Any], *,
                      plaintext: bool = False) -> Tuple[Optional[str], List[str]]:
    """(why the answer is refused or None, the addresses to dial).

    A name with an address in a listed range is dialled at those addresses
    alone, so another address it also has (Docker Desktop answers
    ``host.docker.internal`` with an IPv4 and an IPv6 one) is never used.
    With none listed, one refused address refuses the whole answer.
    ``plaintext`` (an ``http`` connection) is allowed to listed addresses only.
    """
    addresses = list(dict.fromkeys(info[4][0] for info in infos))
    if not addresses:
        return f"{host!r} does not resolve", []
    listed = [a for a in addresses if any(r.holds(a, port) for r in ranges)]
    if listed:
        return None, listed
    if plaintext:
        return "the endpoint must use https: http is accepted only inside a listed private range", []
    for address in addresses:
        why = address_refusal(address, port, ranges)
        if why:
            return f"{host!r} port {port} resolves to {address}, {why}", []
    return None, addresses


def endpoint_address_refusal(
    url: str,
    ranges: Sequence[PrivateRange] = (),
    *,
    resolver: Callable[..., Any] = socket.getaddrinfo,
) -> Optional[str]:
    """Why an endpoint's base URL is refused, or None: its shape, then every address it resolves to."""
    from motet.core.security.endpoint_urls import endpoint_url_refusal

    shape = endpoint_url_refusal(url, allow_private=bool(ranges), resolve=False)
    if shape:
        return shape
    parts = urlsplit(url.strip())
    host = parts.hostname or ""
    port = parts.port or (80 if parts.scheme == "http" else 443)
    try:
        infos = resolver(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        return f"{host!r} does not resolve ({exc})"
    why, _addresses = checked_addresses(host, port, ranges, infos, plaintext=parts.scheme == "http")
    return why


# Never a model server's: this machine, link-local (cloud metadata among it) and "any address".
_NEVER_LISTED = tuple(ipaddress.ip_network(text) for text in (
    "0.0.0.0/8", "127.0.0.0/8", "169.254.0.0/16", "::/128", "::1/128", "fe80::/10", "fd00:ec2::254/128",
))
_ADDRESS_SETTING = ("_URL", "_URI", "_ENDPOINT", "_DSN")


def stack_range_refusal(ranges: Sequence[PrivateRange], environ: Mapping[str, str],
                        resolver: Optional[Callable[..., Any]] = None) -> Optional[str]:
    """Why a stack with these settings must not start with ``ranges``, or None.

    A listed range may not cover a metadata or loopback address, a server one
    of Motet's ``MOTET_…_URL`` settings names, or the Firecracker seats'
    networks. Only the setting's name is reported, never its value.
    """
    if not ranges:
        return None
    resolve = resolver or socket.getaddrinfo
    refused = list(_NEVER_LISTED)
    if environ.get("MOTET_LIFECYCLE_FC_BASE_URL"):
        refused.append(ipaddress.ip_network(f"10.{int(environ.get('MOTET_FC_HOST_SUBNET_OCTET') or 77)}.0.0/16"))
    for found in ranges:
        for network in refused:
            if found.network.version == network.version and found.network.overlaps(network):
                return f"the private range {found} covers {network}, which no model endpoint may reach"
    for name, value in sorted(environ.items()):
        if not (name.startswith("MOTET_") and name.endswith(_ADDRESS_SETTING) and value):
            continue
        try:
            host = urlsplit(value if "://" in value else f"//{value}").hostname
            infos = resolve(host, None, type=socket.SOCK_STREAM) if host else []
        except (OSError, ValueError):
            continue  # A name that does not resolve here is no address to protect.
        for info in infos:
            address = ipaddress.ip_address(str(info[4][0]).split("%")[0])
            for found in ranges:
                if address.version == found.network.version and address in found.network:
                    return (f"the private range {found} covers the server {name} names ({address}); "
                            "list only the model servers' addresses")
    return None


__all__ = [
    "AddressRefused",
    "PrivateRange",
    "address_refusal",
    "checked_addresses",
    "endpoint_address_refusal",
    "parse_private_range",
    "parse_private_ranges",
    "stack_range_refusal",
]
