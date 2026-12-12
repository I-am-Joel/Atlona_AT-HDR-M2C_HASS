"""Telnet and web protocol layer for the Atlona AT-HDR-M2C.

Nothing in this module imports Home Assistant, so it can be tested on its own.

What is known about the unit (all proven on a real unit, firmware 1.1.22 and 1.1.44):

* Telnet: commands end with CR, are case sensitive, feedback ends with CR LF.
  One Telnet session per user (a second session of the same user is refused).
  With Broadcast on, the unit pushes "<Name> <value>" lines to every OTHER
  logged-in session for settings changed elsewhere.
* Web: JSON through ``aj.html``. Audio and video information exists only there,
  as do Prefer Timing, the Telnet time-out and the host name.
* Firmware goes to ``action.html`` as multipart field ``f``; ``a=check_up``
  reports progress.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import aiohttp

from .const import (
    FW_STATUS_DONE,
    FW_STATUS_FAILED,
    FW_STATUS_REJECTED,
    MAC_RE,
    TELNET_COMMAND_TIMEOUT,
    TELNET_CONNECT_TIMEOUT,
    WEB_TIMEOUT,
    WEB_UPLOAD_TIMEOUT,
)

_LOGGER = logging.getLogger(__name__)


class AtlonaError(Exception):
    """Base class for errors from the unit."""


class AtlonaConnectionError(AtlonaError):
    """The unit could not be reached."""


class AtlonaAuthError(AtlonaError):
    """The unit refused the user name or password."""


class AtlonaBusyError(AtlonaError):
    """The unit says this user is already logged in."""


class AtlonaTimeoutError(AtlonaError):
    """The unit stopped answering."""


class AtlonaCommandError(AtlonaError):
    """The unit refused a command."""


class AtlonaProtocolError(AtlonaError):
    """The unit sent something that cannot be understood."""


class AtlonaWebConnectionError(AtlonaConnectionError):
    """The unit's web page could not be reached."""


class AtlonaWebAuthError(AtlonaAuthError):
    """The unit's web page refused the user name or password."""


# ---------------------------------------------------------------- parsing helpers

IAC = 255
_IAC_OPTION_VERBS = (251, 252, 253, 254)
_FAILURE_WORDS = ("fail", "error", "invalid", "not support", "unknown command")

#: Settings the unit announces, written the way the unit spells them.
PUSH_NAMES = {
    name.lower(): name
    for name in (
        "VOUT1",
        "BASS1",
        "TREBLE1",
        "VOUTMute1",
        "AudioOut1",
        "HDCPSet1",
        "PrefTimg",
        "IPTimeout",
        "IPLogin",
        "Broadcast",
    )
}


def strip_telnet_negotiation(data: bytes, carry: bytes = b"") -> tuple[bytes, bytes]:
    """Remove Telnet option negotiation bytes.

    Returns the clean bytes and any incomplete sequence to prepend to the next
    chunk.
    """
    data = carry + data
    out = bytearray()
    i = 0
    n = len(data)
    while i < n:
        byte = data[i]
        if byte != IAC:
            out.append(byte)
            i += 1
            continue
        if i + 1 >= n:
            return bytes(out), data[i:]
        cmd = data[i + 1]
        if cmd in _IAC_OPTION_VERBS:
            if i + 2 >= n:
                return bytes(out), data[i:]
            i += 3
        elif cmd == 250:  # sub-negotiation, ends with IAC SE
            end = data.find(bytes([IAC, 240]), i + 2)
            if end == -1:
                return bytes(out), data[i:]
            i = end + 2
        elif cmd == IAC:
            out.append(IAC)
            i += 2
        else:
            i += 2
    return bytes(out), b""


def is_failure(line: str) -> bool:
    """Return True when a feedback line says the command failed."""
    low = line.lower()
    return any(word in low for word in _FAILURE_WORDS)


def parse_push(line: str) -> tuple[str, str] | None:
    """Parse an announcement such as ``BASS1 -1`` or ``Broadcast on``."""
    parts = line.strip().split(None, 1)
    if len(parts) != 2:
        return None
    name = PUSH_NAMES.get(parts[0].lower())
    if name is None:
        return None
    return name, parts[1].strip()


def parse_bool(token: str | None) -> bool | None:
    """Understand the on/off spellings used by Telnet (words) and web (numbers)."""
    if token is None:
        return None
    low = token.strip().lower()
    if low in ("on", "1", "true", "yes"):
        return True
    if low in ("off", "0", "false", "no"):
        return False
    return None


def parse_int(token: str | None) -> int | None:
    """Return the first integer found in a token such as ``0(ms)`` or ``-12``."""
    if token is None:
        return None
    match = re.search(r"-?\d+", token)
    return int(match.group(0)) if match else None


def value_for(lines: list[str], name: str) -> str | None:
    """Return the value that follows ``name`` on the first line that starts with it."""
    low_name = name.lower()
    for line in lines:
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[0].lower() == low_name:
            return parts[1].strip()
    return None


def normalise_mac(text: str | None) -> str | None:
    """Return a MAC address as lower-case aa:bb:cc:dd:ee:ff, or None."""
    if not text:
        return None
    digits = re.sub(r"[^0-9a-fA-F]", "", text)
    if len(digits) != 12:
        return None
    mac = ":".join(digits[i : i + 2] for i in range(0, 12, 2)).lower()
    return mac if MAC_RE.match(mac) else None


@dataclass
class SystemStatus:
    """Content of ``System sta`` (firmware 1.1.41 and later)."""

    model: str | None = None
    mac: str | None = None
    address_type: str | None = None
    ip: str | None = None
    netmask: str | None = None
    gateway: str | None = None
    telnet_port: int | None = None
    http_port: int | None = None
    firmware: str | None = None
    hostname: str | None = None


def parse_system_status(lines: list[str]) -> SystemStatus:
    """Parse the ``Key: value`` lines of ``System sta``."""
    status = SystemStatus()
    for raw in lines:
        if ":" not in raw:
            continue
        key, _, value = raw.partition(":")
        # The uptime line holds colons itself: only the first one splits.
        key = key.strip().lower()
        value = value.strip()
        if key.startswith("model"):
            status.model = value
        elif key.startswith("mac"):
            status.mac = normalise_mac(value)
        elif key.startswith("address type"):
            status.address_type = value
        elif key.startswith("ip addr"):
            status.ip = value
        elif key.startswith("netmask"):
            status.netmask = value
        elif key.startswith("gateway"):
            status.gateway = value
        elif key.startswith("telnet port"):
            status.telnet_port = parse_int(value)
        elif key.startswith(("http port", "web port")):
            status.http_port = parse_int(value)
        elif key.startswith("firmware"):
            status.firmware = value
        elif key.startswith(("hostname", "host name")):
            status.hostname = value or None
    return status


@dataclass
class IpConfig:
    """Content of ``IPCFG``."""

    ip: str | None = None
    netmask: str | None = None
    gateway: str | None = None
    telnet_port: int | None = None
    http_port: int | None = None


def parse_ipcfg(lines: list[str]) -> IpConfig:
    """Parse ``IPCFG`` (``IP Addr: x`` on this unit, ``IP Addr x`` in the API guide)."""
    cfg = IpConfig()
    for line in lines:
        m = re.search(r"IP\s+Addr:?\s+([0-9.]+)", line, re.IGNORECASE)
        if m:
            cfg.ip = m.group(1)
        m = re.search(r"Netmask:?\s+([0-9.]+)", line, re.IGNORECASE)
        if m:
            cfg.netmask = m.group(1)
        m = re.search(r"Gateway:?\s+([0-9.]+)", line, re.IGNORECASE)
        if m:
            cfg.gateway = m.group(1)
        m = re.search(r"(?:Telnet|IP)\s+Port:?\s+(\d+)", line, re.IGNORECASE)
        if m:
            cfg.telnet_port = int(m.group(1))
        m = re.search(r"Http\s+Port:?\s+(\d+)", line, re.IGNORECASE)
        if m:
            cfg.http_port = int(m.group(1))
    return cfg


def _clean(text: Any) -> str | None:
    """Tidy one field from the Info page: blank and ``--`` become None."""
    if text is None:
        return None
    value = str(text).strip()
    if not value or set(value) <= {"-", " "}:
        return None
    return value


def _pad(values: Any, size: int) -> list[Any]:
    items = list(values) if isinstance(values, list | tuple) else []
    return (items + [None] * size)[:size]


@dataclass(frozen=True)
class AvInfo:
    """Audio and video information from the unit's Info page."""

    signal: bool
    video_type: str | None = None
    video_format: str | None = None
    aspect: str | None = None
    colour_space: str | None = None
    colour_depth: str | None = None
    audio_format: str | None = None
    sample_rate_khz: float | None = None
    channels: str | None = None


def parse_sample_rate(text: str | None) -> float | None:
    """Turn ``48 kHz`` or ``44.1KHz`` into kilohertz."""
    if not text:
        return None
    m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(k?)hz", text, re.IGNORECASE)
    if not m:
        return None
    value = float(m.group(1))
    return value if m.group(2) else value / 1000


@dataclass(frozen=True)
class UploadReply:
    """What the unit answered to a firmware upload (the unit answers ``1`` when it accepts)."""

    status: int
    body: str

    @property
    def accepted(self) -> bool:
        """True when the unit accepted the file."""
        return self.status == 200 and self.body == "1"

    def describe(self) -> str:
        """A short, safe description of the reply for messages and the log."""
        shown = "".join(ch if ch.isprintable() else "?" for ch in self.body[:40])
        return f"HTTP {self.status}, reply {shown!r}" if shown else f"HTTP {self.status}, empty reply"


@dataclass(frozen=True)
class DeviceInfo:
    """Static facts from the Info page."""

    model: str | None
    firmware: str | None
    boot: str | None
    uptime: str | None

    @property
    def uptime_seconds(self) -> int | None:
        """Time since the unit started, in seconds (the page shows days-hours:minutes:seconds)."""
        return parse_uptime(self.uptime)


_UPTIME_RE = re.compile(r"^\s*(\d+)-(\d+):(\d+):(\d+)\s*$")


def parse_uptime(text: str | None) -> int | None:
    """Turn ``0-1:0:35`` (days-hours:minutes:seconds) into seconds; None if unreadable."""
    match = _UPTIME_RE.match(text or "")
    if not match:
        return None
    days, hours, minutes, seconds = (int(part) for part in match.groups())
    return ((days * 24 + hours) * 60 + minutes) * 60 + seconds


def parse_info(payload: dict[str, Any]) -> tuple[DeviceInfo, AvInfo]:
    """Split a ``a=info`` reply into device facts and audio/video information."""
    model, firmware, boot, uptime = _pad(payload.get("info_val1"), 4)
    video_type, video_format, aspect, colour_space, colour_depth = _pad(
        payload.get("info_val2"), 5
    )
    audio_format, rate, channels = _pad(payload.get("info_val3"), 3)

    blob = f"{video_type or ''} {video_format or ''}".lower()
    signal = "no signal" not in blob and _clean(video_format) is not None

    device = DeviceInfo(
        model=_clean(model),
        firmware=_clean(firmware),
        boot=_clean(boot),
        uptime=_clean(uptime),
    )
    if not signal:
        # The unit keeps showing the previous audio format with no signal.
        return device, AvInfo(signal=False, video_type=_clean(video_type))
    return device, AvInfo(
        signal=True,
        video_type=_clean(video_type),
        video_format=_clean(video_format),
        aspect=_clean(aspect),
        colour_space=_clean(colour_space),
        colour_depth=_clean(colour_depth),
        audio_format=_clean(audio_format),
        sample_rate_khz=parse_sample_rate(_clean(rate)),
        channels=_clean(channels),
    )


# ---------------------------------------------------------------- Telnet


class _Pending:
    """One command waiting for its feedback."""

    def __init__(self, command: str, expect: str | None, multiline: bool) -> None:
        self.command = command
        self.expect = (expect or command.split(maxsplit=1)[0]).lower()
        self.multiline = multiline
        self.lines: list[str] = []
        self.failed = False
        self.activity = asyncio.Event()

    def offer(self, line: str) -> bool:
        """Take a line if it belongs to this command."""
        if is_failure(line):
            self.lines.append(line)
            self.failed = True
            self.activity.set()
            return True
        if self.multiline:
            self.lines.append(line)
            self.activity.set()
            return True
        if self.expect in line.lower():
            self.lines.append(line)
            self.activity.set()
            return True
        return False


class TelnetSession:
    """One logged-in Telnet session to a unit."""

    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        password: str,
        *,
        on_push: Callable[[str, str], None] | None = None,
        on_close: Callable[[], None] | None = None,
    ) -> None:
        """Create a session (nothing is opened until connect())."""
        self._host = host
        self._port = port
        self._username = username
        self._password = password
        self._on_push = on_push
        self._on_close = on_close
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._task: asyncio.Task[None] | None = None
        self._pending: _Pending | None = None
        self._lock = asyncio.Lock()
        self._closed = True
        self._carry = b""
        self.last_activity = 0.0

    @property
    def connected(self) -> bool:
        """Return True while the session is open."""
        return not self._closed

    # ------------------------------------------------------------ connect

    async def _read_until(self, needles: tuple[str, ...], timeout: float) -> str:
        """Read text until one of ``needles`` appears, the unit closes, or time runs out."""
        assert self._reader is not None
        text = ""
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while True:
            remaining = end - loop.time()
            if remaining <= 0:
                return text
            try:
                data = await asyncio.wait_for(self._reader.read(4096), remaining)
            except TimeoutError:
                return text
            if not data:
                raise AtlonaConnectionError("The unit closed the connection")
            clean, self._carry = strip_telnet_negotiation(data, self._carry)
            text += clean.decode("latin-1")
            low = text.lower()
            if any(needle in low for needle in needles):
                return text

    def _send(self, text: str) -> None:
        assert self._writer is not None
        self._writer.write(text.encode("latin-1") + b"\r")

    async def connect(self) -> None:
        """Open the connection, log in and prove that commands are answered."""
        if not self._closed:
            await self.close()
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self._host, self._port), TELNET_CONNECT_TIMEOUT
            )
        except (OSError, TimeoutError) as err:
            raise AtlonaConnectionError("Could not open the Telnet connection") from err
        self._closed = False
        self._carry = b""
        try:
            await self._login()
        except BaseException:
            await self.close(notify=False)
            raise
        self.last_activity = time.monotonic()
        self._task = asyncio.create_task(self._read_loop(), name="atlona_m2c_telnet")

    async def _login(self) -> None:
        try:
            greeting = await self._read_until(("username", "login", "password"), 3.0)
            low = greeting.lower()
            if "username" in low or "login" in low:
                self._send(self._username)
                after = await self._read_until(("password", "already", "fail"), 4.0)
                low = after.lower()
                if "already" in low:
                    raise AtlonaBusyError("This user is already logged in on the unit")
                if "password" in low:
                    self._send(self._password)
                    result = await self._read_until(("welcome", "fail", "try again"), 5.0)
                    low = result.lower()
                    if "fail" in low or "try again" in low:
                        raise AtlonaAuthError("The unit refused the user name or password")
            elif "password" in low:
                self._send(self._password)
                result = await self._read_until(("welcome", "fail", "try again"), 5.0)
                if "fail" in result.lower() or "try again" in result.lower():
                    raise AtlonaAuthError("The unit refused the password")
            # Prove that commands are answered: the unit once accepted a login
            # and then answered nothing until it was power cycled.
            await asyncio.sleep(0.05)
            self._send("Type")
            reply = await self._read_until(("m2c",), TELNET_COMMAND_TIMEOUT)
            if "m2c" not in reply.lower():
                raise AtlonaTimeoutError(
                    "The unit accepted the login but did not answer commands"
                )
        except OSError as err:
            raise AtlonaConnectionError("The Telnet connection failed") from err

    # ------------------------------------------------------------ reading

    async def _read_loop(self) -> None:
        assert self._reader is not None
        buf = ""
        try:
            while True:
                data = await self._reader.read(4096)
                if not data:
                    break
                clean, self._carry = strip_telnet_negotiation(data, self._carry)
                buf += clean.decode("latin-1")
                while True:
                    m = re.search(r"\r\n|\r|\n", buf)
                    if m is None:
                        break
                    line = buf[: m.start()].strip()
                    buf = buf[m.end() :]
                    if line:
                        self.last_activity = time.monotonic()
                        self._handle_line(line)
        except (OSError, asyncio.CancelledError):
            pass
        finally:
            was_open = not self._closed
            self._closed = True
            if self._pending is not None:
                self._pending.activity.set()
            if was_open and self._on_close is not None:
                self._on_close()

    def _handle_line(self, line: str) -> None:
        pending = self._pending
        if pending is not None and pending.offer(line):
            return
        push = parse_push(line)
        if push is not None and self._on_push is not None:
            self._on_push(*push)
        else:
            _LOGGER.debug("Unrecognised line from unit: %s", line)

    # ------------------------------------------------------------ commands

    async def request(
        self,
        command: str,
        *,
        expect: str | None = None,
        multiline: bool = False,
        timeout: float = TELNET_COMMAND_TIMEOUT,
    ) -> list[str]:
        """Send a command and return the feedback lines.

        Raises AtlonaTimeoutError when the unit stays silent (the session is then
        closed, because a silent session cannot be trusted) and AtlonaCommandError
        when the unit says the command failed.
        """
        async with self._lock:
            if self._closed or self._writer is None:
                raise AtlonaConnectionError("Not connected")
            pending = _Pending(command, expect, multiline)
            self._pending = pending
            try:
                self._send(command)
                try:
                    await asyncio.wait_for(pending.activity.wait(), timeout)
                except TimeoutError as err:
                    await self.close()
                    raise AtlonaTimeoutError(f"No answer to {command.split(maxsplit=1)[0]}") from err
                if self._closed and not pending.lines:
                    raise AtlonaConnectionError("The unit closed the connection")
                if multiline and not pending.failed:
                    # Collect lines until the unit has been quiet for a moment.
                    while True:
                        pending.activity.clear()
                        try:
                            await asyncio.wait_for(pending.activity.wait(), 0.4)
                        except TimeoutError:
                            break
                        if self._closed:
                            break
            except OSError as err:
                await self.close()
                raise AtlonaConnectionError("The Telnet connection failed") from err
            finally:
                self._pending = None
            if pending.failed:
                raise AtlonaCommandError(pending.lines[-1] if pending.lines else command)
            return pending.lines

    async def send_expecting_drop(self, command: str, wait: float = 3.0) -> None:
        """Send a command that makes the unit close its Telnet sessions.

        Network commands (IPPort, IPDHCP, IPStatic) always do that, even with the
        same value. Whatever the unit says first is ignored.
        """
        async with self._lock:
            if self._closed or self._writer is None:
                raise AtlonaConnectionError("Not connected")
            self._send(command)
            try:
                await self._writer.drain()
            except OSError:
                pass
        loop = asyncio.get_running_loop()
        end = loop.time() + wait
        while not self._closed and loop.time() < end:
            await asyncio.sleep(0.05)
        await self.close()

    async def close(self, *, notify: bool = True) -> None:
        """Close the session."""
        was_open = not self._closed
        self._closed = True
        task, self._task = self._task, None
        writer, self._writer = self._writer, None
        if writer is not None:
            try:
                writer.close()
            except OSError:
                pass
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if self._pending is not None:
            self._pending.activity.set()
        if was_open and notify and self._on_close is not None:
            self._on_close()


# ---------------------------------------------------------------- Web


class WebSession:
    """The unit's web interface (JSON through aj.html)."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        port: int,
        username: str,
        password: str,
    ) -> None:
        """Create a web session helper."""
        self._session = session
        self._host = host
        self._port = port
        self._username = username
        self._password = password
        self._lock = asyncio.Lock()

    @property
    def _base(self) -> str:
        return f"http://{self._host}:{self._port}"

    async def _get(self, params: dict[str, str]) -> dict[str, Any]:
        params = {**params, "_": str(int(time.time() * 1000))}
        try:
            async with self._session.get(
                f"{self._base}/aj.html",
                params=params,
                timeout=aiohttp.ClientTimeout(total=WEB_TIMEOUT),
            ) as resp:
                if resp.status != 200:
                    raise AtlonaProtocolError(f"The web page answered HTTP {resp.status}")
                # A unit can send a byte that is not valid UTF-8 (seen on the Info page),
                # so decode leniently instead of letting the whole read fail.
                text = (await resp.read()).decode("utf-8", errors="replace")
        except (aiohttp.ClientError, TimeoutError, OSError):
            # The error text is deliberately not passed on: it can hold the URL,
            # and the URL of a login request holds the password.
            raise AtlonaWebConnectionError("The web page could not be reached") from None
        text = text.strip()
        if not text:
            return {}
        try:
            data = json.loads(text)
        except ValueError as err:
            raise AtlonaProtocolError("The web page sent something unreadable") from err
        return data if isinstance(data, dict) else {}

    async def login(self) -> None:
        """Log in as the configured user."""
        data = await self._get(
            {
                "a": "command",
                "cmd": "check_login",
                "p1": self._username,
                "p2": self._password,
                "p3": "",
                "p4": "",
            }
        )
        if not data.get("login_ur"):
            raise AtlonaWebAuthError("The unit refused the web login")

    async def logout(self) -> None:
        """Log out (best effort)."""
        try:
            await self._get({"a": "command", "cmd": "check_logout"})
        except AtlonaError:
            pass

    async def read(self, page: str) -> dict[str, Any]:
        """Read a page, logging in first if the unit says we are logged out."""
        async with self._lock:
            data = await self._get({"a": page})
            if data.get("login_ur") == 0 or not data:
                await self.login()
                data = await self._get({"a": page})
            if data.get("login_ur") == 0:
                raise AtlonaWebAuthError("The unit logged the web session out")
            return data

    async def command(self, cmd: str, p1: str = "") -> None:
        """Send a web command (only used for REBOOT; settings go by Telnet)."""
        async with self._lock:
            data = await self._get({"a": "command", "cmd": cmd, "p1": p1})
            if data.get("login_ur") == 0:
                await self.login()
                await self._get({"a": "command", "cmd": cmd, "p1": p1})

    async def upload_firmware(self, filename: str, content: bytes) -> UploadReply:
        """Send a firmware file and return what the unit answered.

        The body is built by hand, byte for byte like the unit's own page and ``curl``
        send it: ``Content-Disposition`` first, then ``Content-Type``. The usual
        helper puts them the other way round, and the unit's firmware update was
        seen to answer ``2`` and do nothing when sent that form.
        """
        boundary = "----------------------------" + secrets.token_hex(12)
        safe_name = re.sub(r'[^A-Za-z0-9._-]', "_", filename) or "firmware.bin"
        head = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="f"; filename="{safe_name}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode("ascii")
        tail = f"\r\n--{boundary}--\r\n".encode("ascii")
        async with self._lock:
            try:
                async with self._session.post(
                    f"{self._base}/action.html",
                    data=head + content + tail,
                    headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                    timeout=aiohttp.ClientTimeout(total=WEB_UPLOAD_TIMEOUT),
                ) as resp:
                    body = (await resp.read()).decode("utf-8", errors="replace").strip()
                    return UploadReply(resp.status, body[:80])
            except (aiohttp.ClientError, TimeoutError, OSError) as err:
                raise AtlonaWebConnectionError("The firmware upload failed") from err

    async def firmware_status(self) -> int | None:
        """Return the update status code (``up_st`` from a=check_up), or None."""
        data = await self.read("check_up")
        return parse_int(str(data["up_st"])) if "up_st" in data else None


def classify_firmware_status(code: int | None) -> str:
    """Return ``done``, ``rejected``, ``failed`` or ``working`` for a check_up code."""
    if code in FW_STATUS_DONE:
        return "done"
    if code in FW_STATUS_REJECTED:
        return "rejected"
    if code in FW_STATUS_FAILED:
        return "failed"
    return "working"
