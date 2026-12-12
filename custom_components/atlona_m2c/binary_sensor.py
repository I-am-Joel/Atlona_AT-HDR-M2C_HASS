"""Binary sensors for the Atlona AT-HDR-M2C HASS integration."""

from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import AtlonaConfigEntry, AtlonaCoordinator
from .entity import AtlonaEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AtlonaConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the binary sensors."""
    async_add_entities([AtlonaSignalPresent(entry.runtime_data)])


class AtlonaSignalPresent(AtlonaEntity, BinarySensorEntity):
    """On while the unit sees a video signal (its Info page does not say "No Signal")."""

    _attr_translation_key = "signal_present"
    _needs_web = True

    def __init__(self, coordinator: AtlonaCoordinator) -> None:
        """Create the sensor."""
        super().__init__(coordinator, "signal_present")

    @property
    def is_on(self) -> bool | None:
        """Return True when a signal is present."""
        data = self.coordinator.data
        if data is None or data.av is None:
            return None
        return data.av.signal
