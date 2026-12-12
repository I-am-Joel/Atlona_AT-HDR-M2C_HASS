"""Changing a unit's network settings (this WRITES to the unit)."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
from dataclasses import dataclass

from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .coordinator import AtlonaCoordinator
from .protocol import AtlonaError, TelnetSession
from .unit import UnitIdentity, probe_unit, same_unit, valid_ipv4, valid_netmask

_LOGGER = logging.getLogger(__name__)

FIND_UNIT_SECONDS = 40
FIND_UNIT_STEP = 3
SETTLE_SECONDS = 4
PING_PORTS = (80, 23, 443, 22)


@dataclass
class NetworkChange:
    """Outcome of a network change."""

    ok: bool
    message: str


def check_new_address(ip: str, mask: str, gateway: str, current_ip: str | None) -> str | None:
    """Return the reason an address set is unusable, or None when it is fine."""
    if not valid_ipv4(ip):
        return "invalid_ip"
    if not valid_netmask(mask):
        return "invalid_netmask"
    if not valid_ipv4(gateway):
        return "invalid_gateway"
    addr = ipaddress.IPv4Address(ip.strip())
    if addr.is_loopback or addr.is_multicast or addr.is_unspecified or addr.is_link_local:
        return "invalid_ip"
    iface = ipaddress.IPv4Interface(f"{ip.strip()}/{mask.strip()}")
    if addr in (iface.network.network_address, iface.network.broadcast_address):
        return "invalid_ip"
    gate = ipaddress.IPv4Address(gateway.strip())
    if gate not in iface.network or gate == addr:
        return "invalid_gateway"
    if current_ip and ip.strip() == current_ip:
        return "same_ip"
    return None


async def async_address_answers(ip: str) -> bool:
    """Return True when something already answers at ``ip`` (ping or the usual ports)."""
    try:
        from icmplib import async_ping

        reply = await async_ping(ip, count=1, timeout=1, privileged=False)
        if reply.is_alive:
            return True
    except Exception:
        pass

    async def port_open(port: int) -> bool:
        try:
            _r, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), 1.5)
        except (OSError, TimeoutError):
            return False
        writer.close()
        return True

    return any(await asyncio.gather(*(port_open(p) for p in PING_PORTS)))


async def _find_unit(
    hass: HomeAssistant, coordinator: AtlonaCoordinator, host: str
) -> UnitIdentity | None:
    """Look for this unit at ``host`` for a while."""
    session = async_get_clientsession(hass)
    loop = asyncio.get_running_loop()
    end = loop.time() + FIND_UNIT_SECONDS
    while True:
        await asyncio.sleep(FIND_UNIT_STEP)
        try:
            found = await probe_unit(
                session,
                host,
                coordinator.telnet_port,
                coordinator.web_port,
                coordinator.username,
                coordinator.password,
            )
        except AtlonaError:
            found = None
        if found is not None and same_unit(
            coordinator.stored_mac or (coordinator.data.mac if coordinator.data else None),
            found,
        ):
            return found
        if loop.time() >= end:
            return None


async def async_change_network(
    hass: HomeAssistant,
    coordinator: AtlonaCoordinator,
    mode: str,
    ip: str,
    mask: str,
    gateway: str,
) -> NetworkChange:
    """Write a static address (or DHCP) to the unit and find it again."""
    entry = coordinator.config_entry
    old_host = coordinator.host
    on_dhcp = bool(
        coordinator.data
        and coordinator.data.address_type
        and "dhcp" in coordinator.data.address_type.lower()
    )
    async with coordinator.paused():
        try:
            session = TelnetSession(
                old_host, coordinator.telnet_port, coordinator.username, coordinator.password
            )
            await session.connect()
            try:
                if mode == "dhcp":
                    _LOGGER.warning("Switching %s to DHCP", old_host)
                    await session.send_expecting_drop("IPDHCP on")
                else:
                    if on_dhcp:
                        # IPStatic only applies with DHCP off.
                        await session.send_expecting_drop("IPDHCP off")
                        await asyncio.sleep(SETTLE_SECONDS)
                        session = TelnetSession(
                            old_host,
                            coordinator.telnet_port,
                            coordinator.username,
                            coordinator.password,
                        )
                        await session.connect()
                    _LOGGER.warning("Changing the address of %s to %s", old_host, ip)
                    await session.send_expecting_drop(f"IPStatic {ip} {mask} {gateway}")
            finally:
                await session.close(notify=False)
        except AtlonaError as err:
            return NetworkChange(False, f"The unit could not be told: {err}. Nothing was changed.")

        if mode == "dhcp":
            await asyncio.sleep(SETTLE_SECONDS)
            return NetworkChange(
                True,
                "The unit was told to use DHCP. Its new address is not known to Home Assistant: "
                "it will show as unavailable until you enter that address under Reconfigure.",
            )

        found = await _find_unit(hass, coordinator, ip)
        if found is not None:
            hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_HOST: ip})
            return NetworkChange(
                True, f"The unit now answers at {ip}. The address Home Assistant uses was updated."
            )
        # Not at the new address: is it still at the old one?
        try:
            still = await probe_unit(
                async_get_clientsession(hass),
                old_host,
                coordinator.telnet_port,
                coordinator.web_port,
                coordinator.username,
                coordinator.password,
            )
        except AtlonaError:
            still = None
        if still is not None:
            return NetworkChange(
                False,
                f"The unit still answers at {old_host}, so the new address did not take effect. "
                "Nothing was changed in Home Assistant.",
            )
        return NetworkChange(
            False,
            f"The unit did not answer at {ip} or at {old_host}. The address Home Assistant uses was "
            f"left as {old_host}; once you know where the unit is, enter it under Reconfigure.",
        )
