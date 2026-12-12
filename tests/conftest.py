"""Fixtures for the Atlona AT-HDR-M2C HASS tests."""

from __future__ import annotations

from collections.abc import AsyncIterator, Generator
from unittest.mock import patch

import pytest
import pytest_socket
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.atlona_m2c import const, coordinator
from custom_components.atlona_m2c.const import (
    CONF_MAC,
    CONF_TELNET_PORT,
    CONF_WEB_PORT,
    DOMAIN,
)

from .mock_unit import MockUnit


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Let Home Assistant load the integration from this repository."""


@pytest.fixture(autouse=True)
def fast_timings() -> Generator[None]:
    """Shorten the waits so the tests run quickly."""
    with (
        patch.object(coordinator, "AV_SETTLE_SECONDS", 0.05),
        patch.object(const, "AV_SETTLE_SECONDS", 0.05),
        patch("custom_components.atlona_m2c.firmware.FIRMWARE_REBOOT_DELAY", 0.05),
        patch("custom_components.atlona_m2c.firmware.FIRMWARE_RESTART_GRACE_SECONDS", 1.5),
        patch("custom_components.atlona_m2c.firmware.FIRMWARE_POLL_SECONDS", 0.05),
        patch("custom_components.atlona_m2c.firmware.FIRMWARE_BACK_STEP_SECONDS", 0.1),
        patch("custom_components.atlona_m2c.firmware.FIRMWARE_WAIT_BACK_SECONDS", 20),
        patch("custom_components.atlona_m2c.network.FIND_UNIT_STEP", 0.2),
        patch("custom_components.atlona_m2c.network.FIND_UNIT_SECONDS", 3),
        patch("custom_components.atlona_m2c.network.SETTLE_SECONDS", 0.1),
        patch("custom_components.atlona_m2c.network.async_address_answers", return_value=False),
        patch.object(coordinator, "RECONNECT_DELAYS", (0.1, 0.2)),
    ):
        yield


@pytest.fixture
async def unit(socket_enabled: None) -> AsyncIterator[MockUnit]:
    """A running simulated unit (firmware 1.1.44, reports a MAC address)."""
    pytest_socket.socket_allow_hosts(["127.0.0.1", "127.0.0.2"])
    mock = MockUnit()
    await mock.start()
    yield mock
    await mock.stop()
    pytest_socket.socket_allow_hosts(["127.0.0.1"])


@pytest.fixture
async def old_unit(socket_enabled: None) -> AsyncIterator[MockUnit]:
    """A simulated unit on old firmware: no System sta, so no MAC address."""
    pytest_socket.socket_allow_hosts(["127.0.0.1", "127.0.0.2"])
    mock = MockUnit(firmware="1.1.22", system_sta=False)
    await mock.start()
    yield mock
    await mock.stop()
    pytest_socket.socket_allow_hosts(["127.0.0.1"])


def entry_for(unit: MockUnit, **extra: object) -> MockConfigEntry:
    """Build a config entry for a simulated unit."""
    data = {
        "host": "127.0.0.1",
        CONF_TELNET_PORT: unit.telnet_port,
        CONF_WEB_PORT: unit.web_port,
        "username": "hass",
        "password": "secret",
    }
    unique = unit.mac.lower() if unit.system_sta else "127.0.0.1"
    if unit.system_sta:
        data[CONF_MAC] = unit.mac.lower()
    data.update(extra)
    return MockConfigEntry(
        domain=DOMAIN,
        title="AT-HDR-M2C test",
        data=data,
        unique_id=unique,
    )
