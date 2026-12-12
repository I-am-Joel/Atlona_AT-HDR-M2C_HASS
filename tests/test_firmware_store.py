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
    looks_like_m2c,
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
    result = await async_update_unit(entry.runtime_data, lock, "AT-HDR-M2C-1144.BIN", CONTENT)
    assert not result.ok
    assert "already running" in result.message
    assert not old_unit.fw_uploads


async def test_update_leaves_a_notification_and_resumes_polling(
    hass: HomeAssistant, old_unit: MockUnit
) -> None:
    """The result is posted as a notification and the unit is read again afterwards."""
    entry = entry_for(old_unit)
    await setup(hass, entry)
    result = await async_update_unit(entry.runtime_data, asyncio.Lock(), "AT-HDR-M2C-1144.BIN", CONTENT)
    assert result.ok
    assert result.before == "1.1.22"
    assert result.after == "1.1.44"
    await hass.async_block_till_done()
    notifications = pn._async_get_or_create_notifications(hass)
    assert f"atlona_m2c_firmware_{entry.entry_id}" in notifications
    assert entry.runtime_data.data.firmware == "1.1.44"
    assert entry.runtime_data.telnet_online
