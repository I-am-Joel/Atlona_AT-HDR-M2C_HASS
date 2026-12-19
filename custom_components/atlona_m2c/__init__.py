"""The Atlona AT-HDR-M2C HASS integration."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import (
    config_validation as cv,
)
from homeassistant.helpers import (
    device_registry as dr,
)
from homeassistant.helpers import (
    entity_registry as er,
)
from homeassistant.helpers import (
    issue_registry as ir,
)
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC
from homeassistant.helpers.typing import ConfigType
from homeassistant.util.hass_dict import HassKey

from .const import (
    ATTR_DELAY,
    CONF_MAC,
    DEFAULT_REFRESH_DELAY,
    DOMAIN,
    MAC_RE,
    SERVICE_REFRESH,
)
from .coordinator import AtlonaConfigEntry, AtlonaCoordinator
from .firmware import FirmwareStore

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

REFRESH_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_DELAY, default=DEFAULT_REFRESH_DELAY): vol.All(
            vol.Coerce(float), vol.Range(min=0, max=3600)
        ),
        vol.Optional("entity_id"): cv.comp_entity_ids_or_uuids,
        vol.Optional("device_id"): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional("area_id"): vol.All(cv.ensure_list, [cv.string]),
    }
)


@dataclass
class AtlonaDomainData:
    """Things shared by every unit."""

    store: FirmwareStore
    firmware_lock: asyncio.Lock


DOMAIN_DATA: HassKey[AtlonaDomainData] = HassKey(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the domain: shared firmware store and the refresh action."""
    hass.data[DOMAIN_DATA] = AtlonaDomainData(
        store=FirmwareStore(hass), firmware_lock=asyncio.Lock()
    )

    async def handle_refresh(call: ServiceCall) -> None:
        entries = _entries_for_call(hass, call)
        delay = float(call.data[ATTR_DELAY])
        for entry in entries:
            entry.runtime_data.async_refresh_after(delay)

    hass.services.async_register(
        DOMAIN, SERVICE_REFRESH, handle_refresh, schema=REFRESH_SCHEMA
    )
    return True


def _entries_for_call(hass: HomeAssistant, call: ServiceCall) -> list[AtlonaConfigEntry]:
    """Find the loaded units a service call points at."""
    entry_ids: set[str] = set()
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    for device_id in call.data.get("device_id", []):
        if (device := dev_reg.async_get(device_id)) is not None:
            entry_ids.update(device.config_entries)
    for area_id in call.data.get("area_id", []):
        for device in dr.async_entries_for_area(dev_reg, area_id):
            entry_ids.update(device.config_entries)
    for entity_id in call.data.get("entity_id", []):
        if (entity := ent_reg.async_get(entity_id)) is not None and entity.config_entry_id:
            entry_ids.add(entity.config_entry_id)

    entries = [
        entry
        for entry_id in entry_ids
        if (entry := hass.config_entries.async_get_entry(entry_id)) is not None
        and entry.domain == DOMAIN
        and entry.state is ConfigEntryState.LOADED
    ]
    if not entries:
        raise ServiceValidationError(
            "Choose an Atlona AT-HDR-M2C device or one of its entities to refresh."
        )
    return entries


async def async_setup_entry(hass: HomeAssistant, entry: AtlonaConfigEntry) -> bool:
    """Set up one unit."""
    await hass.data[DOMAIN_DATA].store.async_load()
    coordinator = AtlonaCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    _register_device(hass, entry, coordinator)
    entry.async_on_unload(coordinator.async_add_listener(lambda: _sync(hass, entry, coordinator)))
    _sync(hass, entry, coordinator)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_options_updated))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: AtlonaConfigEntry) -> bool:
    """Unload one unit."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: AtlonaConfigEntry) -> None:
    """Tidy up when a unit is removed. The firmware folder is deliberately left alone."""
    ir.async_delete_issue(hass, DOMAIN, f"mac_available_{entry.entry_id}")


async def _options_updated(hass: HomeAssistant, entry: AtlonaConfigEntry) -> None:
    """Apply changed options and a changed address without a reload."""
    entry.runtime_data.entry_updated()


def _register_device(
    hass: HomeAssistant, entry: AtlonaConfigEntry, coordinator: AtlonaCoordinator
) -> None:
    data = coordinator.data
    connections = {(CONNECTION_NETWORK_MAC, data.mac)} if data and data.mac else set()
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.entry_id)},
        connections=connections,
        manufacturer="Atlona",
        model="AT-HDR-M2C",
        name=entry.title,
        sw_version=data.firmware if data else None,
    )


@callback
def _sync(hass: HomeAssistant, entry: AtlonaConfigEntry, coordinator: AtlonaCoordinator) -> None:
    """Keep the device record and the MAC-address repair in step with the unit."""
    data = coordinator.data
    if data is None:
        return
    dev_reg = dr.async_get(hass)
    device = next(
        (
            found
            for found in dr.async_entries_for_config_entry(dev_reg, entry.entry_id)
            if (DOMAIN, entry.entry_id) in found.identifiers
        ),
        None,
    )
    if device is not None:
        changes: dict[str, object] = {}
        if data.firmware and device.sw_version != data.firmware:
            changes["sw_version"] = data.firmware
        if data.mac and (CONNECTION_NETWORK_MAC, data.mac) not in device.connections:
            changes["new_connections"] = {*device.connections, (CONNECTION_NETWORK_MAC, data.mac)}
        if changes:
            dev_reg.async_update_device(device.id, **changes)

    issue_id = f"mac_available_{entry.entry_id}"
    if data.mac and not (entry.unique_id and MAC_RE.match(entry.unique_id)):
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="mac_available",
            translation_placeholders={"name": entry.title, "mac": data.mac},
            data={"entry_id": entry.entry_id, "mac": data.mac},
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        if data.mac and entry.data.get(CONF_MAC) != data.mac:
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_MAC: data.mac}
            )
