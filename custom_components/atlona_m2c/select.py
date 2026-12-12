"""The Prefer Timing selector for the Atlona AT-HDR-M2C HASS integration."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import (
    PREFER_TIMING,
    PREFER_TIMING_HDMI_OUT,
    PREFER_TIMING_HDMI_PCM2,
)
from .coordinator import AtlonaConfigEntry, AtlonaCoordinator
from .entity import AtlonaEntity

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AtlonaConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the selector."""
    async_add_entities([AtlonaPreferTiming(entry.runtime_data)])


class AtlonaPreferTiming(AtlonaEntity, SelectEntity):
    """Prefer Timing: the timing the unit asks the source for."""

    _attr_translation_key = "prefer_timing"
    _needs_web = True  # the setting can only be read from the web page

    def __init__(self, coordinator: AtlonaCoordinator) -> None:
        """Create the selector."""
        super().__init__(coordinator, "prefer_timing")

    def _allowed(self) -> dict[int, str]:
        """Return the timings this unit offers (the unit marks some as unavailable)."""
        data = self.coordinator.data
        allowed = dict(PREFER_TIMING)
        if data is None:
            return allowed
        if not data.hdmi_out_available:
            allowed.pop(PREFER_TIMING_HDMI_OUT, None)
        if not data.hdmi_pcm2_available:
            allowed.pop(PREFER_TIMING_HDMI_PCM2, None)
        if data.pref_timing in PREFER_TIMING:
            # Never hide the option the unit is on now.
            allowed[data.pref_timing] = PREFER_TIMING[data.pref_timing]
        return dict(sorted(allowed.items()))

    @property
    def options(self) -> list[str]:
        """Return the available timings."""
        return list(self._allowed().values())

    @property
    def current_option(self) -> str | None:
        """Return the timing in use."""
        data = self.coordinator.data
        if data is None or data.pref_timing is None:
            return None
        return PREFER_TIMING.get(data.pref_timing)

    async def async_select_option(self, option: str) -> None:
        """Change the timing."""
        for index, label in self._allowed().items():
            if label == option:
                await self.coordinator.async_write("pref_timing", index)
                return
        raise ServiceValidationError(f"{option} is not available on this unit")
