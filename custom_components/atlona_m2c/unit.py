"""Identify a unit by logging in to it (used by setup, reconfigure and network changes)."""

from __future__ import annotations

import ipaddress
import logging
from dataclasses import dataclass

import aiohttp

from .protocol import (
    AtlonaCommandError,
    AtlonaError,
    SystemStatus,
    TelnetSession,
    WebSession,
    parse_info,
    parse_ipcfg,
    parse_system_status,
)

_LOGGER = logging.getLogger(__name__)


@dataclass
class UnitIdentity:
    """What a unit says about itself."""

    mac: str | None
    model: str | None
    firmware: str | None
    hostname: str | None
    ip: str | None
    netmask: str | None
    gateway: str | None
    address_type: str | None


async def probe_unit(
    session: aiohttp.ClientSession,
    host: str,
    telnet_port: int,
    web_port: int,
    username: str,
    password: str,
) -> UnitIdentity:
    """Log in by Telnet and web and read the unit's identity.

    Raises an AtlonaError subclass when the unit cannot be reached, refuses the
    login, or does not answer. The MAC address is only known on firmware 1.1.41
    and later (``System sta``); older firmware returns None for it.
    """
    telnet = TelnetSession(host, telnet_port, username, password)
    await telnet.connect()
    try:
        try:
            status = parse_system_status(
                await telnet.request("System sta", multiline=True)
            )
        except AtlonaCommandError:
            status = SystemStatus()
        cfg = parse_ipcfg(await telnet.request("IPCFG", multiline=True))
    finally:
        await telnet.close(notify=False)

    web = WebSession(session, host, web_port, username, password)
    info_payload = await web.read("info")
    device, _av = parse_info(info_payload)
    hostname = status.hostname
    if hostname is None:
        try:
            sys_payload = await web.read("sys")
        except AtlonaError:
            sys_payload = {}
        raw = sys_payload.get("hostname")
        hostname = str(raw).strip() if raw else None

    return UnitIdentity(
        mac=status.mac,
        model=status.model or device.model,
        firmware=device.firmware or status.firmware,
        hostname=hostname or None,
        ip=cfg.ip or status.ip,
        netmask=cfg.netmask or status.netmask,
        gateway=cfg.gateway or status.gateway,
        address_type=status.address_type,
    )


def same_unit(known_mac: str | None, found: UnitIdentity) -> bool:
    """Decide whether the unit that answered is the unit that was expected.

    With a MAC address the MAC must match. Without one (firmware before 1.1.41)
    the only check possible is that the answering unit is an AT-HDR-M2C, so a
    different M2C at the same address would be accepted; the dialogues say so.
    """
    if known_mac:
        return found.mac is not None and found.mac == known_mac
    return _norm_model(found.model) in ("", "AT-HDR-M2C")


def _norm_model(model: str | None) -> str:
    """Return a model name in one spelling (the unit writes AT_HDR-M2C and AT-HDR-M2C)."""
    return (model or "").upper().replace("_", "-").strip()


def valid_ipv4(text: str) -> bool:
    """Return True for a dotted-quad IPv4 address."""
    try:
        ipaddress.IPv4Address(text.strip())
    except ValueError:
        return False
    return True


def valid_netmask(text: str) -> bool:
    """Return True for a contiguous IPv4 subnet mask such as 255.255.0.0."""
    try:
        net = ipaddress.IPv4Network(f"0.0.0.0/{text.strip()}")
    except ValueError:
        return False
    return str(net.netmask) == text.strip() and text.strip() != "0.0.0.0"
