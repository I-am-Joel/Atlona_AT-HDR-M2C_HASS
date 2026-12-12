"""Tests for the MAC-address repair, diagnostics and address checks."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.atlona_m2c.const import DOMAIN
from custom_components.atlona_m2c.diagnostics import async_get_config_entry_diagnostics
from custom_components.atlona_m2c.network import check_new_address
from custom_components.atlona_m2c.repairs import async_create_fix_flow

from .conftest import entry_for
from .helpers import setup
from .mock_unit import MockUnit


async def make_flow(hass: HomeAssistant, entry):
    """Create the repair flow for the entry's issue."""
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"mac_available_{entry.entry_id}")
    assert issue is not None
    flow = await async_create_fix_flow(hass, issue.issue_id, issue.data)
    flow.hass = hass
    flow.handler = DOMAIN
    flow.flow_id = "test"
    return flow


async def test_old_unit_offers_mac_after_update(hass: HomeAssistant, old_unit: MockUnit) -> None:
    """A unit added by IP gets a repair once it can report its MAC; switching keeps the entry."""
    entry = entry_for(old_unit)
    await setup(hass, entry)
    assert entry.unique_id == "127.0.0.1"
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"mac_available_{entry.entry_id}") is None

    # The firmware update makes System sta work.
    old_unit.system_sta = True
    old_unit.firmware = "1.1.44"
    entry.runtime_data._need_identity = True  # a reconnect after the update does this
    await entry.runtime_data.async_refresh_now()
    await hass.async_block_till_done()
    flow = await make_flow(hass, entry)

    shown = await flow.async_step_confirm()
    assert shown["type"].value == "form"
    assert shown["description_placeholders"]["mac"] == "b8:98:b0:00:99:ad"
    done = await flow.async_step_confirm({})
    assert done["type"].value == "create_entry"
    assert entry.unique_id == "b8:98:b0:00:99:ad"
    assert entry.data["mac"] == "b8:98:b0:00:99:ad"
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"mac_available_{entry.entry_id}") is None


async def test_mac_switch_refused_if_another_entry_has_it(hass: HomeAssistant, old_unit: MockUnit) -> None:
    """The switch is refused when another unit already uses that MAC."""
    entry = entry_for(old_unit)
    await setup(hass, entry)
    other = entry_for(old_unit, host="127.0.0.9")
    other.add_to_hass(hass)
    hass.config_entries.async_update_entry(other, unique_id="b8:98:b0:00:99:ad")
    old_unit.system_sta = True
    entry.runtime_data._need_identity = True  # a reconnect after the update does this
    await entry.runtime_data.async_refresh_now()
    await hass.async_block_till_done()
    flow = await make_flow(hass, entry)
    result = await flow.async_step_confirm({})
    assert result["type"].value == "abort"
    assert result["reason"] == "mac_in_use"
    assert entry.unique_id == "127.0.0.1"


async def test_unit_with_mac_has_no_repair(hass: HomeAssistant, unit: MockUnit) -> None:
    """A unit already identified by MAC never gets the repair."""
    entry = entry_for(unit)
    await setup(hass, entry)
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"mac_available_{entry.entry_id}") is None


async def test_diagnostics_redact_secrets(hass: HomeAssistant, unit: MockUnit) -> None:
    """Passwords, addresses and the MAC are redacted."""
    entry = entry_for(unit)
    await setup(hass, entry)
    result = await async_get_config_entry_diagnostics(hass, entry)
    text = str(result)
    assert "secret" not in text
    assert "127.0.0.1" not in text
    assert "b8:98:b0" not in text
    assert result["entry"]["password"] == "**REDACTED**"
    assert result["data"]["volume"] == -20


def test_address_checks() -> None:
    """The new-address checks."""
    assert check_new_address("192.168.0.50", "255.255.0.0", "192.168.0.1", "192.168.0.252") is None
    assert check_new_address("192.168.0.252", "255.255.0.0", "192.168.0.1", "192.168.0.252") == "same_ip"
    assert check_new_address("192.168.0.50", "255.255.0.0", "10.0.0.1", "192.168.0.252") == "invalid_gateway"
    assert check_new_address("192.168.0.50", "255.255.0.0", "192.168.0.50", "x") == "invalid_gateway"
    assert check_new_address("192.168.255.255", "255.255.0.0", "192.168.0.1", "x") == "invalid_ip"
    assert check_new_address("192.168.0.0", "255.255.0.0", "192.168.0.1", "x") == "invalid_ip"
    assert check_new_address("127.0.0.5", "255.0.0.0", "127.0.0.1", "x") == "invalid_ip"
    assert check_new_address("224.0.0.5", "255.255.0.0", "224.0.0.1", "x") == "invalid_ip"
    assert check_new_address("0.0.0.0", "255.255.0.0", "192.168.0.1", "x") == "invalid_ip"
    assert check_new_address("192.168.0.50", "255.0.255.0", "192.168.0.1", "x") == "invalid_netmask"
    assert check_new_address("nonsense", "255.255.0.0", "192.168.0.1", "x") == "invalid_ip"
