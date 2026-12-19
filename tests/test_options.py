"""Tests for the options dialogue: it must stay open and return to the menu with the result."""

from __future__ import annotations

import contextlib
from collections.abc import Generator
from pathlib import Path
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.atlona_m2c import DOMAIN_DATA
from custom_components.atlona_m2c.const import FIRMWARE_FOLDER

from .conftest import entry_for
from .helpers import setup
from .mock_unit import MockUnit

FILE_ID = "5c1f0f8e-9a7c-4f6b-8d52-3a6e0c4f1b11"
FIRMWARE_BYTES = bytes(range(256)) * 600  # 153,600 bytes


async def open_options(hass: HomeAssistant, entry):
    """Open the options dialogue."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "init"
    return result


async def choose(hass: HomeAssistant, result, step: str):
    """Pick a menu entry."""
    return await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": step})


async def submit(hass: HomeAssistant, result, data: dict):
    """Submit a form."""
    return await hass.config_entries.options.async_configure(result["flow_id"], data)


@contextlib.contextmanager
def fake_upload(tmp_path: Path, name: str, content: bytes) -> Generator[None]:
    """Make the file upload helper return a file with this name and content."""
    folder = tmp_path / "upload"
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_bytes(content)

    @contextlib.contextmanager
    def process(_hass, _file_id):
        yield path

    with patch("custom_components.atlona_m2c.config_flow.process_uploaded_file", process):
        yield


def use_temp_firmware_folder(hass: HomeAssistant, tmp_path: Path) -> Path:
    """Keep the firmware store out of the test configuration folder."""
    store = hass.data[DOMAIN_DATA].store
    store._dir = tmp_path / FIRMWARE_FOLDER
    return store._dir


async def test_menu_stays_open_and_finishes(hass: HomeAssistant, unit: MockUnit) -> None:
    """Saving an option returns to the menu with the result; Finish ends the dialogue."""
    entry = entry_for(unit)
    await setup(hass, entry)
    result = await open_options(hass, entry)
    assert set(result["menu_options"]) == {
        "poll_interval", "broadcast", "telnet_timeout", "network", "firmware", "finish"
    }

    form = await choose(hass, result, "poll_interval")
    assert form["type"] is FlowResultType.FORM
    assert form["data_schema"]({})["interval"] == "00:01:00"

    bad = await submit(hass, form, {"interval": "00:00:00"})
    assert bad["type"] is FlowResultType.FORM
    assert bad["errors"] == {"interval": "invalid_interval"}

    back = await submit(hass, form, {"interval": "00:00:30"})
    assert back["type"] is FlowResultType.MENU
    assert back["step_id"] == "init"
    assert "00:00:30" in back["description_placeholders"]["result"]
    assert entry.options["poll_interval"] == 30
    assert entry.runtime_data.update_interval.total_seconds() == 30

    done = await choose(hass, back, "finish")
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["poll_interval"] == 30


async def test_longest_interval_is_accepted(hass: HomeAssistant, unit: MockUnit) -> None:
    """24:00:00 and 00:00:01 are the limits."""
    entry = entry_for(unit)
    await setup(hass, entry)
    result = await open_options(hass, entry)
    form = await choose(hass, result, "poll_interval")
    assert (await submit(hass, form, {"interval": "24:00:00"}))["type"] is FlowResultType.MENU
    assert entry.options["poll_interval"] == 86400
    form = await choose(hass, await open_options(hass, entry), "poll_interval")
    assert (await submit(hass, form, {"interval": "00:00:01"}))["type"] is FlowResultType.MENU
    assert entry.options["poll_interval"] == 1


async def test_broadcast_writes_only_when_changed(hass: HomeAssistant, unit: MockUnit) -> None:
    """Device broadcast shows the unit's state and writes only when you change it."""
    entry = entry_for(unit)
    await setup(hass, entry)
    result = await open_options(hass, entry)
    form = await choose(hass, result, "broadcast")
    assert form["data_schema"]({})["enabled"] is True

    same = await submit(hass, form, {"enabled": True})
    assert same["type"] is FlowResultType.MENU
    assert not unit.commands("^Broadcast (on|off)")

    form = await choose(hass, same, "broadcast")
    back = await submit(hass, form, {"enabled": False})
    assert back["type"] is FlowResultType.MENU
    assert unit.state["Broadcast"] is False
    assert "off" in back["description_placeholders"]["result"]
    assert entry.runtime_data.data.broadcast is False


async def test_telnet_timeout(hass: HomeAssistant, unit: MockUnit) -> None:
    """The Telnet time-out is written and read back from the web page."""
    entry = entry_for(unit)
    await setup(hass, entry)
    form = await choose(hass, await open_options(hass, entry), "telnet_timeout")
    assert form["data_schema"]({})["seconds"] == 120
    back = await submit(hass, form, {"seconds": 300})
    assert back["type"] is FlowResultType.MENU
    assert unit.state["IPTimeout"] == 300
    assert entry.runtime_data.data.telnet_timeout == 300


async def network_form(hass: HomeAssistant, entry):
    """Open the network screen."""
    return await choose(hass, await open_options(hass, entry), "network")


async def test_network_change_finds_unit_at_new_address(hass: HomeAssistant, unit: MockUnit) -> None:
    """Confirmed static change: written, unit found at the new address, address updated."""
    entry = entry_for(unit)
    await setup(hass, entry)
    form = await network_form(hass, entry)
    with patch("custom_components.atlona_m2c.config_flow.check_new_address", return_value=None):
        confirm = await submit(
            hass, form,
            {"mode": "static", "ip_address": "127.0.0.2", "netmask": "255.255.0.0", "gateway": "127.0.0.254"},
        )
    assert confirm["step_id"] == "network_confirm"
    assert "from 127.0.0.1 to 127.0.0.2" in confirm["description_placeholders"]["question"]
    assert not unit.commands("^IPStatic")  # nothing written before the confirmation

    back = await submit(hass, confirm, {"confirm": True})
    assert back["type"] is FlowResultType.MENU
    assert unit.commands("^IPStatic 127.0.0.2 255.255.0.0 127.0.0.254")
    assert "answers at 127.0.0.2" in back["description_placeholders"]["result"]
    assert entry.data["host"] == "127.0.0.2"
    await hass.async_block_till_done()


async def test_network_change_unconfirmed_writes_nothing(hass: HomeAssistant, unit: MockUnit) -> None:
    """Leaving the box unticked goes back without writing."""
    entry = entry_for(unit)
    await setup(hass, entry)
    form = await network_form(hass, entry)
    with patch("custom_components.atlona_m2c.config_flow.check_new_address", return_value=None):
        confirm = await submit(
            hass, form,
            {"mode": "static", "ip_address": "127.0.0.2", "netmask": "255.255.0.0", "gateway": "127.0.0.254"},
        )
    back = await submit(hass, confirm, {"confirm": False})
    assert back["type"] is FlowResultType.MENU
    assert "Nothing was written" in back["description_placeholders"]["result"]
    assert not unit.commands("^IP(Static|DHCP)")
    assert entry.data["host"] == "127.0.0.1"


async def test_network_change_that_did_not_take_effect(hass: HomeAssistant, unit: MockUnit) -> None:
    """If the unit still answers at the old address, that is reported and nothing is changed."""
    unit.static_mode = "ignore"
    entry = entry_for(unit)
    await setup(hass, entry)
    form = await network_form(hass, entry)
    with patch("custom_components.atlona_m2c.config_flow.check_new_address", return_value=None):
        confirm = await submit(
            hass, form,
            {"mode": "static", "ip_address": "127.0.0.2", "netmask": "255.255.0.0", "gateway": "127.0.0.254"},
        )
    back = await submit(hass, confirm, {"confirm": True})
    assert "still answers at 127.0.0.1" in back["description_placeholders"]["result"]
    assert entry.data["host"] == "127.0.0.1"


async def test_network_change_unit_not_found(hass: HomeAssistant, unit: MockUnit) -> None:
    """If the unit is found nowhere, the old address is kept and the user is told."""
    unit.static_mode = "dark"
    entry = entry_for(unit)
    await setup(hass, entry)
    form = await network_form(hass, entry)
    with patch("custom_components.atlona_m2c.config_flow.check_new_address", return_value=None):
        confirm = await submit(
            hass, form,
            {"mode": "static", "ip_address": "127.0.0.2", "netmask": "255.255.0.0", "gateway": "127.0.0.254"},
        )
    back = await submit(hass, confirm, {"confirm": True})
    result = back["description_placeholders"]["result"]
    assert "did not answer at 127.0.0.2 or at 127.0.0.1" in result
    assert "Reconfigure" in result
    assert entry.data["host"] == "127.0.0.1"


async def test_network_dhcp_warns_and_keeps_address(hass: HomeAssistant, unit: MockUnit) -> None:
    """Switching to DHCP warns that the new address is unknown, and leaves the stored address."""
    entry = entry_for(unit)
    await setup(hass, entry)
    form = await network_form(hass, entry)
    confirm = await submit(hass, form, {"mode": "dhcp"})
    assert "will not know the new address" in confirm["description_placeholders"]["question"]
    back = await submit(hass, confirm, {"confirm": True})
    assert unit.commands("^IPDHCP on")
    assert "Reconfigure" in back["description_placeholders"]["result"]
    assert entry.data["host"] == "127.0.0.1"


async def test_network_static_from_dhcp_turns_dhcp_off_first(hass: HomeAssistant, unit: MockUnit) -> None:
    """A unit on DHCP is told IPDHCP off before IPStatic."""
    unit.dhcp = True
    entry = entry_for(unit)
    await setup(hass, entry)
    form = await network_form(hass, entry)
    with patch("custom_components.atlona_m2c.config_flow.check_new_address", return_value=None):
        confirm = await submit(
            hass, form,
            {"mode": "static", "ip_address": "127.0.0.2", "netmask": "255.255.0.0", "gateway": "127.0.0.254"},
        )
    await submit(hass, confirm, {"confirm": True})
    writes = [c for c in unit.log if c.startswith(("IPDHCP", "IPStatic"))]
    assert writes[0] == "IPDHCP off"
    assert writes[1].startswith("IPStatic 127.0.0.2")


async def test_network_validation(hass: HomeAssistant, unit: MockUnit) -> None:
    """Bad input and addresses that already answer are refused on the form."""
    entry = entry_for(unit)
    await setup(hass, entry)
    form = await network_form(hass, entry)
    bad = await submit(
        hass, form, {"mode": "static", "ip_address": "300.1.1.1", "netmask": "255.255.0.0", "gateway": "10.0.0.1"}
    )
    assert bad["errors"] == {"base": "invalid_ip"}
    bad = await submit(
        hass, form, {"mode": "static", "ip_address": "10.0.0.5", "netmask": "255.0.255.0", "gateway": "10.0.0.1"}
    )
    assert bad["errors"] == {"base": "invalid_netmask"}
    bad = await submit(
        hass, form, {"mode": "static", "ip_address": "10.0.0.5", "netmask": "255.255.0.0", "gateway": "11.0.0.1"}
    )
    assert bad["errors"] == {"base": "invalid_gateway"}
    with patch("custom_components.atlona_m2c.config_flow.async_address_answers", return_value=True):
        bad = await submit(
            hass, form, {"mode": "static", "ip_address": "10.0.0.5", "netmask": "255.255.0.0", "gateway": "10.0.0.1"}
        )
    assert bad["errors"] == {"base": "address_in_use"}
    assert not unit.commands("^IP(Static|DHCP)")


async def test_firmware_store_upload_and_duplicate(hass: HomeAssistant, unit: MockUnit, tmp_path: Path) -> None:
    """A file is stored once, with its size and checksum, in the dedicated folder."""
    entry = entry_for(unit)
    await setup(hass, entry)
    folder = use_temp_firmware_folder(hass, tmp_path)
    menu = await choose(hass, await open_options(hass, entry), "firmware")
    assert menu["step_id"] == "firmware"
    assert menu["description_placeholders"]["folder"] == "atlona_at-hdr-m2c_firmware"

    form = await choose(hass, menu, "fw_upload")
    with fake_upload(tmp_path, "AT-HDR-M2C-1144.BIN", FIRMWARE_BYTES):
        back = await submit(hass, form, {"file": FILE_ID})
    assert back["type"] is FlowResultType.MENU
    assert back["step_id"] == "firmware"
    assert "Stored AT-HDR-M2C-1144.BIN" in back["description_placeholders"]["result"]
    record = hass.data[DOMAIN_DATA].store.records[0]
    assert record.size == len(FIRMWARE_BYTES)
    assert (folder / record.stored_name).read_bytes() == FIRMWARE_BYTES

    form = await choose(hass, back, "fw_upload")
    with fake_upload(tmp_path, "copy.bin", FIRMWARE_BYTES):
        again = await submit(hass, form, {"file": FILE_ID})
    assert "already stored" in again["description_placeholders"]["result"]
    assert len(hass.data[DOMAIN_DATA].store.records) == 1

    final = await choose(hass, again, "fw_back")
    assert final["step_id"] == "init"


async def test_firmware_store_rejects_bad_files(hass: HomeAssistant, unit: MockUnit, tmp_path: Path) -> None:
    """Tiny files and files that are not .bin are refused."""
    entry = entry_for(unit)
    await setup(hass, entry)
    use_temp_firmware_folder(hass, tmp_path)
    menu = await choose(hass, await open_options(hass, entry), "firmware")
    form = await choose(hass, menu, "fw_upload")
    with fake_upload(tmp_path, "tiny.bin", b"x" * 100):
        bad = await submit(hass, form, {"file": FILE_ID})
    assert bad["errors"] == {"base": "store_failed"}
    with fake_upload(tmp_path, "notes.txt", FIRMWARE_BYTES):
        bad = await submit(hass, form, {"file": FILE_ID})
    assert bad["errors"] == {"base": "store_failed"}
    assert hass.data[DOMAIN_DATA].store.records == []


async def run_update(hass, entry, tmp_path, name="AT-HDR-M2C-1144.BIN", via_upload=True, version="1.1.44"):
    """Drive the update screens up to the confirmation."""
    menu = await choose(hass, await open_options(hass, entry), "firmware")
    form = await choose(hass, menu, "fw_update")
    if via_upload:
        with fake_upload(tmp_path, name, FIRMWARE_BYTES):
            version_form = await submit(hass, form, {"file": FILE_ID})
    else:
        version_form = await submit(hass, form, {"stored": hass.data[DOMAIN_DATA].store.records[0].id})
    assert version_form["step_id"] == "fw_version"
    return await submit(hass, version_form, {"version": version})


async def finish_update(hass, confirm, extra=None):
    """Confirm and wait for the update to end."""
    data = {"confirm": True, **(extra or {})}
    result = await submit(hass, confirm, data)
    while result["type"] is FlowResultType.SHOW_PROGRESS:
        await hass.async_block_till_done()
        result = await hass.config_entries.options.async_configure(result["flow_id"])
    if result["type"] is FlowResultType.SHOW_PROGRESS_DONE:
        result = await hass.config_entries.options.async_configure(result["flow_id"])
    return result


async def test_firmware_update_one_unit(hass: HomeAssistant, old_unit: MockUnit, tmp_path: Path) -> None:
    """Upload, confirm, update, restart, and the new version is reported."""
    entry = entry_for(old_unit)
    await setup(hass, entry)
    use_temp_firmware_folder(hass, tmp_path)
    confirm = await run_update(hass, entry, tmp_path)
    assert confirm["step_id"] == "fw_confirm"
    placeholders = confirm["description_placeholders"]
    assert placeholders["version"] == "1.1.22"
    assert placeholders["expected"] == "1.1.44"
    assert placeholders["file"] == "AT-HDR-M2C-1144.BIN"
    assert placeholders["size"] == f"{len(FIRMWARE_BYTES):,}"
    assert len(placeholders["sha"]) == 64
    assert not old_unit.fw_uploads  # nothing sent before confirmation

    result = await finish_update(hass, confirm)
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "firmware"
    assert "Updated from version 1.1.22 to version 1.1.44, as expected" in result["description_placeholders"]["result"]
    assert old_unit.fw_uploads == [len(FIRMWARE_BYTES)]
    assert old_unit.commands("^web:REBOOT")
    assert not entry.runtime_data.updating_firmware


async def test_firmware_update_unconfirmed_sends_nothing(
    hass: HomeAssistant, old_unit: MockUnit, tmp_path: Path
) -> None:
    """Leaving the confirmation unticked goes back and sends nothing."""
    entry = entry_for(old_unit)
    await setup(hass, entry)
    use_temp_firmware_folder(hass, tmp_path)
    confirm = await run_update(hass, entry, tmp_path)
    back = await submit(hass, confirm, {"confirm": False})
    assert back["type"] is FlowResultType.MENU
    assert "Nothing was sent" in back["description_placeholders"]["result"]
    assert not old_unit.fw_uploads


async def test_firmware_update_from_stored_file(hass: HomeAssistant, old_unit: MockUnit, tmp_path: Path) -> None:
    """A stored file can be chosen for another unit without uploading again."""
    entry = entry_for(old_unit)
    await setup(hass, entry)
    use_temp_firmware_folder(hass, tmp_path)
    await hass.data[DOMAIN_DATA].store.async_add("AT-HDR-M2C-1144.BIN", FIRMWARE_BYTES)
    confirm = await run_update(hass, entry, tmp_path, via_upload=False)
    assert confirm["step_id"] == "fw_confirm"
    result = await finish_update(hass, confirm)
    assert "to version 1.1.44, as expected" in result["description_placeholders"]["result"]


async def test_firmware_update_needs_exactly_one_source(
    hass: HomeAssistant, old_unit: MockUnit, tmp_path: Path
) -> None:
    """Choosing nothing, or both, is refused."""
    entry = entry_for(old_unit)
    await setup(hass, entry)
    use_temp_firmware_folder(hass, tmp_path)
    record, _ = await hass.data[DOMAIN_DATA].store.async_add("AT-HDR-M2C-1144.BIN", FIRMWARE_BYTES)
    menu = await choose(hass, await open_options(hass, entry), "firmware")
    form = await choose(hass, menu, "fw_update")
    none = await submit(hass, form, {})
    assert none["errors"] == {"base": "choose_one"}
    with fake_upload(tmp_path, "x.bin", FIRMWARE_BYTES):
        both = await submit(hass, form, {"stored": record.id, "file": FILE_ID})
    assert both["errors"] == {"base": "choose_one"}


async def test_firmware_name_must_be_acknowledged(
    hass: HomeAssistant, old_unit: MockUnit, tmp_path: Path
) -> None:
    """A file name without M2C needs the extra tick-box."""
    entry = entry_for(old_unit)
    await setup(hass, entry)
    use_temp_firmware_folder(hass, tmp_path)
    confirm = await run_update(hass, entry, tmp_path, name="mystery.bin")
    assert "does not mention M2C" in confirm["description_placeholders"]["name_warning"]
    refused = await submit(hass, confirm, {"confirm": True})
    assert refused["type"] is FlowResultType.FORM
    assert refused["errors"] == {"base": "name_not_acknowledged"}
    assert not old_unit.fw_uploads
    result = await finish_update(hass, confirm, {"name_ok": True})
    assert "as expected" in result["description_placeholders"]["result"]
    assert old_unit.fw_uploads


async def test_firmware_rejected_by_unit(hass: HomeAssistant, old_unit: MockUnit, tmp_path: Path) -> None:
    """Code 129 or 130 stops the update with no restart."""
    old_unit.fw_status_sequence = [1, 129]
    entry = entry_for(old_unit)
    await setup(hass, entry)
    use_temp_firmware_folder(hass, tmp_path)
    result = await finish_update(hass, await run_update(hass, entry, tmp_path))
    message = result["description_placeholders"]["result"]
    assert "rejected" in message
    assert "code 129" in message
    assert not old_unit.commands("^web:REBOOT")
    assert old_unit.firmware == "1.1.22"


async def test_firmware_valens_failure(hass: HomeAssistant, old_unit: MockUnit, tmp_path: Path) -> None:
    """Codes 514 to 519 are reported as a failed update, with no restart."""
    old_unit.fw_status_sequence = [1, 516]
    entry = entry_for(old_unit)
    await setup(hass, entry)
    use_temp_firmware_folder(hass, tmp_path)
    result = await finish_update(hass, await run_update(hass, entry, tmp_path))
    assert "failed (code 516)" in result["description_placeholders"]["result"]
    assert not old_unit.commands("^web:REBOOT")


async def test_firmware_upload_not_accepted(hass: HomeAssistant, old_unit: MockUnit, tmp_path: Path) -> None:
    """If the unit does not answer 1 to the upload, nothing more is done."""
    old_unit.fw_reply = "0"
    entry = entry_for(old_unit)
    await setup(hass, entry)
    use_temp_firmware_folder(hass, tmp_path)
    result = await finish_update(hass, await run_update(hass, entry, tmp_path))
    assert "did not accept the upload (HTTP 200, reply '0')" in result["description_placeholders"]["result"]
    assert not old_unit.commands("^web:REBOOT")


async def test_firmware_delete(hass: HomeAssistant, unit: MockUnit, tmp_path: Path) -> None:
    """Deleting needs a ticked box and only offers files this integration stored."""
    entry = entry_for(unit)
    await setup(hass, entry)
    folder = use_temp_firmware_folder(hass, tmp_path)
    store = hass.data[DOMAIN_DATA].store
    record, _ = await store.async_add("AT-HDR-M2C-1144.BIN", FIRMWARE_BYTES)
    (folder / "someone_elses_file.bin").write_bytes(b"not ours")

    menu = await choose(hass, await open_options(hass, entry), "firmware")
    form = await choose(hass, menu, "fw_delete")
    options = form["data_schema"].schema["stored"].config["options"]
    assert [o["value"] for o in options] == [record.id]

    kept = await submit(hass, form, {"stored": record.id, "confirm": False})
    assert "Nothing was deleted" in kept["description_placeholders"]["result"]
    assert (folder / record.stored_name).exists()

    form = await choose(hass, kept, "fw_delete")
    gone = await submit(hass, form, {"stored": record.id, "confirm": True})
    assert "Deleted AT-HDR-M2C-1144.BIN" in gone["description_placeholders"]["result"]
    assert not (folder / record.stored_name).exists()
    assert (folder / "someone_elses_file.bin").exists()
    assert store.records == []


async def test_version_step_guesses_and_validates(hass: HomeAssistant, old_unit: MockUnit, tmp_path: Path) -> None:
    """The version box is pre-filled from the file name, refuses non-versions, and is remembered."""
    entry = entry_for(old_unit)
    await setup(hass, entry)
    use_temp_firmware_folder(hass, tmp_path)
    menu = await choose(hass, await open_options(hass, entry), "firmware")
    form = await choose(hass, menu, "fw_update")
    with fake_upload(tmp_path, "AT-HDR-M2C-1144.BIN", FIRMWARE_BYTES):
        version_form = await submit(hass, form, {"file": FILE_ID})
    assert version_form["step_id"] == "fw_version"
    assert version_form["data_schema"]({})["version"] == "1.1.44"
    assert "only a guess" in version_form["description_placeholders"]["note"]
    bad = await submit(hass, version_form, {"version": "latest"})
    assert bad["errors"] == {"version": "invalid_version"}
    ok = await submit(hass, version_form, {"version": "v1.1.44"})
    assert ok["step_id"] == "fw_confirm"
    assert hass.data[DOMAIN_DATA].store.records[0].version == "1.1.44"
    back = await submit(hass, ok, {"confirm": False})
    assert "Nothing was sent" in back["description_placeholders"]["result"]
    assert not old_unit.fw_uploads


async def test_wrong_version_entered_fails_the_update(hass: HomeAssistant, old_unit: MockUnit, tmp_path: Path) -> None:
    """If the version you entered is not what the unit reports afterwards, the update is not a success."""
    entry = entry_for(old_unit)
    await setup(hass, entry)
    use_temp_firmware_folder(hass, tmp_path)
    confirm = await run_update(hass, entry, tmp_path, version="1.1.50")
    result = await finish_update(hass, confirm)
    message = result["description_placeholders"]["result"]
    assert "reports version 1.1.44, not the 1.1.50" in message
    assert hass.data[DOMAIN_DATA].store.records[0].verified is False


async def test_verified_version_is_offered_next_time(hass: HomeAssistant, old_unit: MockUnit, tmp_path: Path) -> None:
    """After a proven update the stored file remembers its version for the next unit."""
    entry = entry_for(old_unit)
    await setup(hass, entry)
    use_temp_firmware_folder(hass, tmp_path)
    await finish_update(hass, await run_update(hass, entry, tmp_path))
    record = hass.data[DOMAIN_DATA].store.records[0]
    assert record.verified
    assert record.version == "1.1.44"
    menu = await choose(hass, await open_options(hass, entry), "firmware")
    form = await choose(hass, menu, "fw_update")
    version_form = await submit(hass, form, {"stored": record.id})
    assert version_form["data_schema"]({})["version"] == "1.1.44"
    assert "already restarted and reported this version" in version_form["description_placeholders"]["note"]


async def test_upload_step_can_record_a_version(hass: HomeAssistant, unit: MockUnit, tmp_path: Path) -> None:
    """The store-only upload accepts an optional version and refuses a bad one."""
    entry = entry_for(unit)
    await setup(hass, entry)
    use_temp_firmware_folder(hass, tmp_path)
    menu = await choose(hass, await open_options(hass, entry), "firmware")
    form = await choose(hass, menu, "fw_upload")
    with fake_upload(tmp_path, "AT-HDR-M2C-1144.BIN", FIRMWARE_BYTES):
        bad = await submit(hass, form, {"file": FILE_ID, "version": "1.1"})
    assert bad["errors"] == {"version": "invalid_version"}
    assert hass.data[DOMAIN_DATA].store.records == []
    with fake_upload(tmp_path, "AT-HDR-M2C-1144.BIN", FIRMWARE_BYTES):
        good = await submit(hass, form, {"file": FILE_ID, "version": "1.1.44"})
    assert good["type"] is FlowResultType.MENU
    assert hass.data[DOMAIN_DATA].store.records[0].version == "1.1.44"


async def test_upload_is_sent_in_the_unit_page_format(hass: HomeAssistant, old_unit: MockUnit, tmp_path: Path) -> None:
    """The upload body starts each part with Content-Disposition, as the unit's own page does."""
    entry = entry_for(old_unit)
    await setup(hass, entry)
    use_temp_firmware_folder(hass, tmp_path)
    confirm = await run_update(hass, entry, tmp_path)
    await finish_update(hass, confirm)
    assert old_unit.fw_raw_heads
    head = old_unit.fw_raw_heads[0].lower().split(b"\r\n\r\n", 1)[0].split(b"\r\n")
    assert head[1].startswith(b'content-disposition: form-data; name="f"; filename=')
    assert head[2] == b"content-type: application/octet-stream"
    assert old_unit.fw_uploads == [len(FIRMWARE_BYTES)]


async def test_back_leaves_simple_forms_without_changing_anything(hass: HomeAssistant, unit: MockUnit) -> None:
    """Every simple form has a Back tick-box that returns to the menu and saves nothing."""
    entry = entry_for(unit)
    await setup(hass, entry)
    data = entry.runtime_data.data
    broadcast_before = data.broadcast
    timeout_before = data.telnet_timeout
    for step, values in (
        ("poll_interval", {"interval": "00:00:30"}),
        ("broadcast", {"enabled": not broadcast_before}),
        ("telnet_timeout", {"seconds": 300}),
        ("network", {"mode": "dhcp"}),
    ):
        form = await choose(hass, await open_options(hass, entry), step)
        assert "back" in form["data_schema"].schema
        menu = await submit(hass, form, {**values, "back": True})
        assert menu["type"] is FlowResultType.MENU
        assert menu["step_id"] == "init"
        assert menu["description_placeholders"]["result"] == ""
    assert "poll_interval" not in entry.options
    assert entry.runtime_data.data.broadcast == broadcast_before
    assert entry.runtime_data.data.telnet_timeout == timeout_before
    writes = [c for c in unit.commands("^(Broadcast|IPTimeout|IPStatic|IPDHCP)") if not c.endswith(" sta")]
    assert not writes


async def test_back_from_network_confirmation_keeps_what_was_typed(hass: HomeAssistant, unit: MockUnit) -> None:
    """Back on the confirmation returns to the network form with the same values, then to the menu."""
    entry = entry_for(unit)
    await setup(hass, entry)
    form = await network_form(hass, entry)
    typed = {"mode": "static", "ip_address": "127.0.0.2", "netmask": "255.255.0.0", "gateway": "127.0.0.254"}
    with patch("custom_components.atlona_m2c.config_flow.check_new_address", return_value=None):
        confirm = await submit(hass, form, typed)
    assert confirm["step_id"] == "network_confirm"
    assert "back" in confirm["data_schema"].schema

    again = await submit(hass, confirm, {"confirm": True, "back": True})
    assert again["type"] is FlowResultType.FORM
    assert again["step_id"] == "network"
    defaults = again["data_schema"]({})
    assert defaults["ip_address"] == "127.0.0.2"
    assert defaults["netmask"] == "255.255.0.0"
    assert defaults["gateway"] == "127.0.0.254"

    menu = await submit(hass, again, {"mode": "static", "back": True})
    assert menu["step_id"] == "init"
    fresh = await choose(hass, menu, "network")
    assert fresh["data_schema"]({})["ip_address"] != "127.0.0.2"
    assert not unit.commands("^IP(Static|DHCP)")


async def test_back_in_the_firmware_screens(hass: HomeAssistant, old_unit: MockUnit, tmp_path: Path) -> None:
    """Back steps one level at a time through the update path and sends nothing to the unit."""
    entry = entry_for(old_unit)
    await setup(hass, entry)
    use_temp_firmware_folder(hass, tmp_path)

    confirm = await run_update(hass, entry, tmp_path)
    assert confirm["step_id"] == "fw_confirm"
    version = await submit(hass, confirm, {"confirm": True, "back": True})
    assert version["step_id"] == "fw_version"
    update = await submit(hass, version, {"version": "1.1.44", "back": True})
    assert update["step_id"] == "fw_update"
    firmware = await submit(hass, update, {"back": True})
    assert firmware["type"] is FlowResultType.MENU
    assert firmware["step_id"] == "firmware"
    assert not old_unit.fw_uploads

    # The file chosen for the update was stored; the other firmware forms also go back.
    form = await choose(hass, firmware, "fw_upload")
    assert "back" in form["data_schema"].schema
    firmware = await submit(hass, form, {"back": True})
    assert firmware["step_id"] == "firmware"
    form = await choose(hass, firmware, "fw_delete")
    assert "back" in form["data_schema"].schema
    stored = hass.data[DOMAIN_DATA].store.records
    assert len(stored) == 1
    firmware = await submit(hass, form, {"stored": stored[0].id, "confirm": True, "back": True})
    assert firmware["step_id"] == "firmware"
    assert len(hass.data[DOMAIN_DATA].store.records) == 1


async def test_upload_form_without_a_file_is_refused(hass: HomeAssistant, unit: MockUnit, tmp_path: Path) -> None:
    """The file box is optional so Back works, so a missing file is refused with a message."""
    entry = entry_for(unit)
    await setup(hass, entry)
    use_temp_firmware_folder(hass, tmp_path)
    menu = await choose(hass, await open_options(hass, entry), "firmware")
    form = await choose(hass, menu, "fw_upload")
    result = await submit(hass, form, {})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "no_file"}
    assert hass.data[DOMAIN_DATA].store.records == []


async def test_device_record_gains_the_mac_without_deprecated_calls(hass: HomeAssistant, unit: MockUnit) -> None:
    """The MAC is added to the device's connections and the existing ones are kept."""
    from homeassistant.helpers import device_registry as dr

    entry = entry_for(unit)
    await setup(hass, entry)
    registry = dr.async_get(hass)
    devices = dr.async_entries_for_config_entry(registry, entry.entry_id)
    assert devices
    macs = {value for kind, value in devices[0].connections if kind == dr.CONNECTION_NETWORK_MAC}
    assert macs == {entry.runtime_data.data.mac}
