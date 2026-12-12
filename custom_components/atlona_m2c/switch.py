"""Switches for the Atlona AT-HDR-M2C HASS integration."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import AtlonaConfigEntry, AtlonaCoordinator
from .entity import AtlonaEntity

PARALLEL_UPDATES = 1

SWITCHES: tuple[SwitchEntityDescription, ...] = (
    SwitchEntityDescription(key="mute", translation_key="mute"),
    SwitchEntityDescription(key="audio_out", translation_key="audio_out"),
    SwitchEntityDescription(key="hdcp", translation_key="hdcp"),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AtlonaConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the switches."""
    coordinator = entry.runtime_data
    async_add_entities(AtlonaSwitch(coordinator, description) for description in SWITCHES)


class AtlonaSwitch(AtlonaEntity, SwitchEntity):
    """An on/off setting."""

    def __init__(
        self, coordinator: AtlonaCoordinator, description: SwitchEntityDescription
    ) -> None:
        """Create the switch."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        """Return True when the setting is on."""
        if self.coordinator.data is None:
            return None
        return getattr(self.coordinator.data, self.entity_description.key)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the setting on."""
        await self.coordinator.async_write(self.entity_description.key, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the setting off."""
        await self.coordinator.async_write(self.entity_description.key, False)
