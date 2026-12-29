"""A simulated AT-HDR-M2C for the tests (Telnet and web), built from what the real unit did.

It listens on 127.0.0.1 and 127.0.0.2 so that a change of IP address can be simulated:
a connection that arrives on an address the unit does not currently have is closed at once.
"""

from __future__ import annotations

import asyncio
import json
import re
import socket
import time
from typing import Any

from aiohttp import web

PUSH_NAMES = ("VOUT1", "BASS1", "TREBLE1", "VOUTMute1", "AudioOut1", "HDCPSet1", "PrefTimg", "IPTimeout")


def free_port() -> int:
    """Return a TCP port that is free on 127.0.0.1."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class MockUnit:
    """One simulated unit."""

    def __init__(
        self,
        *,
        mac: str = "B8:98:B0:00:99:AD",
        firmware: str = "1.1.44",
        system_sta: bool = True,
        users: dict[str, str] | None = None,
        address: str = "127.0.0.1",
    ) -> None:
        """Create the unit."""
        self.mac = mac
        self.firmware = firmware
        self.firmware_after = "1.1.44"
        self.system_sta = system_sta
        self.users = users or {"hass": "secret"}
        self.address = address
        self.hostname = "ATHDRM2C-0099AX"
        self.telnet_port = free_port()
        self.web_port = free_port()
        self.dhcp = False
        self.netmask = "255.255.0.0"
        self.gateway = "192.168.0.1"
        self.state: dict[str, Any] = {
            "VOUT1": -20,
            "BASS1": 0,
            "TREBLE1": 0,
            "VOUTMute1": False,
            "AudioOut1": True,
            "HDCPSet1": True,
            "Broadcast": True,
            "AudioDelay": 0,
            "PrefTimg": 1,
            "IPTimeout": 120,
        }
        self.hdmi_out = 0
        self.hdmi_pcm2 = 1
        self.info_val2: list[str] = ["HDMI", "1920x1080p@60", "16:9", "RGB", "8bit"]
        self.info_val3: list[str] = ["DTS-HD", "48 kHz", "multi-channel"]
        self.sessions: dict[str, asyncio.StreamWriter] = {}
        self.web_logged: set[str] = set()
        self.log: list[str] = []
        self.silent = False  # accept login, then answer nothing
        self.refused_logins = 0  # Telnet logins refused for a wrong password
        self.refuse: set[str] = set()  # commands that get "Command FAILED"
        self.fw_status_sequence: list[int] = [1, 65]
        self.fw_uploads: list[int] = []
        self.fw_raw_heads: list[bytes] = []
        self.fw_reply = "1"
        self.fw_http_status = 200
        self.reboot_ignored = False  # REBOOT is accepted but nothing restarts
        self.bad_bytes = False  # send a byte that is not valid UTF-8 on the Info page
        self.boot_offset = 605  # seconds the unit had already been running at start
        self._booted = time.monotonic()
        self.down_until = 0.0
        self._servers: list[asyncio.AbstractServer] = []
        self._runners: list[web.AppRunner] = []
        self.web_requests = 0
        self.static_mode = "apply"  # "apply", "ignore" (keeps its address) or "dark" (vanishes)

    # ------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        """Start the Telnet and web servers."""
        hosts = ["127.0.0.1", "127.0.0.2"]
        for host in hosts:
            try:
                server = await asyncio.start_server(self._telnet, host, self.telnet_port)
            except OSError:
                continue  # 127.0.0.2 may be unavailable; only the network test needs it
            self._servers.append(server)
        app = web.Application()
        app.router.add_get("/aj.html", self._aj)
        app.router.add_post("/action.html", self._action)
        runner = web.AppRunner(app)
        await runner.setup()
        self._runners.append(runner)
        for host in hosts:
            try:
                await web.TCPSite(runner, host, self.web_port).start()
            except OSError:
                continue

    async def stop(self) -> None:
        """Stop the servers and drop every session."""
        await self.drop_sessions()
        for server in self._servers:
            server.close()
        for runner in self._runners:
            await runner.cleanup()

    async def drop_sessions(self) -> None:
        """Close every Telnet session (as the unit does for network writes)."""
        for writer in list(self.sessions.values()):
            try:
                writer.close()
            except OSError:
                pass
        self.sessions.clear()

    # ------------------------------------------------------------ Telnet

    async def _readline(self, reader: asyncio.StreamReader) -> str | None:
        buf = b""
        while True:
            data = await reader.read(1)
            if not data:
                return None
            if data in (b"\r", b"\n"):
                if buf or data == b"\r":
                    return buf.decode("latin-1").strip()
                continue
            buf += data

    async def _telnet(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        sockname = writer.get_extra_info("sockname")
        if sockname and sockname[0] != self.address:
            writer.close()
            return
        user = None
        try:
            writer.write(bytes([255, 253, 1]) + b"\r\nLogin Please\r\n\r\nUsername : ")
            await writer.drain()
            name = await self._readline(reader)
            if name is None:
                return
            if name in self.sessions:
                writer.write(b"\r\nCheck Login User State. Please Wait...\r\n\r\nUser was login already.\r\n")
                await writer.drain()
                return
            writer.write(b"\r\nPassword : ")
            await writer.drain()
            password = await self._readline(reader)
            if password is None:
                return
            if self.users.get(name) != password:
                self.refused_logins += 1
                writer.write(b"\r\nPlease Try Again\r\n")
                await writer.drain()
                return
            user = name
            self.sessions[user] = writer
            writer.write(b"\r\n\r\nWelcome to TELNET.\r\n")
            await writer.drain()
            while True:
                line = await self._readline(reader)
                if line is None:
                    break
                if self.silent:
                    continue
                self.log.append(line)
                reply, drop = self._command(line, user)
                if reply:
                    writer.write(reply.replace("\n", "\r\n").encode("latin-1") + b"\r\n")
                    await writer.drain()
                if drop:
                    await self.drop_sessions()
                    return
        except (ConnectionError, OSError):
            pass
        finally:
            if user is not None and self.sessions.get(user) is writer:
                del self.sessions[user]
            try:
                writer.close()
            except OSError:
                pass

    def _push(self, name: str, value: Any, origin: str | None) -> None:
        """Announce a change to every session except the one that made it."""
        if not self.state["Broadcast"] and name != "Broadcast":
            return
        text = value if isinstance(value, int) and not isinstance(value, bool) else ("on" if value else "off")
        for user, writer in list(self.sessions.items()):
            if user != origin:
                try:
                    writer.write(f"\r\n{name} {text}\r\n".encode())
                except OSError:
                    pass

    def _format(self, name: str) -> str:
        value = self.state[name]
        if isinstance(value, bool):
            value = "on" if value else "off"
        if name == "AudioDelay":
            return f"AudioDelay {value}(ms)"
        return f"{name} {value}"

    def set_elsewhere(self, name: str, value: Any) -> None:
        """Change a setting as if someone else did (front panel, web page, another session)."""
        self.state[name] = value
        self._push(name, value, origin=None)

    def _command(self, line: str, user: str) -> tuple[str, bool]:
        parts = line.split()
        if not parts:
            return "", False
        name, args = parts[0], parts[1:]
        if name in self.refuse:
            return "Command FAILED", False
        if name == "Type":
            return "AT-HDR-M2C", False
        if name == "System":
            if not self.system_sta:
                return "Command FAILED", False
            return (
                (
                f"Model: AT_HDR-M2C\nMAC Addr: {self.mac}\nAddress Type: {'DHCP' if self.dhcp else 'Static'}\n"
                f"IP Addr: {self.address}\nNetmask: {self.netmask}\nGateway: {self.gateway}\n"
                f"Telnet Port: {self.telnet_port}\nHTTP Port: {self.web_port}\n"
                f"Firmware: {self.firmware}\nOn/Up Time <dd HH:mm:ss>: 00 00:10:00\nHostname: {self.hostname}"
                ),
                False,
            )
        if name == "IPCFG":
            return (
                (
                f"IP Addr: {self.address}\nNetmask: {self.netmask}\nGateway: {self.gateway}\n"
                f"Telnet Port: {self.telnet_port}\nHttp Port: {self.web_port}\n"
                ),
                False,
            )
        if name == "IPDHCP" and args:
            self.dhcp = args[0] == "on"
            return f"IPDHCP {args[0]}", True
        if name == "IPStatic" and len(args) == 3:
            if self.static_mode == "apply":
                self.address, self.netmask, self.gateway = args
            elif self.static_mode == "dark":
                self.address = "203.0.113.99"
            self.dhcp = False
            return "IPStatic " + " ".join(args), True
        if name == "AudioDelay":
            if args and args[0] != "sta":
                try:
                    value = int(args[0])
                except ValueError:
                    return "Command FAILED", False
                if not 0 <= value <= 140:
                    return "Command FAILED", False
                self.state["AudioDelay"] = value
            return self._format("AudioDelay"), False
        if name in ("VOUT1", "BASS1", "TREBLE1"):
            if args and args[0] != "sta":
                value = int(args[0])
                self.state[name] = value
                self._push(name, value, user)
            return self._format(name), False
        if name in ("VOUTMute1", "AudioOut1", "HDCPSet1", "Broadcast"):
            if args and args[0] != "sta":
                value = args[0] == "on"
                self.state[name] = value
                self._push(name, value, user)
            return self._format(name), False
        if name == "PrefTimg" and args:
            self.state["PrefTimg"] = int(args[0])
            self._push("PrefTimg", int(args[0]), user)
            return f"PrefTimg {args[0]}", False
        if name == "IPTimeout" and args:
            self.state["IPTimeout"] = int(args[0])
            self._push("IPTimeout", int(args[0]), user)
            return f"IPTimeout {args[0]}", False
        return "Command FAILED", False

    # ------------------------------------------------------------ web

    def _client(self, request: web.Request) -> str:
        return request.remote or "?"

    async def _aj(self, request: web.Request) -> web.Response:
        if request.transport and request.transport.get_extra_info("sockname")[0] != self.address:
            request.transport.close()
            return web.Response(status=500)
        self.web_requests += 1
        client = self._client(request)
        query = request.query
        page = query.get("a", "")
        if page == "command":
            cmd = query.get("cmd", "")
            if cmd == "check_login":
                user, password = query.get("p1", ""), query.get("p2", "")
                if self.users.get(user) == password:
                    self.web_logged.add(client)
                    return self._json({"login_ur": 3})
                return self._json({"login_ur": 0})
            if cmd == "check_logout":
                self.web_logged.discard(client)
                return self._json({"login_ur": 0})
            if client not in self.web_logged:
                return self._json({"login_ur": 0})
            self.log.append(f"web:{cmd}")
            if cmd == "REBOOT" and not self.reboot_ignored:
                self.firmware = self.firmware_after
                self.web_logged.clear()
                self._booted = time.monotonic()
                self.boot_offset = 0
                await self.drop_sessions()
            return self._json({"login_ur": 3})
        if client not in self.web_logged:
            return self._json({"login_ur": 0})
        if page == "info":
            seconds = int(time.monotonic() - self._booted) + self.boot_offset
            uptime = f"{seconds // 86400}-{seconds % 86400 // 3600}:{seconds % 3600 // 60}:{seconds % 60}"
            reply = self._json(
                {
                    "login_ur": 3,
                    "info_val1": ["AT-HDR-M2C", self.firmware, "1.13", uptime],
                    "info_val2": self.info_val2,
                    "info_val3": self.info_val3,
                }
            )
            if self.bad_bytes:
                return web.Response(body=reply.body.replace(b"HDMI", b"HD\xe8I"), content_type="application/json")
            return reply
        if page == "avs":
            return self._json(
                {
                    "login_ur": 3,
                    "PrefTimg": self.state["PrefTimg"],
                    "HDMIOUT": self.hdmi_out,
                    "HDMIPCM2": self.hdmi_pcm2,
                    "HDCPSet1": int(self.state["HDCPSet1"]),
                    "VOUTMute1": int(self.state["VOUTMute1"]),
                    "VOUT1": self.state["VOUT1"],
                    "BASS1": self.state["BASS1"],
                    "TREBLE1": self.state["TREBLE1"],
                }
            )
        if page == "sys":
            payload: dict[str, Any] = {
                "login_ur": 3,
                "tp": self.telnet_port,
                "tel_log": 1,
                "ttimeout": self.state["IPTimeout"],
                "broad": int(self.state["Broadcast"]),
                "PW": 1,
            }
            if self.system_sta:
                payload["hostname"] = self.hostname
            return self._json(payload)
        if page == "check_up":
            status = self.fw_status_sequence[0] if self.fw_status_sequence else 65
            if len(self.fw_status_sequence) > 1:
                self.fw_status_sequence.pop(0)
            return self._json({"login_ur": 3, "up_st": status})
        return self._json({"login_ur": 3})

    async def _action(self, request: web.Request) -> web.Response:
        client = self._client(request)
        if client not in self.web_logged:
            return web.Response(text="")
        raw = await request.read()
        self.fw_raw_heads.append(raw[:400])
        # Behave like the unit that answered "2": the part must start with
        # Content-Disposition (as curl and the unit's own page send it).
        part_head = raw.split(b"\r\n\r\n", 1)[0].lower().split(b"\r\n")[1:]
        if not part_head or not part_head[0].startswith(b"content-disposition:"):
            return web.Response(text="2", status=self.fw_http_status)
        marker = b"\r\n\r\n"
        body_start = raw.index(marker) + len(marker)
        boundary_end = raw.rfind(b"\r\n--")
        self.fw_uploads.append(max(0, boundary_end - body_start))
        return web.Response(text=self.fw_reply, status=self.fw_http_status)

    @staticmethod
    def _json(payload: dict[str, Any]) -> web.Response:
        return web.Response(text=json.dumps(payload), content_type="application/json")

    # ------------------------------------------------------------ test helpers

    def commands(self, pattern: str) -> list[str]:
        """Return the logged commands that match a regular expression."""
        return [c for c in self.log if re.search(pattern, c)]
