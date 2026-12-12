"""Repairs for the Atlona AT-HDR-M2C HASS integration."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant import data_entry_flow
from homeassistant.components.repairs import RepairsFlow
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .const import CONF_MAC, DOMAIN


class SwitchToMacFlow(RepairsFlow):
    """Offer to use the MAC address as the unit's permanent ID.

    A unit added on firmware before 1.1.41 is identified by its IP address, because
    that firmware cannot report a MAC address. After an update it can. Switching
    keeps every entity (their IDs do not depend on the unit ID).
    """

    def __init__(self, entry_id: str, mac: str) -> None:
        """Create the flow."""
        self._entry_id = entry_id
        self._mac = mac

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> data_entry_flow.FlowResult:
        """Start the flow."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> data_entry_flow.FlowResult:
        """Ask for confirmation, then switch."""
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return self.async_abort(reason="entry_gone")
        if user_input is not None:
            for other in self.hass.config_entries.async_entries(DOMAIN):
                if other.entry_id != entry.entry_id and other.unique_id == self._mac:
                    return self.async_abort(reason="mac_in_use")
            self.hass.config_entries.async_update_entry(
                entry, unique_id=self._mac, data={**entry.data, CONF_MAC: self._mac}
            )
            ir.async_delete_issue(self.hass, DOMAIN, f"mac_available_{entry.entry_id}")
            return self.async_create_entry(data={})
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            description_placeholders={"name": entry.title, "mac": self._mac},
        )


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, str | int | float | None] | None
) -> RepairsFlow:
    """Create the flow for a fixable issue."""
    assert data is not None
    return SwitchToMacFlow(str(data["entry_id"]), str(data["mac"]))
