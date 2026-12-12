"""Helpers shared by the tests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.atlona_m2c.const import DOMAIN


def eid(hass: HomeAssistant, entry: ConfigEntry, platform: str, key: str) -> str:
    """Return the entity_id of one of the unit's entities."""
    found = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{entry.entry_id}_{key}")
    assert found is not None, f"no {platform} entity for {key}"
    return found


async def setup(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Add and set up an entry."""
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def wait_for(check: Callable[[], bool], seconds: float = 3.0) -> None:
    """Wait until ``check`` is true (real time; the units are simulated)."""
    end = asyncio.get_running_loop().time() + seconds
    while asyncio.get_running_loop().time() < end:
        if check():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met in time")
