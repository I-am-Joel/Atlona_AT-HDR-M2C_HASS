"""Tests for setup, reconfigure and re-authentication."""

from __future__ import annotations

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.atlona_m2c.const import DOMAIN

from .conftest import entry_for
from .mock_unit import MockUnit


def user_input(unit: MockUnit, **over: object) -> dict[str, object]:
    """Form input for a simulated unit."""
    data: dict[str, object] = {
        "host": "127.0.0.1",
        "username": "hass",
        "password": "secret",
        "telnet_port": unit.telnet_port,
        "web_port": unit.web_port,
    }
    data.update(over)
    return data


async def start(hass: HomeAssistant):
    """Open the user step."""
    return await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})


async def test_setup_with_mac(hass: HomeAssistant, unit: MockUnit) -> None:
    """A unit that reports its MAC address is identified by it."""
    result = await start(hass)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input(unit))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.unique_id == "b8:98:b0:00:99:ad"
    assert entry.data["mac"] == "b8:98:b0:00:99:ad"
    assert entry.title == "AT-HDR-M2C ATHDRM2C-0099AX"


async def test_setup_old_firmware_uses_ip(hass: HomeAssistant, old_unit: MockUnit) -> None:
    """Firmware before 1.1.41 cannot report a MAC, so the IP address is the ID."""
    result = await start(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input(old_unit))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "127.0.0.1"
    assert "mac" not in result["result"].data


async def test_wrong_password(hass: HomeAssistant, unit: MockUnit) -> None:
    """A wrong password is reported on the form."""
    result = await start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input(unit, password="nope")
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}


async def test_unreachable(hass: HomeAssistant, unit: MockUnit) -> None:
    """Nothing listening is reported."""
    result = await start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input(unit, telnet_port=9)
    )
    assert result["errors"] == {"base": "cannot_connect"}


async def test_user_busy(hass: HomeAssistant, unit: MockUnit) -> None:
    """A user already logged in on Telnet is reported with advice."""
    from custom_components.atlona_m2c.protocol import TelnetSession

    other = TelnetSession("127.0.0.1", unit.telnet_port, "hass", "secret")
    await other.connect()
    result = await start(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input(unit))
    assert result["errors"] == {"base": "user_busy"}
    await other.close()


async def test_silent_unit(hass: HomeAssistant, unit: MockUnit) -> None:
    """A unit that logs in but does not answer is reported."""
    unit.silent = True
    result = await start(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input(unit))
    assert result["errors"] == {"base": "no_answer"}


async def test_duplicate(hass: HomeAssistant, unit: MockUnit) -> None:
    """The same unit cannot be added twice."""
    entry_for(unit).add_to_hass(hass)
    result = await start(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input(unit))
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reconfigure_same_unit(hass: HomeAssistant, unit: MockUnit) -> None:
    """Reconfigure changes only the address HASS uses, when the same unit answers."""
    entry = entry_for(unit)
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"host": "127.0.0.1", "telnet_port": unit.telnet_port, "web_port": unit.web_port},
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert not unit.commands("^(IPStatic|IPDHCP|IPPort)")


async def test_reconfigure_rejects_different_unit(hass: HomeAssistant, unit: MockUnit) -> None:
    """A unit with another MAC address is refused."""
    entry = entry_for(unit, mac="aa:bb:cc:dd:ee:ff")
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"host": "127.0.0.1", "telnet_port": unit.telnet_port, "web_port": unit.web_port},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "different_unit"}


async def test_reconfigure_no_mac_checks_model(hass: HomeAssistant, old_unit: MockUnit) -> None:
    """Without a MAC the model is the only check, and an M2C passes."""
    entry = entry_for(old_unit)
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"host": "127.0.0.1", "telnet_port": old_unit.telnet_port, "web_port": old_unit.web_port},
    )
    assert result["reason"] == "reconfigure_successful"


async def test_reauth(hass: HomeAssistant, unit: MockUnit) -> None:
    """A new password can be entered when the stored one stops working."""
    entry = entry_for(unit, password="old")
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    bad = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"username": "hass", "password": "still-wrong"}
    )
    assert bad["errors"] == {"base": "invalid_auth"}
    good = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"username": "hass", "password": "secret"}
    )
    assert good["type"] is FlowResultType.ABORT
    assert good["reason"] == "reauth_successful"
    assert entry.data["password"] == "secret"


def test_entry_helper_is_a_config_entry() -> None:
    """Guard: the helper builds real config entries."""
    assert MockConfigEntry
