"""Sensors for the Atlona AT-HDR-M2C HASS integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.const import EntityCategory, UnitOfFrequency
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import AtlonaConfigEntry, AtlonaCoordinator, UnitData
from .entity import AtlonaEntity

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class AtlonaSensorDescription(SensorEntityDescription):
    """Describe one sensor."""

    value_fn: Callable[[UnitData], str | float | None]
    needs_web: bool = False


def _av(attr: str) -> Callable[[UnitData], str | float | None]:
    def value(data: UnitData) -> str | float | None:
        return getattr(data.av, attr) if data.av is not None else None

    return value


SENSORS: tuple[AtlonaSensorDescription, ...] = (
    AtlonaSensorDescription(
        key="audio_format",
        translation_key="audio_format",
        value_fn=_av("audio_format"),
        needs_web=True,
    ),
    AtlonaSensorDescription(
        key="sample_rate",
        translation_key="sample_rate",
        device_class=SensorDeviceClass.FREQUENCY,
        native_unit_of_measurement=UnitOfFrequency.KILOHERTZ,
        suggested_display_precision=1,
        value_fn=_av("sample_rate_khz"),
        needs_web=True,
    ),
    AtlonaSensorDescription(
        key="channels",
        translation_key="channels",
        value_fn=_av("channels"),
        needs_web=True,
    ),
    AtlonaSensorDescription(
        key="video_format",
        translation_key="video_format",
        value_fn=_av("video_format"),
        needs_web=True,
    ),
    AtlonaSensorDescription(
        key="colour_space",
        translation_key="colour_space",
        value_fn=_av("colour_space"),
        needs_web=True,
    ),
    AtlonaSensorDescription(
        key="colour_depth",
        translation_key="colour_depth",
        value_fn=_av("colour_depth"),
        needs_web=True,
    ),
    AtlonaSensorDescription(
        key="firmware",
        translation_key="firmware",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.firmware,
    ),
    AtlonaSensorDescription(
        key="boot_version",
        translation_key="boot_version",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.boot,
    ),
    AtlonaSensorDescription(
        key="ip_address",
        translation_key="ip_address",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.ip,
    ),
    AtlonaSensorDescription(
        key="host_name",
        translation_key="host_name",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.hostname,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AtlonaConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the sensors."""
    coordinator = entry.runtime_data
    async_add_entities(AtlonaSensor(coordinator, description) for description in SENSORS)


class AtlonaSensor(AtlonaEntity, SensorEntity):
    """A read-only value from the unit."""

    entity_description: AtlonaSensorDescription

    def __init__(
        self, coordinator: AtlonaCoordinator, description: AtlonaSensorDescription
    ) -> None:
        """Create the sensor."""
        super().__init__(coordinator, description.key)
        self.entity_description = description
        self._needs_web = description.needs_web

    @property
    def native_value(self) -> str | float | None:
        """Return the value."""
        if self.coordinator.data is None:
            return None
        return self.entity_description.value_fn(self.coordinator.data)
