"""IPv4 endpoints for direct IP links exposed by the operating system."""

import ipaddress
import socket

import psutil


def link_addresses():
    adapters = psutil.net_if_stats()
    endpoints = []
    for name, addresses in psutil.net_if_addrs().items():
        adapter = adapters.get(name)
        if adapter is None or not adapter.isup or name.lower().startswith(("utun", "tailscale")):
            continue
        for address in addresses:
            if address.family != socket.AF_INET:
                continue
            ip = ipaddress.IPv4Address(address.address)
            if not ip.is_loopback and not ip.is_unspecified:
                endpoints.append((name, ip))
    return sorted(endpoints, key=lambda entry: (not entry[1].is_link_local, entry[0], entry[1]))
