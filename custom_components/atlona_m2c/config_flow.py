"""Config flow, reconfigure, re-authentication and options for Atlona AT-HDR-M2C HASS."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

import voluptuous as vol
from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_MAC,
    CONF_POLL_INTERVAL,
    CONF_TELNET_PORT,
    CONF_WEB_PORT,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_TELNET_PORT,
    DEFAULT_WEB_PORT,
    DOMAIN,
    FIRMWARE_FOLDER,
    MAX_POLL_INTERVAL,
    MIN_POLL_INTERVAL,
    TELNET_TIMEOUT_MAX,
    TELNET_TIMEOUT_MIN,
)
from .coordinator import AtlonaConfigEntry, AtlonaCoordinator
from .firmware import (
    FirmwareRecord,
    FirmwareResult,
    FirmwareStore,
    FirmwareStoreError,
    async_update_unit,
    guess_version,
    looks_like_m2c,
    normalise_version,
)
from .network import async_address_answers, async_change_network, check_new_address
from .protocol import (
    AtlonaAuthError,
    AtlonaBusyError,
    AtlonaConnectionError,
    AtlonaError,
    AtlonaTimeoutError,
    AtlonaWebAuthError,
    AtlonaWebConnectionError,
)
from .unit import UnitIdentity, probe_unit, same_unit

_LOGGER = logging.getLogger(__name__)

_HMS = re.compile(r"^(\d{1,2}):([0-5]\d):([0-5]\d)$")


def parse_hms(text: str) -> int | None:
    """Turn HH:MM:SS into seconds, or None when it is not a valid refresh interval."""
    match = _HMS.match(text.strip())
    if match is None:
        return None
    seconds = int(match[1]) * 3600 + int(match[2]) * 60 + int(match[3])
    if not MIN_POLL_INTERVAL <= seconds <= MAX_POLL_INTERVAL:
        return None
    return seconds


def format_hms(seconds: int) -> str:
    """Turn seconds into HH:MM:SS."""
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def error_key(err: AtlonaError) -> str:
    """Map an error from the unit to a translation key."""
    if isinstance(err, AtlonaWebAuthError):
        return "web_login_failed"
    if isinstance(err, AtlonaWebConnectionError):
        return "web_unreachable"
    if isinstance(err, AtlonaAuthError):
        return "invalid_auth"
    if isinstance(err, AtlonaBusyError):
        return "user_busy"
    if isinstance(err, AtlonaTimeoutError):
        return "no_answer"
    if isinstance(err, AtlonaConnectionError):
        return "cannot_connect"
    return "unknown"


@asynccontextmanager
async def _paused(entry: ConfigEntry) -> AsyncIterator[None]:
    """Make room on the unit: it allows one Telnet session per user."""
    coordinator: AtlonaCoordinator | None = getattr(entry, "runtime_data", None)
    if coordinator is None:
        yield
        return
    async with coordinator.paused():
        yield


def _text() -> selector.TextSelector:
    return selector.TextSelector()


def _password() -> selector.TextSelector:
    return selector.TextSelector(
        selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
    )


def _port() -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(min=1, max=65535, mode=selector.NumberSelectorMode.BOX)
    )


BACK = "back"

class AtlonaConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up one unit."""

    VERSION = 1

    # ------------------------------------------------------------ user

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for the address and login of a unit."""
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            data = {
                CONF_HOST: host,
                CONF_TELNET_PORT: int(user_input[CONF_TELNET_PORT]),
                CONF_WEB_PORT: int(user_input[CONF_WEB_PORT]),
                CONF_USERNAME: user_input[CONF_USERNAME].strip(),
                CONF_PASSWORD: user_input[CONF_PASSWORD],
            }
            for entry in self._async_current_entries():
                if entry.data.get(CONF_HOST) == host:
                    return self.async_abort(reason="already_configured")
            try:
                found = await probe_unit(
                    async_get_clientsession(self.hass),
                    host,
                    data[CONF_TELNET_PORT],
                    data[CONF_WEB_PORT],
                    data[CONF_USERNAME],
                    data[CONF_PASSWORD],
                )
            except AtlonaError as err:
                errors["base"] = error_key(err)
            else:
                # The MAC address is the permanent ID where the firmware reports it
                # (1.1.41 and later); otherwise the IP address is used.
                await self.async_set_unique_id(found.mac or host)
                self._abort_if_unique_id_configured()
                if found.mac:
                    data[CONF_MAC] = found.mac
                title = f"AT-HDR-M2C {found.hostname or host}"
                return self.async_create_entry(title=title, data=data)

        defaults = user_input or {}
        schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=defaults.get(CONF_HOST, "")): _text(),
                vol.Required(CONF_USERNAME, default=defaults.get(CONF_USERNAME, "")): _text(),
                vol.Required(CONF_PASSWORD, default=defaults.get(CONF_PASSWORD, "")): _password(),
                vol.Required(
                    CONF_TELNET_PORT, default=defaults.get(CONF_TELNET_PORT, DEFAULT_TELNET_PORT)
                ): _port(),
                vol.Required(
                    CONF_WEB_PORT, default=defaults.get(CONF_WEB_PORT, DEFAULT_WEB_PORT)
                ): _port(),
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    # ------------------------------------------------------------ reconfigure

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the address Home Assistant uses to reach the unit (nothing is written to it)."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            tport = int(user_input[CONF_TELNET_PORT])
            wport = int(user_input[CONF_WEB_PORT])
            if any(
                other.entry_id != entry.entry_id and other.data.get(CONF_HOST) == host
                for other in self._async_current_entries()
            ):
                return self.async_abort(reason="already_configured")
            try:
                async with _paused(entry):
                    found: UnitIdentity = await probe_unit(
                        async_get_clientsession(self.hass),
                        host,
                        tport,
                        wport,
                        entry.data[CONF_USERNAME],
                        entry.data[CONF_PASSWORD],
                    )
            except AtlonaError as err:
                errors["base"] = error_key(err)
            else:
                if not same_unit(entry.data.get(CONF_MAC), found):
                    errors["base"] = "different_unit"
                else:
                    updates: dict[str, Any] = {
                        CONF_HOST: host,
                        CONF_TELNET_PORT: tport,
                        CONF_WEB_PORT: wport,
                    }
                    if found.mac:
                        updates[CONF_MAC] = found.mac
                    return self.async_update_reload_and_abort(entry, data_updates=updates)

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_HOST, default=(user_input or entry.data).get(CONF_HOST, "")
                ): _text(),
                vol.Required(
                    CONF_TELNET_PORT,
                    default=(user_input or entry.data).get(CONF_TELNET_PORT, DEFAULT_TELNET_PORT),
                ): _port(),
                vol.Required(
                    CONF_WEB_PORT,
                    default=(user_input or entry.data).get(CONF_WEB_PORT, DEFAULT_WEB_PORT),
                ): _port(),
            }
        )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=schema,
            errors=errors,
            description_placeholders={"name": entry.title},
        )

    # ------------------------------------------------------------ re-authentication

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """The unit refused the stored login."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a new user name and password."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                async with _paused(entry):
                    await probe_unit(
                        async_get_clientsession(self.hass),
                        entry.data[CONF_HOST],
                        entry.data[CONF_TELNET_PORT],
                        entry.data[CONF_WEB_PORT],
                        user_input[CONF_USERNAME].strip(),
                        user_input[CONF_PASSWORD],
                    )
            except AtlonaError as err:
                errors["base"] = error_key(err)
            else:
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        CONF_USERNAME: user_input[CONF_USERNAME].strip(),
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                    },
                )
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_USERNAME,
                    default=(user_input or entry.data).get(CONF_USERNAME, ""),
                ): _text(),
                vol.Required(CONF_PASSWORD): _password(),
            }
        )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=schema,
            errors=errors,
            description_placeholders={"name": entry.title},
        )

    # ------------------------------------------------------------ options

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> AtlonaOptionsFlow:
        """Return the options flow."""
        return AtlonaOptionsFlow()


class AtlonaOptionsFlow(OptionsFlow):
    """Configure one unit. Every screen returns to the menu, so the dialogue stays open."""

    def __init__(self) -> None:
        """Create the flow."""
        self._result = ""
        self._network: dict[str, str] = {}
        self._network_form: dict[str, str] = {}
        self._fw_record: FirmwareRecord | None = None
        self._fw_name = ""
        self._fw_expected = ""
        self._fw_content: bytes | None = None
        self._fw_task: asyncio.Task[None] | None = None
        self._fw_result: FirmwareResult | None = None

    # ------------------------------------------------------------ helpers

    @property
    def _coordinator(self) -> AtlonaCoordinator:
        entry: AtlonaConfigEntry = self.config_entry  # type: ignore[assignment]
        return entry.runtime_data

    @property
    def _store(self) -> FirmwareStore:
        from . import DOMAIN_DATA

        return self.hass.data[DOMAIN_DATA].store

    @property
    def _unit_name(self) -> str:
        return self.config_entry.title

    @staticmethod
    def _back_field() -> dict[Any, Any]:
        """The tick-box every Configure form carries (forms cannot hold a real button)."""
        return {vol.Optional(BACK, default=False): selector.BooleanSelector()}

    @staticmethod
    def _went_back(user_input: dict[str, Any] | None) -> bool:
        return bool(user_input and user_input.get(BACK))

    def _menu(self, step_id: str, options: list[str], **extra: str) -> ConfigFlowResult:
        result, self._result = self._result, ""
        return self.async_show_menu(
            step_id=step_id,
            menu_options=options,
            description_placeholders={"unit": self._unit_name, "result": result, **extra},
        )

    def _main_menu(self) -> ConfigFlowResult:
        self._network_form = {}
        return self._menu(
            "init",
            ["poll_interval", "broadcast", "telnet_timeout", "network", "firmware", "finish"],
        )

    def _firmware_menu(self) -> ConfigFlowResult:
        return self._menu(
            "firmware",
            ["fw_upload", "fw_update", "fw_delete", "fw_back"],
            folder=FIRMWARE_FOLDER,
            files=self._stored_files_text(),
        )

    def _stored_files_text(self) -> str:
        records = self._store.records
        if not records:
            return "none"
        return "; ".join(f"{r.name} ({r.size:,} bytes)" for r in records)

    # ------------------------------------------------------------ main menu

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the menu."""
        await self._store.async_load()
        return self._main_menu()

    async def async_step_finish(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Close the dialogue (everything was saved as it went)."""
        return self.async_create_entry(title="", data=dict(self.config_entry.options))

    # ------------------------------------------------------------ refresh interval

    async def async_step_poll_interval(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set how often the unit is polled."""
        errors: dict[str, str] = {}
        current = self.config_entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)
        if self._went_back(user_input):
            return self._main_menu()
        if user_input is not None:
            seconds = parse_hms(user_input["interval"])
            if seconds is None:
                errors["interval"] = "invalid_interval"
            else:
                self.hass.config_entries.async_update_entry(
                    self.config_entry,
                    options={**self.config_entry.options, CONF_POLL_INTERVAL: seconds},
                )
                self._result = f"Refresh interval set to {format_hms(seconds)}."
                return self._main_menu()
        schema = vol.Schema(
            {
                vol.Required(
                    "interval",
                    default=(user_input or {}).get("interval", format_hms(current)),
                ): _text(),
                **self._back_field(),
            }
        )
        return self.async_show_form(
            step_id="poll_interval",
            data_schema=schema,
            errors=errors,
            description_placeholders={"unit": self._unit_name},
        )

    # ------------------------------------------------------------ Broadcast

    async def async_step_broadcast(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Switch the unit's Broadcast setting (this writes to the unit)."""
        errors: dict[str, str] = {}
        data = self._coordinator.data
        current = bool(data.broadcast) if data else False
        if self._went_back(user_input):
            return self._main_menu()
        if user_input is not None:
            wanted = bool(user_input["enabled"])
            if wanted == current:
                self._result = "Device broadcast was left as it is."
                return self._main_menu()
            try:
                await self._coordinator.async_write("broadcast", wanted)
            except Exception as err:
                errors["base"] = "write_failed"
                self._result = ""
                return self.async_show_form(
                    step_id="broadcast",
                    data_schema=self._broadcast_schema(wanted),
                    errors=errors,
                    description_placeholders={"unit": self._unit_name, "error": str(err)},
                )
            self._result = f"Device broadcast is now {'on' if wanted else 'off'} on the unit."
            return self._main_menu()
        return self.async_show_form(
            step_id="broadcast",
            data_schema=self._broadcast_schema(current),
            description_placeholders={"unit": self._unit_name, "error": ""},
        )

    @staticmethod
    def _broadcast_schema(value: bool) -> vol.Schema:
        return vol.Schema(
            {
                vol.Required("enabled", default=value): selector.BooleanSelector(),
                **AtlonaOptionsFlow._back_field(),
            }
        )

    # ------------------------------------------------------------ Telnet time-out

    async def async_step_telnet_timeout(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set the unit's Telnet time-out (this writes to the unit)."""
        errors: dict[str, str] = {}
        data = self._coordinator.data
        current = (data.telnet_timeout if data else None) or 120
        if self._went_back(user_input):
            return self._main_menu()
        if user_input is not None:
            wanted = int(user_input["seconds"])
            if wanted == current:
                self._result = "The Telnet time-out was left as it is."
                return self._main_menu()
            try:
                await self._coordinator.async_write("telnet_timeout", wanted)
            except Exception:
                errors["base"] = "write_failed"
            else:
                self._result = f"The Telnet time-out is now {wanted} seconds."
                return self._main_menu()
        schema = vol.Schema(
            {
                vol.Required("seconds", default=current): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=TELNET_TIMEOUT_MIN,
                        max=TELNET_TIMEOUT_MAX,
                        mode=selector.NumberSelectorMode.BOX,
                        unit_of_measurement="s",
                    )
                ),
                **self._back_field(),
            }
        )
        return self.async_show_form(
            step_id="telnet_timeout",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "unit": self._unit_name,
                "current": str(current),
                "min": str(TELNET_TIMEOUT_MIN),
                "max": str(TELNET_TIMEOUT_MAX),
            },
        )

    # ------------------------------------------------------------ network (writes to the unit)

    async def async_step_network(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose new network settings for the unit."""
        errors: dict[str, str] = {}
        data = self._coordinator.data
        cur_ip = (data.ip if data else None) or self._coordinator.host
        cur_mask = (data.netmask if data else None) or "255.255.255.0"
        cur_gw = (data.gateway if data else None) or ""
        on_dhcp = bool(data and data.address_type and "dhcp" in data.address_type.lower())
        if self._went_back(user_input):
            return self._main_menu()
        if user_input is not None:
            mode = user_input["mode"]
            ip = user_input.get("ip_address", "").strip()
            mask = user_input.get("netmask", "").strip()
            gw = user_input.get("gateway", "").strip()
            if mode == "static":
                problem = check_new_address(ip, mask, gw, cur_ip)
                if problem:
                    errors["base"] = problem
                elif await async_address_answers(ip):
                    errors["base"] = "address_in_use"
            elif on_dhcp:
                errors["base"] = "already_dhcp"
            if not errors:
                self._network = {"mode": mode, "ip": ip, "mask": mask, "gateway": gw, "old": cur_ip}
                self._network_form = {
                    "mode": mode,
                    "ip_address": ip,
                    "netmask": mask,
                    "gateway": gw,
                }
                return await self.async_step_network_confirm()
        defaults = user_input or self._network_form
        schema = vol.Schema(
            {
                vol.Required("mode", default=defaults.get("mode", "dhcp" if on_dhcp else "static")): (
                    selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=["static", "dhcp"],
                            translation_key="network_mode",
                            mode=selector.SelectSelectorMode.LIST,
                        )
                    )
                ),
                vol.Optional("ip_address", default=defaults.get("ip_address", cur_ip)): _text(),
                vol.Optional("netmask", default=defaults.get("netmask", cur_mask)): _text(),
                vol.Optional("gateway", default=defaults.get("gateway", cur_gw)): _text(),
                **self._back_field(),
            }
        )
        return self.async_show_form(
            step_id="network",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "unit": self._unit_name,
                "current": f"{cur_ip} / {cur_mask} / {cur_gw}",
                "address_type": (data.address_type if data and data.address_type else "unknown"),
            },
        )

    async def async_step_network_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the final confirmation, then write to the unit."""
        net = self._network
        if self._went_back(user_input):
            return await self.async_step_network()
        if user_input is not None:
            if not user_input.get("confirm"):
                self._result = "Nothing was written to the unit."
                return self._main_menu()
            result = await async_change_network(
                self.hass,
                self._coordinator,
                net["mode"],
                net["ip"],
                net["mask"],
                net["gateway"],
            )
            self._result = result.message
            return self._main_menu()
        if net["mode"] == "dhcp":
            question = (
                f"Are you sure? This will switch the device to DHCP, so its address will no longer "
                f"be {net['old']}. Home Assistant will not know the new address and the unit will "
                "show as unavailable until you enter it under Reconfigure."
            )
        else:
            question = (
                f"Are you sure? This will change the device's IP address from {net['old']} "
                f"to {net['ip']}."
            )
        return self.async_show_form(
            step_id="network_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required("confirm", default=False): selector.BooleanSelector(),
                    **self._back_field(),
                }
            ),
            description_placeholders={"unit": self._unit_name, "question": question},
        )

    # ------------------------------------------------------------ firmware store

    async def async_step_firmware(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the firmware menu."""
        return self._firmware_menu()

    async def async_step_fw_back(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Return to the main menu."""
        return self._main_menu()

    async def _read_upload(self, file_id: str) -> tuple[str, bytes]:
        """Read an uploaded file into memory."""

        def read() -> tuple[str, bytes]:
            with process_uploaded_file(self.hass, file_id) as path:
                return path.name, path.read_bytes()

        return await self.hass.async_add_executor_job(read)

    @staticmethod
    def _file_field() -> selector.FileSelector:
        return selector.FileSelector(selector.FileSelectorConfig(accept=".bin,.BIN"))

    async def async_step_fw_upload(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Store a firmware file from your computer for later use on any unit."""
        errors: dict[str, str] = {}
        message = ""
        if self._went_back(user_input):
            return self._firmware_menu()
        if user_input is not None:
            typed = (user_input.get("version") or "").strip()
            version = normalise_version(typed) if typed else None
            if typed and version is None:
                errors["version"] = "invalid_version"
            elif not user_input.get("file"):
                errors["base"] = "no_file"
            else:
                try:
                    name, content = await self._read_upload(user_input["file"])
                    record, is_new = await self._store.async_add(name, content)
                    if version:
                        await self._store.async_set_version(record.id, version)
                except (FirmwareStoreError, ValueError) as err:
                    errors["base"] = "store_failed"
                    message = str(err)
            if not errors:
                self._result = (
                    f"Stored {record.name} ({record.size:,} bytes, SHA-256 {record.sha256[:16]}...)."
                    if is_new
                    else f"{record.name} was already stored (same checksum), so nothing was added."
                )
                return self._firmware_menu()
        return self.async_show_form(
            step_id="fw_upload",
            data_schema=vol.Schema(
                {
                    vol.Optional("file"): self._file_field(),
                    vol.Optional("version"): selector.TextSelector(),
                    **self._back_field(),
                }
            ),
            errors=errors,
            description_placeholders={"folder": FIRMWARE_FOLDER, "error": message},
        )

    def _record_options(self) -> list[selector.SelectOptionDict]:
        return [
            selector.SelectOptionDict(
                value=r.id,
                label=f"{r.name} - {r.size:,} bytes - added {r.added[:10]}",
            )
            for r in self._store.records
        ]

    async def async_step_fw_update(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose the file for this unit: one already stored, or a fresh upload."""
        errors: dict[str, str] = {}
        message = ""
        if self._went_back(user_input):
            return self._firmware_menu()
        if user_input is not None:
            stored_id = user_input.get("stored")
            upload_id = user_input.get("file")
            if bool(stored_id) == bool(upload_id):
                errors["base"] = "choose_one"
            else:
                try:
                    if upload_id:
                        name, content = await self._read_upload(upload_id)
                        record, _new = await self._store.async_add(name, content)
                    else:
                        record = self._store.get(stored_id)
                        if record is None:
                            raise FirmwareStoreError("That file is not stored")
                    content = await self._store.async_read(record)
                except (FirmwareStoreError, ValueError) as err:
                    errors["base"] = "store_failed"
                    message = str(err)
                else:
                    self._fw_record = record
                    self._fw_name = record.name
                    self._fw_content = content
                    return await self.async_step_fw_version()
        fields: dict[Any, Any] = {}
        options = self._record_options()
        if options:
            fields[vol.Optional("stored")] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=options, mode=selector.SelectSelectorMode.DROPDOWN
                )
            )
        fields[vol.Optional("file")] = self._file_field()
        fields.update(self._back_field())
        return self.async_show_form(
            step_id="fw_update",
            data_schema=vol.Schema(fields),
            errors=errors,
            description_placeholders={"unit": self._unit_name, "error": message},
        )

    async def async_step_fw_version(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask which version the chosen file contains (the file itself does not say)."""
        record = self._fw_record
        assert record is not None
        errors: dict[str, str] = {}
        if self._went_back(user_input):
            self._clear_fw()
            return await self.async_step_fw_update()
        if user_input is not None:
            version = normalise_version(str(user_input.get("version", "")))
            if version is None:
                errors["version"] = "invalid_version"
            else:
                self._fw_expected = version
                await self._store.async_set_version(
                    record.id, version, verified=record.verified and record.version == version
                )
                return await self.async_step_fw_confirm()
        guess = guess_version(record.name)
        default = record.version or guess or ""
        if record.verified and record.version:
            note = (
                "A unit has already restarted and reported this version "
                "after being updated from this file."
            )
        elif record.version:
            note = "This is the version you entered for this file earlier. Check it is right."
        elif guess:
            note = "This is only a guess from the file name. Check it is right."
        else:
            note = "The file name does not show a version, so please enter it."
        return self.async_show_form(
            step_id="fw_version",
            data_schema=vol.Schema(
                {
                    vol.Required("version", default=default): selector.TextSelector(),
                    **self._back_field(),
                }
            ),
            errors=errors,
            description_placeholders={"unit": self._unit_name, "file": record.name, "note": note},
        )

    async def async_step_fw_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show what is about to happen and ask for confirmation."""
        record = self._fw_record
        assert record is not None
        coordinator = self._coordinator
        data = coordinator.data
        version = data.firmware if data and data.firmware else "unknown"
        needs_name_ack = not looks_like_m2c(record.name)
        errors: dict[str, str] = {}
        if self._went_back(user_input):
            return await self.async_step_fw_version()
        if user_input is not None:
            if not user_input.get("confirm"):
                self._clear_fw()
                self._result = "Nothing was sent to the unit."
                return self._firmware_menu()
            if needs_name_ack and not user_input.get("name_ok"):
                errors["base"] = "name_not_acknowledged"
            else:
                return await self.async_step_fw_run()
        fields: dict[Any, Any] = {vol.Required("confirm", default=False): selector.BooleanSelector()}
        if needs_name_ack:
            fields[vol.Optional("name_ok", default=False)] = selector.BooleanSelector()
        fields.update(self._back_field())
        return self.async_show_form(
            step_id="fw_confirm",
            data_schema=vol.Schema(fields),
            errors=errors,
            description_placeholders={
                "unit": self._unit_name,
                "version": version,
                "expected": self._fw_expected,
                "file": record.name,
                "size": f"{record.size:,}",
                "sha": record.sha256,
                "name_warning": (
                    "The file name does not mention M2C. Tick the second box only if you have "
                    "checked this is firmware for the AT-HDR-M2C."
                    if needs_name_ack
                    else ""
                ),
            },
        )

    def _clear_fw(self) -> None:
        self._fw_record = None
        self._fw_content = None
        self._fw_task = None
        self._fw_name = ""
        self._fw_expected = ""

    async def async_step_fw_run(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Run the update (it carries on if this window is closed)."""
        if self._fw_task is None:
            assert self._fw_record is not None
            assert self._fw_content is not None
            record = self._fw_record
            store = self._store
            store.mark_in_use(record.id)
            from . import DOMAIN_DATA

            lock = self.hass.data[DOMAIN_DATA].firmware_lock
            real = self.hass.async_create_background_task(
                async_update_unit(
                    self._coordinator,
                    lock,
                    self._fw_name,
                    self._fw_content,
                    self._fw_expected,
                    store,
                    record.id,
                ),
                name="atlona_m2c_firmware_update",
            )
            real.add_done_callback(lambda _t: store.release(record.id))
            self._fw_task = self.hass.async_create_task(self._wait_for(real))
        if not self._fw_task.done():
            return self.async_show_progress(
                step_id="fw_run",
                progress_action="updating",
                description_placeholders={"unit": self._unit_name},
                progress_task=self._fw_task,
            )
        return self.async_show_progress_done(next_step_id="fw_done")

    async def _wait_for(self, real: asyncio.Task[FirmwareResult]) -> None:
        """Wait for the update. Closing the dialogue cancels this wait, never the update."""
        self._fw_result = await asyncio.shield(real)

    async def async_step_fw_done(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the outcome and return to the firmware menu."""
        result = self._fw_result
        self._clear_fw()
        self._fw_result = None
        self._result = result.message if result else "The update finished."
        return self._firmware_menu()

    async def async_step_fw_delete(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Delete a file this integration stored."""
        errors: dict[str, str] = {}
        message = ""
        options = self._record_options()
        if self._went_back(user_input):
            return self._firmware_menu()
        if not options:
            self._result = "There are no stored firmware files."
            return self._firmware_menu()
        if user_input is not None:
            if not user_input.get("confirm"):
                self._result = "Nothing was deleted."
                return self._firmware_menu()
            try:
                name = await self._store.async_delete(user_input["stored"])
            except FirmwareStoreError as err:
                errors["base"] = "delete_failed"
                message = str(err)
            else:
                self._result = f"Deleted {name} from the firmware folder."
                return self._firmware_menu()
        schema = vol.Schema(
            {
                vol.Required("stored"): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=options, mode=selector.SelectSelectorMode.DROPDOWN
                    )
                ),
                vol.Required("confirm", default=False): selector.BooleanSelector(),
                **self._back_field(),
            }
        )
        return self.async_show_form(
            step_id="fw_delete",
            data_schema=schema,
            errors=errors,
            description_placeholders={"folder": FIRMWARE_FOLDER, "error": message},
        )
