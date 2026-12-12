"""Firmware store and firmware update for the Atlona AT-HDR-M2C HASS integration.

Safety rules built in here:

* Files are kept in a folder of their own, ``atlona_at-hdr-m2c_firmware`` in the
  Home Assistant configuration folder, and only files the integration itself
  stored (listed in its own index) are ever offered or deleted.
* A file is checked against its recorded size and SHA-256 before it is sent.
* One unit is updated at a time, never a batch.
* The unit's current version is read first, and the update stops on the unit's
  rejection codes (129/130, 514 to 519).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import (
    DOMAIN,
    FIRMWARE_BACK_STEP_SECONDS,
    FIRMWARE_CHECK_SECONDS,
    FIRMWARE_FOLDER,
    FIRMWARE_MAX_BYTES,
    FIRMWARE_MIN_BYTES,
    FIRMWARE_POLL_SECONDS,
    FIRMWARE_REBOOT_DELAY,
    FIRMWARE_WAIT_BACK_SECONDS,
)
from .protocol import (
    AtlonaError,
    TelnetSession,
    WebSession,
    classify_firmware_status,
    parse_info,
)

if TYPE_CHECKING:
    from .coordinator import AtlonaCoordinator

_LOGGER = logging.getLogger(__name__)

STORE_VERSION = 1
_SAFE_CHARS = re.compile(r"[^A-Za-z0-9._-]")


class FirmwareStoreError(Exception):
    """A firmware file could not be stored, read or deleted."""


@dataclass
class FirmwareRecord:
    """One firmware file the integration stored."""

    id: str
    name: str
    stored_name: str
    size: int
    sha256: str
    added: str


def looks_like_m2c(name: str) -> bool:
    """Return True when a file name mentions the M2C (a hint, not a guarantee)."""
    return "m2c" in name.lower()


def _safe_name(name: str) -> str:
    base = Path(name.replace("\\", "/")).name
    cleaned = _SAFE_CHARS.sub("_", base).strip("._") or "firmware.bin"
    cleaned = cleaned[:80]
    if not cleaned.lower().endswith(".bin"):
        cleaned += ".bin"
    return cleaned


class FirmwareStore:
    """The folder of firmware files and its index."""

    def __init__(self, hass: HomeAssistant, folder: Path | None = None) -> None:
        """Create the store (nothing is created on disk until a file is added)."""
        self._hass = hass
        self._dir = folder or Path(hass.config.path(FIRMWARE_FOLDER))
        self._store: Store[dict[str, list[dict[str, object]]]] = Store(
            hass, STORE_VERSION, f"{DOMAIN}.firmware"
        )
        self._records: dict[str, FirmwareRecord] = {}
        self._in_use: set[str] = set()
        self._loaded = False

    @property
    def folder(self) -> Path:
        """Folder the files are kept in."""
        return self._dir

    async def async_load(self) -> None:
        """Read the index."""
        if self._loaded:
            return
        stored = await self._store.async_load() or {}
        for raw in stored.get("files", []):
            try:
                record = FirmwareRecord(**raw)  # type: ignore[arg-type]
            except TypeError:
                continue
            self._records[record.id] = record
        self._loaded = True

    async def _async_save(self) -> None:
        await self._store.async_save({"files": [asdict(r) for r in self._records.values()]})

    @property
    def records(self) -> list[FirmwareRecord]:
        """Stored files, newest first."""
        return sorted(self._records.values(), key=lambda r: r.added, reverse=True)

    def get(self, record_id: str) -> FirmwareRecord | None:
        """Return a record by id."""
        return self._records.get(record_id)

    def is_in_use(self, record_id: str) -> bool:
        """Return True while an update from this file is running."""
        return record_id in self._in_use

    def mark_in_use(self, record_id: str) -> None:
        """Note that an update from this file has started."""
        self._in_use.add(record_id)

    def release(self, record_id: str) -> None:
        """Note that an update from this file has finished."""
        self._in_use.discard(record_id)

    def _path_for(self, record: FirmwareRecord) -> Path:
        """Return the file path, refusing anything outside the folder."""
        if record.stored_name != Path(record.stored_name).name or not record.stored_name:
            raise FirmwareStoreError("The stored file name is not valid")
        path = self._dir / record.stored_name
        if path.resolve().parent != self._dir.resolve():
            raise FirmwareStoreError("The file is not inside the firmware folder")
        return path

    async def async_add(self, original_name: str, content: bytes) -> tuple[FirmwareRecord, bool]:
        """Store a file. Returns the record and whether it was new."""
        await self.async_load()
        if not FIRMWARE_MIN_BYTES <= len(content) <= FIRMWARE_MAX_BYTES:
            raise FirmwareStoreError(
                f"The file is {len(content):,} bytes; firmware files are between "
                f"{FIRMWARE_MIN_BYTES:,} and {FIRMWARE_MAX_BYTES:,} bytes"
            )
        if not original_name.lower().endswith(".bin"):
            raise FirmwareStoreError("Firmware files end in .bin")
        digest = hashlib.sha256(content).hexdigest()
        record_id = digest[:16]
        existing = self._records.get(record_id)
        if existing is not None:
            try:
                await self.async_read(existing)
            except FirmwareStoreError:
                pass  # the file went missing or changed: store it again below
            else:
                return existing, False
        safe = _safe_name(original_name)
        record = FirmwareRecord(
            id=record_id,
            name=Path(original_name.replace("\\", "/")).name,
            stored_name=f"{digest[:12]}_{safe}",
            size=len(content),
            sha256=digest,
            added=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        path = self._path_for(record)
        await self._hass.async_add_executor_job(self._write_file, path, content)
        self._records[record.id] = record
        await self._async_save()
        return record, True

    @staticmethod
    def _write_file(path: Path, content: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".part")
        tmp.write_bytes(content)
        os.replace(tmp, path)

    async def async_read(self, record: FirmwareRecord) -> bytes:
        """Read a stored file and check it against its recorded size and SHA-256."""
        path = self._path_for(record)

        def read() -> bytes:
            if path.is_symlink() or not path.is_file():
                raise FirmwareStoreError("The stored firmware file is missing")
            return path.read_bytes()

        content = await self._hass.async_add_executor_job(read)
        if len(content) != record.size or hashlib.sha256(content).hexdigest() != record.sha256:
            raise FirmwareStoreError(
                "The stored firmware file no longer matches its recorded size and checksum"
            )
        return content

    async def async_delete(self, record_id: str) -> str:
        """Delete a stored file (only files this integration stored)."""
        await self.async_load()
        record = self._records.get(record_id)
        if record is None:
            raise FirmwareStoreError("That file is not one this integration stored")
        if record_id in self._in_use:
            raise FirmwareStoreError("An update from this file is running")
        path = self._path_for(record)

        def remove() -> None:
            if path.is_symlink():
                raise FirmwareStoreError("The stored file is a link; it was left alone")
            if path.is_file():
                path.unlink()

        await self._hass.async_add_executor_job(remove)
        del self._records[record_id]
        await self._async_save()
        return record.name


@dataclass
class FirmwareResult:
    """Outcome of an update."""

    ok: bool
    message: str
    before: str | None = None
    after: str | None = None


async def async_update_unit(
    coordinator: AtlonaCoordinator,
    lock: asyncio.Lock,
    name: str,
    content: bytes,
) -> FirmwareResult:
    """Send a firmware file to one unit and wait for it to come back."""
    if lock.locked():
        return FirmwareResult(False, "Another firmware update is already running.")
    async with lock:
        coordinator.updating_firmware = True
        coordinator.async_update_listeners()
        result = FirmwareResult(False, "The update did not finish.")
        try:
            async with coordinator.paused():
                result = await _run_update(coordinator, name, content)
        except asyncio.CancelledError:
            result = FirmwareResult(False, "The update was interrupted.")
            raise
        except Exception as err:
            _LOGGER.exception("Firmware update failed unexpectedly")
            result = FirmwareResult(False, f"The update stopped unexpectedly: {err}")
        finally:
            coordinator.updating_firmware = False
            coordinator.async_update_listeners()
            persistent_notification.async_create(
                coordinator.hass,
                f"{coordinator.config_entry.title}: {result.message}",
                title="Atlona AT-HDR-M2C HASS firmware update",
                notification_id=f"{DOMAIN}_firmware_{coordinator.config_entry.entry_id}",
            )
            try:
                await coordinator.async_refresh_now()
            except Exception:
                _LOGGER.debug("Refresh after the update failed", exc_info=True)
    return result


async def _run_update(coordinator: AtlonaCoordinator, name: str, content: bytes) -> FirmwareResult:
    web = WebSession(
        coordinator.http_session,
        coordinator.host,
        coordinator.web_port,
        coordinator.username,
        coordinator.password,
    )
    try:
        await web.login()
        device, _av = parse_info(await web.read("info"))
    except AtlonaError as err:
        return FirmwareResult(False, f"Could not read the unit before the update: {err}")
    before = device.firmware
    _LOGGER.warning(
        "Firmware update of %s started (version before: %s, file %s, %d bytes)",
        coordinator.host,
        before,
        name,
        len(content),
    )
    try:
        accepted = await web.upload_firmware(name, content)
    except AtlonaError as err:
        return FirmwareResult(False, f"The upload failed: {err}", before)
    if not accepted:
        return FirmwareResult(False, "The unit did not accept the upload.", before)

    state, code = await _watch_progress(web)
    if state == "rejected":
        return FirmwareResult(
            False,
            f"The unit rejected the file (code {code}). Nothing was changed.",
            before,
        )
    if state == "failed":
        return FirmwareResult(
            False,
            f"The unit reported that the update failed (code {code}). "
            "Check the unit's own web page before trying again.",
            before,
        )
    if state != "done":
        return FirmwareResult(
            False,
            "The unit did not report that the update had finished. "
            "Check the unit's own web page before trying again.",
            before,
        )

    # The unit's own page waits a few seconds and then sends REBOOT.
    await asyncio.sleep(FIRMWARE_REBOOT_DELAY)
    try:
        await web.command("REBOOT")
    except AtlonaError:
        pass  # the unit may close the connection as it restarts

    after = await _wait_for_unit(coordinator)
    if after is None:
        return FirmwareResult(
            False,
            "The file was sent and the unit was told to restart, but it did not answer "
            f"again within {FIRMWARE_WAIT_BACK_SECONDS} seconds. Check it before doing anything else.",
            before,
        )
    if after == before:
        return FirmwareResult(
            True,
            f"The unit restarted and still reports version {after}. "
            "The file may be the version already installed.",
            before,
            after,
        )
    return FirmwareResult(
        True, f"Updated from version {before} to version {after}.", before, after
    )


async def _watch_progress(web: WebSession) -> tuple[str, int | None]:
    """Poll the unit's update status once a second until it settles."""
    code: int | None = None
    for _ in range(int(FIRMWARE_CHECK_SECONDS / FIRMWARE_POLL_SECONDS)):
        await asyncio.sleep(FIRMWARE_POLL_SECONDS)
        try:
            code = await web.firmware_status()
        except AtlonaError:
            continue
        state = classify_firmware_status(code)
        if state != "working":
            return state, code
    return "timeout", code


async def _wait_for_unit(coordinator: AtlonaCoordinator) -> str | None:
    """Wait until Telnet and the web page answer again; return the firmware version."""
    loop = asyncio.get_running_loop()
    end = loop.time() + FIRMWARE_WAIT_BACK_SECONDS
    web = WebSession(
        coordinator.http_session,
        coordinator.host,
        coordinator.web_port,
        coordinator.username,
        coordinator.password,
    )
    while loop.time() < end:
        await asyncio.sleep(FIRMWARE_BACK_STEP_SECONDS)
        telnet = TelnetSession(
            coordinator.host, coordinator.telnet_port, coordinator.username, coordinator.password
        )
        try:
            await telnet.connect()
            await telnet.close(notify=False)
            device, _av = parse_info(await web.read("info"))
        except AtlonaError:
            continue
        if device.firmware:
            return device.firmware
    return None
