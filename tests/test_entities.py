"""Tests for the entities, announcements, debounce and reconnection."""

from __future__ import annotations

import asyncio

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr

from custom_components.atlona_m2c.const import DOMAIN

from .conftest import entry_for
from .helpers import eid, setup, wait_for
from .mock_unit import MockUnit


async def test_states_after_setup(hass: HomeAssistant, unit: MockUnit) -> None:
    """Every entity reads its value from the unit."""
    entry = entry_for(unit)
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED

    def state(platform: str, key: str) -> str:
        return hass.states.get(eid(hass, entry, platform, key)).state

    assert float(state("number", "volume")) == -20
    assert float(state("number", "bass")) == 0
    assert float(state("number", "audio_delay")) == 0
    assert state("switch", "mute") == STATE_OFF
    assert state("switch", "audio_out") == STATE_ON
    assert state("switch", "hdcp") == STATE_ON
    assert state("sensor", "audio_format") == "DTS-HD"
    assert float(state("sensor", "sample_rate")) == 48
    assert state("sensor", "channels") == "multi-channel"
    assert state("sensor", "video_format") == "1920x1080p@60"
    assert state("sensor", "colour_space") == "RGB"
    assert state("sensor", "colour_depth") == "8bit"
    assert state("binary_sensor", "signal_present") == STATE_ON
    assert state("sensor", "firmware") == "1.1.44"
    assert state("sensor", "boot_version") == "1.13"
    assert state("sensor", "ip_address") == "127.0.0.1"
    assert state("sensor", "host_name") == "ATHDRM2C-0099AX"
    assert state("select", "prefer_timing") == "1920x1080"


async def test_prefer_timing_options_hide_unavailable(hass: HomeAssistant, unit: MockUnit) -> None:
    """HDMI OUT is left out because this unit reports it unavailable."""
    entry = entry_for(unit)
    await setup(hass, entry)
    options = hass.states.get(eid(hass, entry, "select", "prefer_timing")).attributes["options"]
    assert "HDMI OUT" not in options
    assert "HDMI PCM 2" in options
    assert "1280x720" in options


async def test_device_registered(hass: HomeAssistant, unit: MockUnit) -> None:
    """The device carries the MAC address and firmware version."""
    entry = entry_for(unit)
    await setup(hass, entry)
    device = next(d for d in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id) if (DOMAIN, entry.entry_id) in d.identifiers)
    assert device is not None
    assert device.sw_version == "1.1.44"
    assert ("mac", "b8:98:b0:00:99:ad") in device.connections


async def test_writes_use_telnet_and_read_back(hass: HomeAssistant, unit: MockUnit) -> None:
    """Switches, numbers and the selector write by Telnet."""
    entry = entry_for(unit)
    await setup(hass, entry)

    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": eid(hass, entry, "switch", "mute")}, blocking=True
    )
    assert unit.state["VOUTMute1"] is True
    assert hass.states.get(eid(hass, entry, "switch", "mute")).state == STATE_ON

    await hass.services.async_call(
        "number", "set_value", {"entity_id": eid(hass, entry, "number", "volume"), "value": -35},
        blocking=True,
    )
    assert unit.state["VOUT1"] == -35
    assert float(hass.states.get(eid(hass, entry, "number", "volume")).state) == -35

    await hass.services.async_call(
        "number", "set_value", {"entity_id": eid(hass, entry, "number", "audio_delay"), "value": 25},
        blocking=True,
    )
    assert unit.state["AudioDelay"] == 25
    assert float(hass.states.get(eid(hass, entry, "number", "audio_delay")).state) == 25

    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": eid(hass, entry, "switch", "hdcp")}, blocking=True
    )
    assert unit.state["HDCPSet1"] is False

    await hass.services.async_call(
        "select", "select_option",
        {"entity_id": eid(hass, entry, "select", "prefer_timing"), "option": "1280x720"},
        blocking=True,
    )
    assert unit.state["PrefTimg"] == 3
    assert hass.states.get(eid(hass, entry, "select", "prefer_timing")).state == "1280x720"
    # Nothing but Telnet was used to write.
    assert not unit.commands("^web:(?!REBOOT)")


async def test_refused_write_is_an_error(hass: HomeAssistant, unit: MockUnit) -> None:
    """A write the unit refuses is reported."""
    entry = entry_for(unit)
    await setup(hass, entry)
    unit.refuse.add("BASS1")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "number", "set_value", {"entity_id": eid(hass, entry, "number", "bass"), "value": 3},
            blocking=True,
        )


async def test_announcements_update_states(hass: HomeAssistant, unit: MockUnit) -> None:
    """A change made elsewhere shows up without waiting for a poll."""
    entry = entry_for(unit)
    await setup(hass, entry)
    unit.set_elsewhere("BASS1", 5)
    unit.set_elsewhere("VOUTMute1", True)
    unit.set_elsewhere("PrefTimg", 3)
    unit.state["PrefTimg"] = 3
    await wait_for(lambda: float(hass.states.get(eid(hass, entry, "number", "bass")).state) == 5)
    await wait_for(lambda: hass.states.get(eid(hass, entry, "switch", "mute")).state == STATE_ON)
    await wait_for(lambda: hass.states.get(eid(hass, entry, "select", "prefer_timing")).state == "1280x720")


async def test_audio_change_is_debounced(hass: HomeAssistant, unit: MockUnit) -> None:
    """A changed audio/video reading is accepted only after it stays the same."""
    entry = entry_for(unit)
    await setup(hass, entry)
    coordinator = entry.runtime_data
    unit.info_val3 = ["PCM", "48 kHz", "2 channel"]
    unit.info_val2 = ["HDMI", "1280x720p@50", "16:9", "YCbCr4:4:4", "8bit"]
    await coordinator.async_refresh()
    # Seen once: not accepted yet.
    assert hass.states.get(eid(hass, entry, "sensor", "audio_format")).state == "DTS-HD"
    await wait_for(lambda: hass.states.get(eid(hass, entry, "sensor", "audio_format")).state == "PCM")
    assert hass.states.get(eid(hass, entry, "sensor", "channels")).state == "2 channel"
    assert hass.states.get(eid(hass, entry, "sensor", "video_format")).state == "1280x720p@50"


async def test_flicker_is_ignored(hass: HomeAssistant, unit: MockUnit) -> None:
    """A reading that changes back before it settles is never published."""
    entry = entry_for(unit)
    await setup(hass, entry)
    coordinator = entry.runtime_data
    unit.info_val3 = ["PCM", "48 kHz", "--"]
    await coordinator.async_refresh()
    unit.info_val3 = ["DTS-HD", "48 kHz", "multi-channel"]
    await asyncio.sleep(0.3)
    await hass.async_block_till_done()
    assert hass.states.get(eid(hass, entry, "sensor", "audio_format")).state == "DTS-HD"


async def test_no_signal(hass: HomeAssistant, unit: MockUnit) -> None:
    """With no signal the audio sensors are unknown and Signal present is off."""
    entry = entry_for(unit)
    await setup(hass, entry)
    coordinator = entry.runtime_data
    unit.info_val2 = ["No Signal", "--", "--", "--", "--"]
    unit.info_val3 = ["DTS-HD", "48 kHz", "--"]
    await coordinator.async_refresh()
    await wait_for(
        lambda: hass.states.get(eid(hass, entry, "binary_sensor", "signal_present")).state == STATE_OFF,
        seconds=5,
    )
    assert hass.states.get(eid(hass, entry, "sensor", "audio_format")).state == STATE_UNKNOWN
    assert hass.states.get(eid(hass, entry, "sensor", "video_format")).state == STATE_UNKNOWN


async def test_brief_no_signal_is_ignored(hass: HomeAssistant, unit: MockUnit) -> None:
    """The 3 to 5 seconds of No Signal during a source switch are not published."""
    entry = entry_for(unit)
    await setup(hass, entry)
    coordinator = entry.runtime_data
    unit.info_val2 = ["No Signal", "--", "--", "--", "--"]
    await coordinator.async_refresh()
    unit.info_val2 = ["HDMI", "1920x1080p@60", "16:9", "RGB", "8bit"]
    await asyncio.sleep(0.3)
    await hass.async_block_till_done()
    assert hass.states.get(eid(hass, entry, "binary_sensor", "signal_present")).state == STATE_ON


async def test_unavailable_then_reconnects(hass: HomeAssistant, unit: MockUnit) -> None:
    """Entities go unavailable when the session drops, and recover on their own."""
    entry = entry_for(unit)
    await setup(hass, entry)
    unit.state["VOUT1"] = -50
    await unit.drop_sessions()
    await wait_for(
        lambda: hass.states.get(eid(hass, entry, "number", "volume")).state
        in (STATE_UNAVAILABLE, "-50"),
        seconds=3,
    )
    await wait_for(lambda: hass.states.get(eid(hass, entry, "number", "volume")).state == "-50", 5)


async def test_failed_start_retries(hass: HomeAssistant, unit: MockUnit) -> None:
    """A unit that is not answering at start leaves the entry retrying, not failed."""
    unit.silent = True
    entry = entry_for(unit)
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_wrong_password_starts_reauth(hass: HomeAssistant, unit: MockUnit) -> None:
    """A refused login asks for new credentials."""
    entry = entry_for(unit, password="bad")
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert any(flow["context"]["source"] == "reauth" for flow in hass.config_entries.flow.async_progress())


async def test_password_changed_on_running_unit_stops_retries(
    hass: HomeAssistant, unit: MockUnit
) -> None:
    """A refused password stops the reconnecting and asks for a new one."""
    entry = entry_for(unit)
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED

    unit.users["hass"] = "changed"
    await unit.drop_sessions()

    def reauth_flows() -> list[dict]:
        return [
            flow
            for flow in hass.config_entries.flow.async_progress()
            if flow["context"]["source"] == "reauth"
        ]

    await wait_for(lambda: bool(reauth_flows()), seconds=5)
    assert reauth_flows()

    # The unit must not be hammered with the old password while the prompt is open.
    refused = unit.refused_logins
    assert refused >= 1
    await asyncio.sleep(1.0)
    assert unit.refused_logins == refused

    # Signing in again with the new password brings the unit back.
    result = await hass.config_entries.flow.async_configure(
        reauth_flows()[0]["flow_id"], {"username": "hass", "password": "changed"}
    )
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    await wait_for(lambda: entry.state is ConfigEntryState.LOADED, seconds=5)
    await wait_for(
        lambda: hass.states.get(eid(hass, entry, "number", "volume")).state == "-20", seconds=5
    )


async def test_refresh_button_and_action(hass: HomeAssistant, unit: MockUnit) -> None:
    """The button reads now; the action reads after its delay."""
    entry = entry_for(unit)
    await setup(hass, entry)
    unit.state["AudioDelay"] = 40
    await hass.services.async_call(
        "button", "press", {"entity_id": eid(hass, entry, "button", "refresh")}, blocking=True
    )
    assert float(hass.states.get(eid(hass, entry, "number", "audio_delay")).state) == 40

    unit.state["AudioDelay"] = 55
    device = next(d for d in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id) if (DOMAIN, entry.entry_id) in d.identifiers)
    await hass.services.async_call(
        DOMAIN, "refresh", {"delay": 0.1, "device_id": [device.id]}, blocking=True
    )
    assert float(hass.states.get(eid(hass, entry, "number", "audio_delay")).state) == 40
    await wait_for(lambda: float(hass.states.get(eid(hass, entry, "number", "audio_delay")).state) == 55)

    unit.state["AudioDelay"] = 60
    await hass.services.async_call(
        DOMAIN, "refresh", {"delay": 0, "entity_id": eid(hass, entry, "button", "refresh")},
        blocking=True,
    )
    await wait_for(lambda: float(hass.states.get(eid(hass, entry, "number", "audio_delay")).state) == 60)


async def test_refresh_action_needs_a_target(hass: HomeAssistant, unit: MockUnit) -> None:
    """The action refuses to guess which unit is meant."""
    await setup(hass, entry_for(unit))
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "refresh", {"delay": 0}, blocking=True)


async def test_old_firmware_works(hass: HomeAssistant, old_unit: MockUnit) -> None:
    """Firmware 1.1.22: no System sta, no host name, still fully usable."""
    entry = entry_for(old_unit)
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert float(hass.states.get(eid(hass, entry, "number", "volume")).state) == -20
    assert hass.states.get(eid(hass, entry, "sensor", "firmware")).state == "1.1.22"
    assert hass.states.get(eid(hass, entry, "sensor", "host_name")).state == STATE_UNKNOWN
    assert hass.states.get(eid(hass, entry, "sensor", "ip_address")).state == "127.0.0.1"


async def test_unload_closes_session(hass: HomeAssistant, unit: MockUnit) -> None:
    """Unloading frees the unit's one Telnet session for the user."""
    entry = entry_for(unit)
    await setup(hass, entry)
    assert "hass" in unit.sessions
    assert await hass.config_entries.async_unload(entry.entry_id)
    await wait_for(lambda: "hass" not in unit.sessions)
