"""Coordinator for one Atlona AT-HDR-M2C."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    AV_NO_SIGNAL_READS,
    AV_SETTLE_MAX_LOOPS,
    AV_SETTLE_READS,
    AV_SETTLE_SECONDS,
    CONF_MAC,
    CONF_POLL_INTERVAL,
    CONF_TELNET_PORT,
    CONF_WEB_PORT,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
    RECONNECT_DELAYS,
    RESYNC_SECONDS,
    TELNET_KEEPALIVE_SECONDS,
)
from .protocol import (
    AtlonaAuthError,
    AtlonaBusyError,
    AtlonaCommandError,
    AtlonaConnectionError,
    AtlonaError,
    AvInfo,
    TelnetSession,
    WebSession,
    parse_bool,
    parse_info,
    parse_int,
    parse_ipcfg,
    parse_system_status,
    value_for,
)

_LOGGER = logging.getLogger(__name__)

type AtlonaConfigEntry = ConfigEntry[AtlonaCoordinator]


@dataclass
class UnitData:
    """Everything known about one unit."""

    # Settings (Telnet, announced by Broadcast)
    volume: int | None = None
    bass: int | None = None
    treble: int | None = None
    mute: bool | None = None
    audio_out: bool | None = None
    hdcp: bool | None = None
    broadcast: bool | None = None
    # Settings that are not announced
    audio_delay: int | None = None
    # Web page settings
    pref_timing: int | None = None
    hdmi_out_available: bool = False
    hdmi_pcm2_available: bool = True
    telnet_timeout: int | None = None
    # Audio and video (web Info page, polled, debounced)
    av: AvInfo | None = None
    # Identity
    model: str | None = None
    firmware: str | None = None
    boot: str | None = None
    hostname: str | None = None
    ip: str | None = None
    netmask: str | None = None
    gateway: str | None = None
    mac: str | None = None
    address_type: str | None = None
    # Health
    web_ok: bool = False


# name -> (UnitData field, kind)
_PUSH_FIELDS: dict[str, tuple[str, str]] = {
    "VOUT1": ("volume", "int"),
    "BASS1": ("bass", "int"),
    "TREBLE1": ("treble", "int"),
    "VOUTMute1": ("mute", "bool"),
    "AudioOut1": ("audio_out", "bool"),
    "HDCPSet1": ("hdcp", "bool"),
    "PrefTimg": ("pref_timing", "int"),
    "IPTimeout": ("telnet_timeout", "int"),
    "Broadcast": ("broadcast", "bool"),
}

#: Settings that can be written: key -> (Telnet command, kind)
WRITABLE: dict[str, tuple[str, str]] = {
    "volume": ("VOUT1", "int"),
    "bass": ("BASS1", "int"),
    "treble": ("TREBLE1", "int"),
    "mute": ("VOUTMute1", "bool"),
    "audio_out": ("AudioOut1", "bool"),
    "hdcp": ("HDCPSet1", "bool"),
    "broadcast": ("Broadcast", "bool"),
    "audio_delay": ("AudioDelay", "int"),
    "pref_timing": ("PrefTimg", "int"),
    "telnet_timeout": ("IPTimeout", "int"),
}

#: key -> (name the unit uses in its feedback, read command, kind)
READ_SPECS: dict[str, tuple[str, str, str]] = {
    "volume": ("VOUT1", "VOUT1", "int"),
    "bass": ("BASS1", "BASS1", "int"),
    "treble": ("TREBLE1", "TREBLE1", "int"),
    "mute": ("VOUTMute1", "VOUTMute1 sta", "bool"),
    "audio_out": ("AudioOut1", "AudioOut1 sta", "bool"),
    "hdcp": ("HDCPSet1", "HDCPSet1 sta", "bool"),
    "broadcast": ("Broadcast", "Broadcast sta", "bool"),
}


class AtlonaCoordinator(DataUpdateCoordinator[UnitData]):
    """Keeps one unit's Telnet session, web session and state."""

    config_entry: AtlonaConfigEntry

    def __init__(self, hass: HomeAssistant, entry: AtlonaConfigEntry) -> None:
        """Set up the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} {entry.title}",
            config_entry=entry,
            update_interval=timedelta(
                seconds=entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)
            ),
        )
        self._http = async_get_clientsession(hass)
        self._telnet: TelnetSession | None = None
        self._web: WebSession | None = None
        self._host_in_use = str(entry.data[CONF_HOST])
        self._op_lock = asyncio.Lock()
        self._keepalive_task: asyncio.Task[None] | None = None
        self._reconnect_unsub: CALLBACK_TYPE | None = None
        self._reconnect_index = 0
        self._av_unsub: CALLBACK_TYPE | None = None
        self._delayed_unsubs: set[CALLBACK_TYPE] = set()
        self._av_published: AvInfo | None = None
        self._av_candidate: AvInfo | None = None
        self._av_count = 0
        self._av_loops = 0
        self._last_full = 0.0
        self._need_identity = True
        self._suspended = False
        self._closing = False
        # Set when the unit refuses the stored login; nothing reconnects until the
        # user signs in again (which reloads the entry with a fresh coordinator).
        self._auth_failed = False
        self.telnet_online = False
        self.updating_firmware = False

    # ------------------------------------------------------------ configuration

    @property
    def host(self) -> str:
        """Address the unit is reached on."""
        return str(self.config_entry.data[CONF_HOST])

    @property
    def telnet_port(self) -> int:
        """Telnet port."""
        return int(self.config_entry.data[CONF_TELNET_PORT])

    @property
    def web_port(self) -> int:
        """Web port."""
        return int(self.config_entry.data[CONF_WEB_PORT])

    @property
    def username(self) -> str:
        """User name on the unit."""
        return str(self.config_entry.data[CONF_USERNAME])

    @property
    def password(self) -> str:
        """Password on the unit."""
        return str(self.config_entry.data[CONF_PASSWORD])

    @property
    def stored_mac(self) -> str | None:
        """MAC address saved at setup, if the firmware reported one."""
        return self.config_entry.data.get(CONF_MAC)

    @property
    def http_session(self):
        """Shared HTTP client session."""
        return self._http

    @property
    def web(self) -> WebSession:
        """Return the web session for the current address."""
        if self._web is None:
            self._web = WebSession(
                self._http, self.host, self.web_port, self.username, self.password
            )
        return self._web

    @callback
    def entry_updated(self) -> None:
        """Apply changed options or a changed address without reloading the entry."""
        if self.host != self._host_in_use:
            self._host_in_use = self.host
            self._web = None
            self.hass.async_create_task(self._address_changed())
        seconds = self.config_entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)
        if self.update_interval != timedelta(seconds=seconds):
            self.update_interval = timedelta(seconds=seconds)
            # A refresh now re-arms the timer with the new interval.
            self.hass.async_create_task(self.async_refresh())

    async def _address_changed(self) -> None:
        async with self._op_lock:
            await self._drop_telnet()
        self._reconnect_index = 0
        self._need_identity = True
        self._schedule_reconnect()

    # ------------------------------------------------------------ connection

    def _new_telnet(self) -> TelnetSession:
        return TelnetSession(
            self.host,
            self.telnet_port,
            self.username,
            self.password,
            on_push=self._handle_push,
            on_close=self._session_closed,
        )

    async def _drop_telnet(self) -> None:
        session, self._telnet = self._telnet, None
        if self._keepalive_task is not None:
            self._keepalive_task.cancel()
            self._keepalive_task = None
        if session is not None:
            await session.close(notify=False)
        self._set_online(False)

    def _set_online(self, online: bool) -> None:
        if self.telnet_online != online:
            self.telnet_online = online
            self.async_update_listeners()

    @callback
    def _session_closed(self) -> None:
        """The Telnet session ended (the unit dropped it, or it went silent)."""
        if self._closing or self._suspended:
            return
        _LOGGER.debug("Telnet session to %s closed", self.host)
        self._set_online(False)
        self._schedule_reconnect()

    async def _ensure_telnet(self) -> None:
        """Make sure a verified Telnet session exists (caller holds the lock)."""
        if self._telnet is not None and self._telnet.connected:
            return
        await self._drop_telnet()
        session = self._new_telnet()
        await session.connect()
        self._telnet = session
        self._need_identity = True
        self._reconnect_index = 0
        self._keepalive_task = self.hass.async_create_background_task(
            self._keepalive(session), name="atlona_m2c_keepalive"
        )
        self._set_online(True)

    async def _keepalive(self, session: TelnetSession) -> None:
        """Keep the Telnet session from idling out (the unit's time-out is configurable)."""
        while session.connected:
            await asyncio.sleep(max(5.0, TELNET_KEEPALIVE_SECONDS / 4))
            if not session.connected:
                return
            if time.monotonic() - session.last_activity < TELNET_KEEPALIVE_SECONDS:
                continue
            if self._op_lock.locked():
                continue
            try:
                await session.request("Type", expect="m2c")
            except AtlonaError:
                return  # request() closes the session; the close callback reconnects

    # ------------------------------------------------------------ reconnecting

    @callback
    def _stop_retrying(self, err: AtlonaError) -> None:
        """The unit refused the stored login: stop every retry until the user signs in again."""
        if not self._auth_failed:
            self._auth_failed = True
            _LOGGER.warning(
                "%s refused the stored user name or password, so reconnecting has stopped. "
                "Sign in again from the Home Assistant notification (%s)",
                self.host,
                err,
            )
        if self._reconnect_unsub is not None:
            self._reconnect_unsub()
            self._reconnect_unsub = None

    @callback
    def _schedule_reconnect(self) -> None:
        if (
            self._reconnect_unsub is not None
            or self._closing
            or self._suspended
            or self._auth_failed
        ):
            return
        delay = RECONNECT_DELAYS[min(self._reconnect_index, len(RECONNECT_DELAYS) - 1)]
        self._reconnect_index += 1
        self._reconnect_unsub = async_call_later(self.hass, delay, self._reconnect_job)

    async def _reconnect_job(self, _now: datetime) -> None:
        self._reconnect_unsub = None
        if self._closing or self._suspended or self._auth_failed:
            return
        try:
            async with self._op_lock:
                data = replace(self.data) if self.data else UnitData()
                await self._ensure_telnet()
                await self._read_everything(data)
        except AtlonaAuthError as err:
            self._stop_retrying(err)
            self.config_entry.async_start_reauth(self.hass)
            return
        except (AtlonaError, UpdateFailed) as err:
            _LOGGER.debug("Reconnect to %s failed: %s", self.host, err)
            self._schedule_reconnect()
            return
        self.async_set_updated_data(data)

    # ------------------------------------------------------------ updating

    async def _async_update_data(self) -> UnitData:
        """Poll the unit."""
        if self._suspended:
            return self.data if self.data is not None else UnitData()
        try:
            async with self._op_lock:
                data = replace(self.data) if self.data else UnitData()
                await self._ensure_telnet()
                await self._poll(data)
        except AtlonaAuthError as err:
            self._stop_retrying(err)
            raise ConfigEntryAuthFailed(str(err)) from err
        except AtlonaBusyError as err:
            self._schedule_reconnect()
            raise UpdateFailed(
                "The unit says this user is already logged in on another Telnet session"
            ) from err
        except AtlonaError as err:
            self._set_online(False)
            self._schedule_reconnect()
            raise UpdateFailed(str(err)) from err
        return data

    async def _poll(self, data: UnitData) -> None:
        """One poll: audio delay and audio/video every time, the rest when due."""
        full = (
            self.data is None
            or self._need_identity
            or data.broadcast is not True
            or time.monotonic() - self._last_full > RESYNC_SECONDS
        )
        if full:
            await self._read_everything(data)
            return
        await self._read_audio_delay(data)
        await self._read_av(data)

    async def _read_everything(self, data: UnitData) -> None:
        """Read every value from the unit (caller holds the lock)."""
        if self._need_identity:
            await self._read_identity(data)
        for key in READ_SPECS:
            await self._read_setting(data, key)
        await self._read_audio_delay(data)
        try:
            cfg = parse_ipcfg(await self._telnet_request("IPCFG", multiline=True))
            data.ip = cfg.ip or data.ip
            data.netmask = cfg.netmask or data.netmask
            data.gateway = cfg.gateway or data.gateway
        except AtlonaCommandError:
            pass
        await self._read_web_settings(data)
        await self._read_av(data)
        self._last_full = time.monotonic()

    async def _telnet_request(
        self, command: str, *, expect: str | None = None, multiline: bool = False
    ) -> list[str]:
        if self._telnet is None:
            raise AtlonaConnectionError("Not connected")
        return await self._telnet.request(command, expect=expect, multiline=multiline)

    async def _read_identity(self, data: UnitData) -> None:
        try:
            status = parse_system_status(
                await self._telnet_request("System sta", multiline=True)
            )
        except AtlonaCommandError:
            status = None  # firmware before 1.1.41 has no System sta
        if status is not None:
            data.model = status.model or data.model
            data.mac = status.mac or data.mac
            data.address_type = status.address_type or data.address_type
            data.hostname = status.hostname or data.hostname
            data.ip = status.ip or data.ip
            data.firmware = status.firmware or data.firmware
        self._need_identity = False

    async def _read_setting(self, data: UnitData, key: str) -> None:
        """Read one Telnet setting; a refusal leaves the old value in place."""
        name, command, kind = READ_SPECS[key]
        try:
            lines = await self._telnet_request(command, expect=name)
        except AtlonaCommandError:
            _LOGGER.debug("The unit refused %s", command)
            return
        token = value_for(lines, name)
        parsed = parse_bool(token) if kind == "bool" else parse_int(token)
        if parsed is not None:
            setattr(data, key, parsed)

    async def _read_audio_delay(self, data: UnitData) -> None:
        for command in ("AudioDelay sta", "AudioDelay"):
            try:
                lines = await self._telnet_request(command, expect="AudioDelay")
            except AtlonaCommandError:
                continue
            value = parse_int(value_for(lines, "AudioDelay"))
            if value is not None:
                data.audio_delay = value
                return

    async def _read_web_settings(self, data: UnitData) -> None:
        """Prefer Timing, Telnet time-out and host name (web pages only)."""
        try:
            avs = await self.web.read("avs")
            sys_page = await self.web.read("sys")
        except AtlonaAuthError as err:
            data.web_ok = False
            _LOGGER.warning("The unit refused the web login: %s", err)
            return
        except AtlonaError as err:
            data.web_ok = False
            _LOGGER.debug("Web settings not read: %s", err)
            return
        data.pref_timing = parse_int(str(avs["PrefTimg"])) if "PrefTimg" in avs else None
        data.hdmi_out_available = bool(parse_int(str(avs.get("HDMIOUT", 0))))
        pcm2 = avs.get("HDMIPCM2")
        data.hdmi_pcm2_available = True if pcm2 is None else bool(parse_int(str(pcm2)))
        if "ttimeout" in sys_page:
            data.telnet_timeout = parse_int(str(sys_page["ttimeout"]))
        if "broad" in sys_page and data.broadcast is None:
            data.broadcast = parse_bool(str(sys_page["broad"]))
        host_name = sys_page.get("hostname")
        if host_name:
            data.hostname = str(host_name).strip()

    # ------------------------------------------------------------ audio / video

    async def _read_av(self, data: UnitData) -> None:
        """Read the Info page and accept changes only once they have settled."""
        try:
            payload = await self.web.read("info")
        except AtlonaError as err:
            data.web_ok = False
            _LOGGER.debug("Info page not read: %s", err)
            return
        data.web_ok = True
        device, av = parse_info(payload)
        data.model = device.model or data.model
        data.firmware = device.firmware or data.firmware
        data.boot = device.boot or data.boot
        self._apply_av(data, av)

    def _apply_av(self, data: UnitData, av: AvInfo) -> None:
        if self._av_published is None:
            self._av_published = av
            data.av = av
            return
        if av == self._av_published:
            self._av_candidate = None
            self._av_count = 0
            self._cancel_av_timer()
            data.av = self._av_published
            return
        if av == self._av_candidate:
            self._av_count += 1
        else:
            self._av_candidate = av
            self._av_count = 1
        needed = AV_SETTLE_READS if av.signal else AV_NO_SIGNAL_READS
        if self._av_count >= needed or self._av_loops >= AV_SETTLE_MAX_LOOPS:
            self._av_published = av
            self._av_candidate = None
            self._av_count = 0
            self._av_loops = 0
            self._cancel_av_timer()
            data.av = av
            return
        data.av = self._av_published
        self._av_loops += 1
        self._schedule_av_check()

    def _cancel_av_timer(self) -> None:
        if self._av_unsub is not None:
            self._av_unsub()
            self._av_unsub = None

    def _schedule_av_check(self) -> None:
        self._cancel_av_timer()
        self._av_unsub = async_call_later(self.hass, AV_SETTLE_SECONDS, self._av_check)

    async def _av_check(self, _now: datetime) -> None:
        """Read the Info page again to see whether a change has settled."""
        self._av_unsub = None
        if self._closing or self._suspended or not self.data:
            return
        async with self._op_lock:
            data = replace(self.data)
            await self._read_av(data)
        self.async_set_updated_data(data)

    # ------------------------------------------------------------ announcements

    @callback
    def _handle_push(self, name: str, value: str) -> None:
        """Apply an announcement from the unit."""
        spec = _PUSH_FIELDS.get(name)
        if spec is None or self.data is None:
            return
        attr, kind = spec
        parsed = parse_bool(value) if kind == "bool" else parse_int(value)
        if parsed is None or getattr(self.data, attr) == parsed:
            return
        data = replace(self.data)
        setattr(data, attr, parsed)
        if name == "PrefTimg":
            self.hass.async_create_task(self._web_reread())
        self.async_set_updated_data(data)

    # ------------------------------------------------------------ writing

    async def async_write(self, key: str, value: int | bool) -> None:
        """Write one setting by Telnet and read it back."""
        command, kind = WRITABLE[key]
        text = ("on" if value else "off") if kind == "bool" else str(int(value))
        try:
            async with self._op_lock:
                await self._ensure_telnet()
                await self._telnet_request(f"{command} {text}", expect=command)
                data = replace(self.data) if self.data else UnitData()
                await self._read_back(data, key)
        except AtlonaCommandError as err:
            raise HomeAssistantError(f"The unit refused {command} {text}") from err
        except AtlonaAuthError as err:
            self._stop_retrying(err)
            self.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError("The unit refused the login") from err
        except AtlonaError as err:
            raise HomeAssistantError(f"The unit did not accept {command}: {err}") from err
        self.async_set_updated_data(data)
        if key == "pref_timing":
            # Changing the timing can make the source renegotiate; nothing announces that.
            self._delay_call(AV_SETTLE_SECONDS, self._web_reread)

    async def _read_back(self, data: UnitData, key: str) -> None:
        if key == "audio_delay":
            await self._read_audio_delay(data)
        elif key in ("pref_timing", "telnet_timeout"):
            await self._read_web_settings(data)
        else:
            await self._read_setting(data, key)

    async def _web_reread(self, _now: datetime | None = None) -> None:
        """Re-read the web pages (Prefer Timing and audio/video)."""
        if self._closing or self._suspended or not self.data:
            return
        async with self._op_lock:
            data = replace(self.data)
            await self._read_web_settings(data)
            await self._read_av(data)
        self.async_set_updated_data(data)

    # ------------------------------------------------------------ refresh requests

    async def async_refresh_now(self) -> None:
        """Read everything straight away (the Refresh button)."""
        self._last_full = 0.0
        await self.async_refresh()

    @callback
    def async_refresh_after(self, delay: float) -> None:
        """Refresh after ``delay`` seconds (the refresh action)."""
        if delay <= 0:
            self.hass.async_create_task(self.async_refresh_now())
            return
        self._delay_call(delay, self._delayed_refresh)

    async def _delayed_refresh(self, _now: datetime | None = None) -> None:
        await self.async_refresh_now()

    def _delay_call(self, delay: float, job: Callable[..., object]) -> None:
        holder: list[CALLBACK_TYPE] = []

        async def run(now: datetime) -> None:
            if holder:
                self._delayed_unsubs.discard(holder[0])
            result = job(now)
            if asyncio.iscoroutine(result):
                await result

        unsub = async_call_later(self.hass, delay, run)
        holder.append(unsub)
        self._delayed_unsubs.add(unsub)

    # ------------------------------------------------------------ pausing

    @asynccontextmanager
    async def paused(self) -> AsyncIterator[None]:
        """Stop talking to the unit (and drop the Telnet session) for a while.

        The unit allows one Telnet session per user, so anything that needs to log
        in as the same user (firmware update, network change, checking an
        address) must first make room.
        """
        self._suspended = True
        if self._reconnect_unsub is not None:
            self._reconnect_unsub()
            self._reconnect_unsub = None
        try:
            async with self._op_lock:
                await self._drop_telnet()
            yield
        finally:
            self._suspended = False
            self._reconnect_index = 0
            self._need_identity = True
            self._schedule_reconnect()

    # ------------------------------------------------------------ tidying up

    async def async_shutdown(self) -> None:
        """Close everything (the entry is unloading)."""
        self._closing = True
        await super().async_shutdown()
        self._cancel_av_timer()
        if self._reconnect_unsub is not None:
            self._reconnect_unsub()
            self._reconnect_unsub = None
        for unsub in list(self._delayed_unsubs):
            unsub()
        self._delayed_unsubs.clear()
        await self._drop_telnet()
