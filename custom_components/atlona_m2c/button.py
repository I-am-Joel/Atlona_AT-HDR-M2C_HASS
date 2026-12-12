"""The Refresh button for the Atlona AT-HDR-M2C HASS integration."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import AtlonaConfigEntry, AtlonaCoordinator
from .entity import AtlonaEntity

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AtlonaConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the button."""
    async_add_entities([AtlonaRefreshButton(entry.runtime_data)])


class AtlonaRefreshButton(AtlonaEntity, ButtonEntity):
    """Read everything from the unit now."""

    _attr_translation_key = "refresh"

    def __init__(self, coordinator: AtlonaCoordinator) -> None:
        """Create the button."""
        super().__init__(coordinator, "refresh")

    @property
    def available(self) -> bool:
        """Stay pressable while the unit is offline: pressing it tries to reconnect."""
        return not self.coordinator.updating_firmware

    async def async_press(self) -> None:
        """Refresh now."""
        await self.coordinator.async_refresh_now()
