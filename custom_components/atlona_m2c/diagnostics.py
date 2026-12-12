"""Diagnostics for the Atlona AT-HDR-M2C HASS integration."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from .const import CONF_MAC
from .coordinator import AtlonaConfigEntry

TO_REDACT = {CONF_HOST, CONF_PASSWORD, CONF_USERNAME, CONF_MAC, "ip", "netmask", "gateway", "mac", "hostname"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: AtlonaConfigEntry
) -> dict[str, Any]:
    """Return diagnostics (addresses, names and the password are redacted)."""
    coordinator = entry.runtime_data
    return {
        "entry": async_redact_data(dict(entry.data), TO_REDACT),
        "options": dict(entry.options),
        "unique_id_is_mac": bool(entry.unique_id and ":" in entry.unique_id),
        "telnet_online": coordinator.telnet_online,
        "data": async_redact_data(asdict(coordinator.data), TO_REDACT) if coordinator.data else None,
    }
