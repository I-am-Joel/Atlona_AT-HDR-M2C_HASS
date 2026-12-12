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
    FIRMWARE_RESTART_GRACE_SECONDS,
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
    #: The firmware version this file contains, as entered by you (never read from the file).
    version: str | None = None
    #: True once a unit has restarted and reported exactly this version after being updated from it.
    verified: bool = False


_VERSION_RE = re.compile(r"^\d{1,3}\.\d{1,3}\.\d{1,3}$")
_DOTTED_RE = re.compile(r"(?<!\d)(\d{1,3}\.\d{1,3}\.\d{1,3})(?!\d)")
_COMPACT_RE = re.compile(r"(?<!\d)(\d)(\d)(\d{2})(?!\d)")


def normalise_version(text: str) -> str | None:
    """Return a version like ``1.1.44`` from what was typed, or None if it is not one."""
    value = text.strip().lstrip("vV").strip()
    return value if _VERSION_RE.match(value) else None


def guess_version(name: str) -> str | None:
    """Guess a version from a file name (``...-1144.BIN`` gives ``1.1.44``). Only a suggestion."""
    stem = name.rsplit(".", 1)[0] if name.lower().endswith(".bin") else name
    dotted = _DOTTED_RE.search(stem)
    if dotted:
        return dotted.group(1)
    compact = _COMPACT_RE.search(stem)
    if compact:
        major, minor, patch = compact.groups()
        return f"{major}.{minor}.{int(patch)}"
    return None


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

    async def async_set_version(self, record_id: str, version: str, *, verified: bool = False) -> None:
        """Remember the version a stored file contains (as entered, or as proved by an update)."""
        await self.async_load()
        record = self._records.get(record_id)
        if record is None:
            return
        if record.version == version and record.verified == verified:
            return
        record.version = version
        record.verified = verified
        await self._async_save()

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
    expected: str | None = None


async def async_update_unit(
    coordinator: AtlonaCoordinator,
    lock: asyncio.Lock,
    name: str,
    content: bytes,
    expected: str,
    store: FirmwareStore | None = None,
    record_id: str | None = None,
) -> FirmwareResult:
    """Send a firmware file to one unit and wait for it to come back.

    The update only counts as successful when the unit has really restarted and
    reports exactly the version you said the file contains (``expected``).
    """
    if lock.locked():
        return FirmwareResult(False, "Another firmware update is already running.", expected=expected)
    async with lock:
        coordinator.updating_firmware = True
        coordinator.async_update_listeners()
        result = FirmwareResult(False, "The update did not finish.", expected=expected)
        try:
            async with coordinator.paused():
                result = await _run_update(coordinator, name, content, expected)
        except asyncio.CancelledError:
            result = FirmwareResult(False, "The update was interrupted.", expected=expected)
            raise
        except Exception as err:
            _LOGGER.exception("Firmware update failed unexpectedly")
            result = FirmwareResult(
                False, f"The update stopped unexpectedly: {err}", expected=expected
            )
        finally:
            coordinator.updating_firmware = False
            coordinator.async_update_listeners()
            _LOGGER.warning(
                "Firmware update of %s finished: %s (version before: %s, expected: %s, after: %s)",
                coordinator.host,
                "SUCCESS" if result.ok else "NOT successful",
                result.before,
                result.expected,
                result.after,
            )
            persistent_notification.async_create(
                coordinator.hass,
                f"{coordinator.config_entry.title}: {result.message}\n\n"
                f"Version before: {result.before or 'unknown'}\n"
                f"Version expected: {result.expected or 'unknown'}\n"
                f"Version after: {result.after or 'unknown'}",
                title="Atlona AT-HDR-M2C HASS firmware update",
                notification_id=f"{DOMAIN}_firmware_{coordinator.config_entry.entry_id}",
            )
            if result.ok and store is not None and record_id is not None:
                try:
                    await store.async_set_version(record_id, expected, verified=True)
                except Exception:
                    _LOGGER.debug("Could not record the verified version", exc_info=True)
            try:
                await coordinator.async_refresh_now()
            except Exception:
                _LOGGER.debug("Refresh after the update failed", exc_info=True)
    return result


async def _run_update(
    coordinator: AtlonaCoordinator, name: str, content: bytes, expected: str
) -> FirmwareResult:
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
        return FirmwareResult(
            False, f"Could not read the unit before the update: {err}", expected=expected
        )
    before = device.firmware
    _LOGGER.warning(
        "Firmware update of %s started (version before: %s, expected after: %s, file %s, %d bytes)",
        coordinator.host,
        before,
        expected,
        name,
        len(content),
    )
    try:
        reply = await web.upload_firmware(name, content)
    except AtlonaError as err:
        return FirmwareResult(False, f"The upload failed: {err}", before, expected=expected)
    if not reply.accepted:
        _LOGGER.warning("The unit at %s refused the firmware upload: %s", coordinator.host, reply.describe())
        return FirmwareResult(
            False,
            f"The unit did not accept the upload ({reply.describe()}); it did not start updating. "
            "Nothing was changed.",
            before,
            expected=expected,
        )

    state, code = await _watch_progress(web)
    if state == "rejected":
        return FirmwareResult(
            False,
            f"The unit rejected the file (code {code}). Nothing was changed.",
            before,
            expected=expected,
        )
    if state == "failed":
        return FirmwareResult(
            False,
            f"The unit reported that the update failed (code {code}). "
            "Check the unit's own web page before trying again.",
            before,
            expected=expected,
        )
    if state != "done":
        return FirmwareResult(
            False,
            "The unit did not report that the update had finished. "
            "Check the unit's own web page before trying again.",
            before,
            expected=expected,
        )

    # The unit's own page waits a few seconds and then sends REBOOT.
    await asyncio.sleep(FIRMWARE_REBOOT_DELAY)
    uptime_before = None
    try:
        latest, _av = parse_info(await web.read("info"))
        uptime_before = latest.uptime_seconds
    except AtlonaError:
        pass
    try:
        await web.command("REBOOT")
    except AtlonaError:
        pass  # the unit may close the connection as it restarts

    after, restarted = await _wait_for_restart(coordinator, uptime_before)
    if after is None:
        return FirmwareResult(
            False,
            "The file was sent and the unit was told to restart, but it did not answer "
            f"again within {FIRMWARE_WAIT_BACK_SECONDS} seconds. Check it before doing anything else.",
            before,
            expected=expected,
        )
    if not restarted:
        return FirmwareResult(
            False,
            f"The file was sent, but the unit did not restart: it is still running and reports "
            f"version {after}. Restart it yourself (switch it off and on), then check its version.",
            before,
            after,
            expected,
        )
    if after != expected:
        return FirmwareResult(
            False,
            f"The unit restarted but reports version {after}, not the {expected} you said the file "
            "contains. Check that you entered the right version and chose the right file.",
            before,
            after,
            expected,
        )
    if before == after:
        return FirmwareResult(
            True,
            f"The unit restarted and reports version {after}, as expected. "
            "(It was already running that version.)",
            before,
            after,
            expected,
        )
    return FirmwareResult(
        True,
        f"Updated from version {before} to version {after}, as expected. The unit restarted.",
        before,
        after,
        expected,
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


async def _wait_for_restart(
    coordinator: AtlonaCoordinator, uptime_before: int | None
) -> tuple[str | None, bool]:
    """Wait for the unit to answer again after the restart command.

    Returns the version it reports and whether a restart was seen: either it stopped
    answering for a while, or its uptime went back below what it was before.
    """
    loop = asyncio.get_running_loop()
    started = loop.time()
    end = started + FIRMWARE_WAIT_BACK_SECONDS
    web = WebSession(
        coordinator.http_session,
        coordinator.host,
        coordinator.web_port,
        coordinator.username,
        coordinator.password,
    )
    went_down = False
    last_version: str | None = None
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
            went_down = True
            continue
        if not device.firmware:
            went_down = True
            continue
        last_version = device.firmware
        uptime = device.uptime_seconds
        uptime_reset = (
            uptime is not None and uptime_before is not None and uptime < uptime_before
        )
        if went_down or uptime_reset:
            return device.firmware, True
        if loop.time() - started >= FIRMWARE_RESTART_GRACE_SECONDS:
            return device.firmware, False
    return last_version if last_version and went_down is False else None, False
