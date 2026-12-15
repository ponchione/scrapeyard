"""Stable connected-address policy shared by URL checks and host firewalls.

The reviewed ranges are based on the IANA IPv4 and IPv6 special-purpose
registries as updated 2025-10-09. They are intentionally fixed rather than
delegating the security boundary to Python-version-specific ``is_global``
tables. The policy is stricter for special-purpose blocks whose small public
exceptions are not useful scrape destinations (notably ``192.0.0.0/24``).
"""

from __future__ import annotations

import ipaddress

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


def _networks(*values: str) -> tuple[IPNetwork, ...]:
    return tuple(ipaddress.ip_network(value) for value in values)


# Globally reachable exceptions inside the otherwise special-purpose
# 2001::/23 block. These rules must precede the deny rule in both consumers.
PUBLIC_ADDRESS_EXCEPTIONS: tuple[IPNetwork, ...] = _networks(
    "2001:1::1/128",
    "2001:1::2/128",
    "2001:1::3/128",
    "2001:3::/32",
    "2001:4:112::/48",
    "2001:20::/28",
    "2001:30::/28",
)

DENIED_ADDRESS_NETWORKS: tuple[IPNetwork, ...] = _networks(
    # IPv4 non-public, multicast, documentation, and reserved destinations.
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.0.0.0/24",
    "192.0.2.0/24",
    "192.88.99.0/24",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "198.51.100.0/24",
    "203.0.113.0/24",
    "224.0.0.0/4",
    "240.0.0.0/4",
    # IPv6 special-purpose, transition, documentation, local, and multicast.
    # ::/96 is the unspecified and loopback addresses and the deprecated
    # IPv4-compatible form (::a.b.c.d); ::ffff:0:0:0/96 is IPv4-translated
    # (SIIT). Neither is a real destination, and both can spell an IPv4 one.
    "::/96",
    "::ffff:0:0:0/96",
    "64:ff9b:1::/48",
    "100::/64",
    "100:0:0:1::/64",
    "2001::/23",
    "2001:db8::/32",
    "2002::/16",
    "3fff::/20",
    "5f00::/16",
    "fc00::/7",
    "fe80::/10",
    # Site-local, deprecated by RFC 3879.
    "fec0::/10",
    "ff00::/8",
)

def _compile_masks(
    networks: tuple[IPNetwork, ...],
    version: int,
) -> tuple[tuple[int, int], ...]:
    return tuple(
        (int(network.network_address), int(network.netmask))
        for network in networks
        if network.version == version
    )


_ALLOW_V4 = _compile_masks(PUBLIC_ADDRESS_EXCEPTIONS, 4)
_ALLOW_V6 = _compile_masks(PUBLIC_ADDRESS_EXCEPTIONS, 6)
_DENY_V4 = _compile_masks(DENIED_ADDRESS_NETWORKS, 4)
_DENY_V6 = _compile_masks(DENIED_ADDRESS_NETWORKS, 6)

# IPv6 /96 prefixes that embed an IPv4 address in their low 32 bits and are not
# already unconditionally denied above (Teredo 2001::/23, 6to4 2002::/16, and
# local NAT64 64:ff9b:1::/48 are all unconditionally denied).
_EMBEDDED_IPV4_PREFIXES = (
    int(ipaddress.IPv6Network("::ffff:0:0/96").network_address) >> 32,
    int(ipaddress.IPv6Network("64:ff9b::/96").network_address) >> 32,
)


def _ipv4_int_is_blocked(value: int) -> bool:
    for network, mask in _ALLOW_V4:
        if (value & mask) == network:
            return False
    for network, mask in _DENY_V4:
        if (value & mask) == network:
            return True
    return False


def ip_is_blocked(address: IPAddress) -> bool:
    """Return whether the reviewed policy rejects a connected destination."""

    value = int(address)
    if address.version == 4:
        return _ipv4_int_is_blocked(value)
    for network, mask in _ALLOW_V6:
        if (value & mask) == network:
            return False
    for network, mask in _DENY_V6:
        if (value & mask) == network:
            return True
    if (value >> 32) in _EMBEDDED_IPV4_PREFIXES:
        return _ipv4_int_is_blocked(value & 0xFFFFFFFF)
    return False
