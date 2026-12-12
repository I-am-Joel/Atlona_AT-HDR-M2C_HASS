"""Base entity for the Atlona AT-HDR-M2C HASS integration."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER, MODEL
from .coordinator import AtlonaCoordinator


class AtlonaEntity(CoordinatorEntity[AtlonaCoordinator]):
    """Common behaviour of every entity of a unit."""

    _attr_has_entity_name = True
    #: True for entities that come from the web pages (audio/video, host name).
    _needs_web = False

    def __init__(self, coordinator: AtlonaCoordinator, key: str) -> None:
        """Create the entity."""
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._key = key
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer=MANUFACTURER,
            model=MODEL,
        )

    @property
    def available(self) -> bool:
        """Return True when the unit can be read."""
        if not self.coordinator.last_update_success:
            return False
        if self.coordinator.updating_firmware or not self.coordinator.telnet_online:
            return False
        data = self.coordinator.data
        return not (self._needs_web and (data is None or not data.web_ok))
