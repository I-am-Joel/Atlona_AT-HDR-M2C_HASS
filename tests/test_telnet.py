"""Tests for the Telnet session against the simulated unit."""

from __future__ import annotations

import asyncio

import pytest

from custom_components.atlona_m2c.protocol import (
    AtlonaAuthError,
    AtlonaBusyError,
    AtlonaCommandError,
    AtlonaConnectionError,
    AtlonaTimeoutError,
    TelnetSession,
)

from .mock_unit import MockUnit


def session(unit: MockUnit, password: str = "secret", pushes: list | None = None, closed: list | None = None):
    """Build a session for the unit."""
    return TelnetSession(
        "127.0.0.1",
        unit.telnet_port,
        "hass",
        password,
        on_push=(lambda n, v: pushes.append((n, v))) if pushes is not None else None,
        on_close=(lambda: closed.append(True)) if closed is not None else None,
    )


async def test_login_and_commands(unit: MockUnit) -> None:
    """Login works, reads and writes are answered."""
    s = session(unit)
    await s.connect()
    assert s.connected
    assert await s.request("VOUT1") == ["VOUT1 -20"]
    assert await s.request("VOUT1 -10") == ["VOUT1 -10"]
    assert await s.request("AudioDelay sta", expect="AudioDelay") == ["AudioDelay 0(ms)"]
    lines = await s.request("IPCFG", multiline=True)
    assert any("IP Addr" in line for line in lines)
    await s.close()


async def test_wrong_password(unit: MockUnit) -> None:
    """A refused login raises an authentication error."""
    with pytest.raises(AtlonaAuthError):
        await session(unit, "wrong").connect()


async def test_second_session_of_same_user_is_busy(unit: MockUnit) -> None:
    """The unit allows one session per user."""
    first = session(unit)
    await first.connect()
    with pytest.raises(AtlonaBusyError):
        await session(unit).connect()
    await first.close()


async def test_connection_refused(socket_enabled: None) -> None:
    """Nothing listening is a connection error."""
    with pytest.raises(AtlonaConnectionError):
        await TelnetSession("127.0.0.1", 9, "hass", "x").connect()


async def test_silent_unit_is_detected(unit: MockUnit) -> None:
    """A unit that accepts the login but answers nothing (seen after a host-name write) is caught."""
    unit.silent = True
    with pytest.raises(AtlonaTimeoutError):
        await session(unit).connect()


async def test_session_that_goes_silent_is_closed(unit: MockUnit) -> None:
    """A silent session is closed rather than trusted."""
    closed: list[bool] = []
    s = session(unit, closed=closed)
    await s.connect()
    unit.silent = True
    with pytest.raises(AtlonaTimeoutError):
        await s.request("VOUT1", timeout=0.3)
    assert not s.connected
    assert closed


async def test_refused_command(unit: MockUnit) -> None:
    """A refused command raises."""
    unit.refuse.add("BASS1")
    s = session(unit)
    await s.connect()
    with pytest.raises(AtlonaCommandError):
        await s.request("BASS1 3")
    await s.close()


async def test_announcements_reach_the_session(unit: MockUnit) -> None:
    """Changes made elsewhere are announced when Broadcast is on, and not when it is off."""
    pushes: list = []
    s = session(unit, pushes=pushes)
    await s.connect()
    unit.set_elsewhere("BASS1", 4)
    unit.set_elsewhere("VOUTMute1", True)
    await asyncio.sleep(0.1)
    assert ("BASS1", "4") in pushes
    assert ("VOUTMute1", "on") in pushes
    unit.state["Broadcast"] = False
    unit.set_elsewhere("TREBLE1", 2)
    await asyncio.sleep(0.1)
    assert ("TREBLE1", "2") not in pushes
    await s.close()


async def test_pending_request_does_not_swallow_other_announcements(unit: MockUnit) -> None:
    """An announcement that arrives while another command waits is still delivered."""
    pushes: list = []
    s = session(unit, pushes=pushes)
    await s.connect()
    unit.set_elsewhere("TREBLE1", 3)
    assert await s.request("VOUT1") == ["VOUT1 -20"]
    await asyncio.sleep(0.05)
    assert ("TREBLE1", "3") in pushes
    await s.close()


async def test_network_write_drops_the_session(unit: MockUnit) -> None:
    """IPDHCP-style commands close the session; the helper copes."""
    closed: list[bool] = []
    s = session(unit, closed=closed)
    await s.connect()
    await s.send_expecting_drop("IPStatic 127.0.0.1 255.255.0.0 192.168.0.1", wait=1.0)
    assert not s.connected
    assert unit.commands("^IPStatic")
