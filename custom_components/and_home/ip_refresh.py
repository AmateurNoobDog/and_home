"""Helpers for tracking device IP changes and refreshing config entries."""

from __future__ import annotations

import asyncio
from ipaddress import IPv4Address, ip_address, ip_network
import logging

from homeassistant.components.network import async_get_adapters
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import (
    CONF_HOST,
    CONF_HOST_IP,
    CONF_PORT,
    DEFAULT_PORT,
    DOMAIN,
    MAX_SCAN_HOSTS,
    SCAN_TIMEOUT,
    normalize_mac,
)
from .tcp_client import probe_device

_LOGGER = logging.getLogger(__name__)

_REDISCOVERY_CONCURRENCY = 64


def _is_ipv4(value: str | None) -> bool:
    """Return True if value is a literal IPv4 address."""
    try:
        return isinstance(ip_address(value or ""), IPv4Address)
    except ValueError:
        return False


async def candidate_hosts(hass: HomeAssistant) -> list[str]:
    """Build a deduplicated list of candidate IPv4 hosts to probe."""
    hosts: list[str] = []
    seen: set[str] = set()
    try:
        adapters = await async_get_adapters(hass)
    except Exception as err:  # pragma: no cover
        _LOGGER.warning("Unable to read network adapters: %s", err)
        return hosts

    for adapter in adapters:
        if not adapter["enabled"]:
            continue
        for ip_info in adapter["ipv4"]:
            addr = ip_info["address"]
            prefix = ip_info.get("network_prefix", 24)
            try:
                net = ip_network(f"{addr}/{prefix}", strict=False)
            except (ValueError, TypeError):
                continue
            if net.prefixlen < 16:
                net = ip_network(f"{addr}/16", strict=False)
            last_offset = min(net.num_addresses - 2, MAX_SCAN_HOSTS)
            for offset in range(1, last_offset + 1):
                host = str(net[offset])
                if host not in seen:
                    seen.add(host)
                    hosts.append(host)
    return hosts


async def rediscover_by_mac(
    hass: HomeAssistant, mac: str, port: int = DEFAULT_PORT
) -> tuple[str, int] | None:
    """Scan the LAN for a device with the given MAC; return (ip, port)."""
    target = normalize_mac(mac)
    if not target:
        return None
    hosts = await candidate_hosts(hass)
    semaphore = asyncio.Semaphore(_REDISCOVERY_CONCURRENCY)

    async def probe(host: str) -> str | None:
        async with semaphore:
            info = await probe_device(host, port, timeout=SCAN_TIMEOUT)
            if info and normalize_mac(info.mac) == target:
                return host
        return None

    results = await asyncio.gather(*(probe(h) for h in hosts))
    for host in results:
        if host:
            return host, port
    return None


async def async_update_device_address(
    hass: HomeAssistant, entry: ConfigEntry, ip: str, port: int | None = None
) -> bool:
    """Persist and apply a device's new address without reloading the entry.

    IP-based entries update ``host``; mDNS hostname entries keep ``host`` and
    update ``host_ip`` (the connection fallback / push-map address).
    """
    data = dict(entry.data)
    host = data.get(CONF_HOST, "")
    old_ip = data.get(CONF_HOST_IP)
    if old_ip is None and _is_ipv4(host):
        old_ip = host
    new_port = port or data.get(CONF_PORT, DEFAULT_PORT)

    if old_ip == ip and new_port == data.get(CONF_PORT, DEFAULT_PORT):
        return False

    if _is_ipv4(host):
        data[CONF_HOST] = ip
        data.pop(CONF_HOST_IP, None)
    else:
        data[CONF_HOST_IP] = ip
    data[CONF_PORT] = new_port

    hass.config_entries.async_update_entry(entry, data=data)
    _LOGGER.info(
        "AND Home device %s address updated: %s -> %s", entry.title, old_ip, ip
    )

    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator is not None:
        coordinator.client.set_host(data[CONF_HOST], data.get(CONF_HOST_IP), new_port)
        from .push_server import PushServer

        PushServer.get_instance(hass).register(entry)
    return True
