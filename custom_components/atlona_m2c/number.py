"""Numbers for the Atlona AT-HDR-M2C HASS integration."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.number import NumberEntity, NumberEntityDescription
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import AUDIO_DELAY_RANGE, TONE_RANGE, VOLUME_RANGE
from .coordinator import AtlonaConfigEntry, AtlonaCoordinator
from .entity import AtlonaEntity

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class AtlonaNumberDescription(NumberEntityDescription):
    """Describe one number."""


NUMBERS: tuple[AtlonaNumberDescription, ...] = (
    AtlonaNumberDescription(
        key="volume",
        translation_key="volume",
        native_min_value=VOLUME_RANGE[0],
        native_max_value=VOLUME_RANGE[1],
        native_step=1,
    ),
    AtlonaNumberDescription(
        key="bass",
        translation_key="bass",
        native_min_value=TONE_RANGE[0],
        native_max_value=TONE_RANGE[1],
        native_step=1,
    ),
    AtlonaNumberDescription(
        key="treble",
        translation_key="treble",
        native_min_value=TONE_RANGE[0],
        native_max_value=TONE_RANGE[1],
        native_step=1,
    ),
    AtlonaNumberDescription(
        key="audio_delay",
        translation_key="audio_delay",
        native_min_value=AUDIO_DELAY_RANGE[0],
        native_max_value=AUDIO_DELAY_RANGE[1],
        native_step=1,
        native_unit_of_measurement=UnitOfTime.MILLISECONDS,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AtlonaConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the numbers."""
    coordinator = entry.runtime_data
    async_add_entities(AtlonaNumber(coordinator, description) for description in NUMBERS)


class AtlonaNumber(AtlonaEntity, NumberEntity):
    """A numeric setting."""

    entity_description: AtlonaNumberDescription

    def __init__(
        self, coordinator: AtlonaCoordinator, description: AtlonaNumberDescription
    ) -> None:
        """Create the number."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> float | None:
        """Return the current value."""
        if self.coordinator.data is None:
            return None
        return getattr(self.coordinator.data, self.entity_description.key)

    async def async_set_native_value(self, value: float) -> None:
        """Write a new value."""
        await self.coordinator.async_write(self.entity_description.key, round(value))
