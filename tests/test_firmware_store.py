"""Tests for the firmware store's safety rules."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from homeassistant.components import persistent_notification as pn
from homeassistant.core import HomeAssistant

from custom_components.atlona_m2c.firmware import (
    FirmwareRecord,
    FirmwareStore,
    FirmwareStoreError,
    async_update_unit,
    guess_version,
    looks_like_m2c,
    normalise_version,
)

from .conftest import entry_for
from .helpers import setup
from .mock_unit import MockUnit

CONTENT = bytes(range(256)) * 600


@pytest.fixture
def store(hass: HomeAssistant, tmp_path: Path) -> FirmwareStore:
    """A store in a temporary folder."""
    return FirmwareStore(hass, tmp_path / "atlona_at-hdr-m2c_firmware")


async def test_add_records_size_and_checksum(store: FirmwareStore) -> None:
    """A stored file has its size and SHA-256 recorded and is read back intact."""
    record, new = await store.async_add("AT-HDR-M2C-1144.BIN", CONTENT)
    assert new
    assert record.size == len(CONTENT)
    assert len(record.sha256) == 64
    assert await store.async_read(record) == CONTENT


async def test_names_are_made_safe(store: FirmwareStore) -> None:
    """Path tricks in the uploaded name never reach the disk."""
    record, _ = await store.async_add("../../etc/evil M2C?.bin", CONTENT)
    assert "/" not in record.stored_name
    assert ".." not in record.stored_name
    assert (store.folder / record.stored_name).parent == store.folder


async def test_size_limits(store: FirmwareStore) -> None:
    """Implausible sizes are refused."""
    with pytest.raises(FirmwareStoreError):
        await store.async_add("a.bin", b"x" * 10)
    with pytest.raises(FirmwareStoreError):
        await store.async_add("a.bin", b"x" * (17 * 1024 * 1024))
    with pytest.raises(FirmwareStoreError):
        await store.async_add("a.zip", CONTENT)


async def test_read_detects_changes(store: FirmwareStore) -> None:
    """A file that changed on disk is never sent to a unit."""
    record, _ = await store.async_add("AT-HDR-M2C-1144.BIN", CONTENT)
    (store.folder / record.stored_name).write_bytes(CONTENT[:-1] + b"\x00")
    with pytest.raises(FirmwareStoreError):
        await store.async_read(record)
    (store.folder / record.stored_name).unlink()
    with pytest.raises(FirmwareStoreError):
        await store.async_read(record)


async def test_delete_only_own_files(store: FirmwareStore) -> None:
    """Only indexed files are deleted, and nothing else in the folder is touched."""
    record, _ = await store.async_add("AT-HDR-M2C-1144.BIN", CONTENT)
    other = store.folder / "other.bin"
    other.write_bytes(b"mine")
    with pytest.raises(FirmwareStoreError):
        await store.async_delete("not-a-record")
    await store.async_delete(record.id)
    assert not (store.folder / record.stored_name).exists()
    assert other.exists()


async def test_delete_refused_while_in_use(store: FirmwareStore) -> None:
    """A file in use by a running update cannot be deleted."""
    record, _ = await store.async_add("AT-HDR-M2C-1144.BIN", CONTENT)
    store.mark_in_use(record.id)
    with pytest.raises(FirmwareStoreError):
        await store.async_delete(record.id)
    store.release(record.id)
    await store.async_delete(record.id)


async def test_delete_refuses_path_tricks(store: FirmwareStore, tmp_path: Path) -> None:
    """A tampered index entry pointing outside the folder is refused."""
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    store._records["x"] = FirmwareRecord("x", "x.bin", "../victim.txt", 7, "0" * 64, "2026-01-01")
    with pytest.raises(FirmwareStoreError):
        await store.async_delete("x")
    assert victim.exists()
    store._records["y"] = FirmwareRecord("y", "y.bin", "/etc/passwd", 7, "0" * 64, "2026-01-01")
    with pytest.raises(FirmwareStoreError):
        await store.async_delete("y")


async def test_delete_does_not_follow_links(store: FirmwareStore, tmp_path: Path) -> None:
    """A link in the folder is left alone."""
    record, _ = await store.async_add("AT-HDR-M2C-1144.BIN", CONTENT)
    target = tmp_path / "target.bin"
    target.write_bytes(CONTENT)
    path = store.folder / record.stored_name
    path.unlink()
    path.symlink_to(target)
    with pytest.raises(FirmwareStoreError):
        await store.async_delete(record.id)
    assert target.exists()


async def test_index_survives_reload(hass: HomeAssistant, tmp_path: Path) -> None:
    """The index is saved and read back."""
    folder = tmp_path / "fw"
    first = FirmwareStore(hass, folder)
    record, _ = await first.async_add("AT-HDR-M2C-1144.BIN", CONTENT)
    second = FirmwareStore(hass, folder)
    await second.async_load()
    assert [r.id for r in second.records] == [record.id]


def test_name_hint() -> None:
    """The M2C name check is a hint only."""
    assert looks_like_m2c("AT-HDR-M2C-1144.BIN")
    assert looks_like_m2c("at_hdr_m2c.bin")
    assert not looks_like_m2c("firmware.bin")


async def test_one_update_at_a_time(hass: HomeAssistant, old_unit: MockUnit) -> None:
    """A second update is refused while one is running."""
    entry = entry_for(old_unit)
    await setup(hass, entry)
    lock = asyncio.Lock()
    await lock.acquire()
    result = await async_update_unit(entry.runtime_data, lock, "AT-HDR-M2C-1144.BIN", CONTENT, "1.1.44")
    assert not result.ok
    assert "already running" in result.message
    assert not old_unit.fw_uploads


async def test_update_leaves_a_notification_and_resumes_polling(
    hass: HomeAssistant, old_unit: MockUnit
) -> None:
    """The result is posted as a notification and the unit is read again afterwards."""
    entry = entry_for(old_unit)
    await setup(hass, entry)
    result = await async_update_unit(entry.runtime_data, asyncio.Lock(), "AT-HDR-M2C-1144.BIN", CONTENT, "1.1.44")
    assert result.ok
    assert result.before == "1.1.22"
    assert result.after == "1.1.44"
    await hass.async_block_till_done()
    notifications = pn._async_get_or_create_notifications(hass)
    assert f"atlona_m2c_firmware_{entry.entry_id}" in notifications
    assert entry.runtime_data.data.firmware == "1.1.44"
    assert entry.runtime_data.telnet_online


def test_version_guess_and_normalise() -> None:
    """The file-name guess is only a suggestion, and typed versions are tidied."""
    assert guess_version("AT-HDR-M2C-1144.BIN") == "1.1.44"
    assert guess_version("AT-HDR-M2C_v1.1.44.bin") == "1.1.44"
    assert guess_version("AT-HDR-M2C-1205.bin") == "1.2.5"
    assert guess_version("firmware.bin") is None
    assert guess_version("AT-HDR-M2C.bin") is None
    assert normalise_version(" V1.1.44 ") == "1.1.44"
    assert normalise_version("1.1") is None
    assert normalise_version("1.1.44.2") is None
    assert normalise_version("abc") is None


async def test_version_is_remembered_and_old_index_still_loads(hass: HomeAssistant, tmp_path: Path) -> None:
    """The version (and whether a unit proved it) survives a restart; old records load."""
    folder = tmp_path / "fw"
    first = FirmwareStore(hass, folder)
    record, _ = await first.async_add("AT-HDR-M2C-1144.BIN", CONTENT)
    assert record.version is None
    assert not record.verified
    await first.async_set_version(record.id, "1.1.44")
    await first.async_set_version(record.id, "1.1.44", verified=True)
    second = FirmwareStore(hass, folder)
    await second.async_load()
    loaded = second.get(record.id)
    assert loaded is not None
    assert loaded.version == "1.1.44"
    assert loaded.verified


async def test_update_success_needs_version_and_restart(hass: HomeAssistant, old_unit: MockUnit) -> None:
    """Success: the unit restarted and reports the expected version; it is recorded as verified."""
    entry = entry_for(old_unit)
    await setup(hass, entry)
    store = FirmwareStore(hass, Path(hass.config.path("fw_ok")))
    record, _ = await store.async_add("AT-HDR-M2C-1144.BIN", CONTENT)
    result = await async_update_unit(
        entry.runtime_data, asyncio.Lock(), record.name, CONTENT, "1.1.44", store, record.id
    )
    assert result.ok
    assert (result.before, result.expected, result.after) == ("1.1.22", "1.1.44", "1.1.44")
    assert "as expected" in result.message
    loaded = store.get(record.id)
    assert loaded is not None
    assert loaded.version == "1.1.44"
    assert loaded.verified


async def test_update_wrong_expected_version_is_a_failure(hass: HomeAssistant, old_unit: MockUnit) -> None:
    """The unit restarts on 1.1.44 but 1.1.45 was expected: not a success, and not marked verified."""
    entry = entry_for(old_unit)
    await setup(hass, entry)
    store = FirmwareStore(hass, Path(hass.config.path("fw_bad")))
    record, _ = await store.async_add("AT-HDR-M2C-1144.BIN", CONTENT)
    result = await async_update_unit(
        entry.runtime_data, asyncio.Lock(), record.name, CONTENT, "1.1.45", store, record.id
    )
    assert not result.ok
    assert "reports version 1.1.44, not the 1.1.45" in result.message
    assert result.after == "1.1.44"
    assert not store.get(record.id).verified


async def test_update_without_restart_is_a_failure(hass: HomeAssistant, old_unit: MockUnit) -> None:
    """If the unit never restarts, the update is reported as not done and nothing is claimed."""
    old_unit.reboot_ignored = True
    entry = entry_for(old_unit)
    await setup(hass, entry)
    result = await async_update_unit(
        entry.runtime_data, asyncio.Lock(), "AT-HDR-M2C-1144.BIN", CONTENT, "1.1.44"
    )
    assert not result.ok
    assert "did not restart" in result.message
    assert "still running and reports version 1.1.22" in result.message
    assert old_unit.firmware == "1.1.22"


async def test_same_version_reflash_is_judged_by_the_restart(hass: HomeAssistant, unit: MockUnit) -> None:
    """Re-flashing the version already installed succeeds only if the unit really restarted."""
    unit.firmware_after = "1.1.44"
    entry = entry_for(unit)
    await setup(hass, entry)
    result = await async_update_unit(
        entry.runtime_data, asyncio.Lock(), "AT-HDR-M2C-1144.BIN", CONTENT, "1.1.44"
    )
    assert result.ok
    assert "already running that version" in result.message
    unit.reboot_ignored = True
    again = await async_update_unit(
        entry.runtime_data, asyncio.Lock(), "AT-HDR-M2C-1144.BIN", CONTENT, "1.1.44"
    )
    assert not again.ok
    assert "did not restart" in again.message


async def test_refused_upload_reports_the_units_reply(hass: HomeAssistant, old_unit: MockUnit) -> None:
    """The unit's HTTP status and reply are shown, and nothing is restarted."""
    old_unit.fw_reply = "busy"
    old_unit.fw_http_status = 503
    entry = entry_for(old_unit)
    await setup(hass, entry)
    result = await async_update_unit(
        entry.runtime_data, asyncio.Lock(), "AT-HDR-M2C-1144.BIN", CONTENT, "1.1.44"
    )
    assert not result.ok
    assert "HTTP 503, reply 'busy'" in result.message
    assert not old_unit.commands("^web:REBOOT")


async def test_info_page_with_invalid_utf8_is_read(hass: HomeAssistant, unit: MockUnit) -> None:
    """A byte that is not valid UTF-8 no longer breaks the polling."""
    unit.bad_bytes = True
    entry = entry_for(unit)
    await setup(hass, entry)
    assert entry.runtime_data.last_update_success
    assert entry.runtime_data.data.av is not None
    assert entry.runtime_data.data.av.video_format == "1920x1080p@60"
