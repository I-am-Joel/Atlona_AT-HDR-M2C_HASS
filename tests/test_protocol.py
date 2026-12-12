"""Tests for the protocol parsers."""

from __future__ import annotations

import pytest

from custom_components.atlona_m2c.config_flow import format_hms, parse_hms
from custom_components.atlona_m2c.protocol import (
    classify_firmware_status,
    is_failure,
    normalise_mac,
    parse_bool,
    parse_info,
    parse_int,
    parse_ipcfg,
    parse_push,
    parse_sample_rate,
    parse_system_status,
    strip_telnet_negotiation,
    value_for,
)
from custom_components.atlona_m2c.unit import valid_ipv4, valid_netmask


def test_strip_negotiation_and_carry() -> None:
    """Option negotiation is removed, even when split across chunks."""
    clean, carry = strip_telnet_negotiation(b"\xff\xfd\x01Login Please")
    assert clean == b"Login Please"
    assert carry == b""
    clean, carry = strip_telnet_negotiation(b"abc\xff\xfd")
    assert clean == b"abc"
    assert carry == b"\xff\xfd"
    clean, carry = strip_telnet_negotiation(b"\x01def", carry)
    assert clean == b"def"
    assert carry == b""
    assert strip_telnet_negotiation(b"a\xff\xffb")[0] == b"a\xffb"
    assert strip_telnet_negotiation(b"x\xff\xfa\x18\x01\xff\xf0y")[0] == b"xy"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("BASS1 -1", ("BASS1", "-1")),
        ("bass1 -1", ("BASS1", "-1")),
        ("VOUTMute1 on", ("VOUTMute1", "on")),
        ("VOUTMute1 1", ("VOUTMute1", "1")),
        ("Broadcast off", ("Broadcast", "off")),
        ("PrefTimg 3", ("PrefTimg", "3")),
        ("AudioDelay 5(ms)", None),
        ("Command FAILED", None),
        ("", None),
    ],
)
def test_parse_push(line: str, expected: tuple[str, str] | None) -> None:
    """Announcements are recognised, other lines are not."""
    assert parse_push(line) == expected


def test_values() -> None:
    """Simple value parsers cope with both spellings the unit uses."""
    assert parse_bool("on") is True
    assert parse_bool("0") is False
    assert parse_bool("maybe") is None
    assert parse_int("0(ms)") == 0
    assert parse_int("-12") == -12
    assert parse_int("x") is None
    assert value_for(["noise", "AudioDelay 7(ms)"], "audiodelay") == "7(ms)"
    assert is_failure("Command FAILED")
    assert not is_failure("VOUT1 -20")


def test_mac() -> None:
    """MAC addresses are normalised."""
    assert normalise_mac("B8:98:B0:00:99:AD") == "b8:98:b0:00:99:ad"
    assert normalise_mac("b898b00099ad") == "b8:98:b0:00:99:ad"
    assert normalise_mac("nonsense") is None
    assert normalise_mac(None) is None


def test_system_status() -> None:
    """System sta (firmware 1.1.41+) is parsed."""
    status = parse_system_status(
        [
            "Model: AT_HDR-M2C",
            "MAC Addr: B8:98:B0:00:99:AD",
            "Address Type: Static",
            "IP Addr: 192.168.0.252",
            "Netmask: 255.255.0.0",
            "Gateway: 192.168.0.1",
            "Telnet Port: 23",
            "HTTP Port: 80",
            "Firmware: 1.1.44",
            "On/Up Time <dd HH:mm:ss>: 00 00:10:00",
            "Hostname: ATHDRM2C-0099AX",
        ]
    )
    assert status.mac == "b8:98:b0:00:99:ad"
    assert status.model == "AT_HDR-M2C"
    assert status.ip == "192.168.0.252"
    assert status.telnet_port == 23
    assert status.http_port == 80
    assert status.firmware == "1.1.44"
    assert status.hostname == "ATHDRM2C-0099AX"
    assert status.address_type == "Static"


def test_ipcfg_both_spellings() -> None:
    """IPCFG is parsed with and without colons."""
    expected = ("192.168.0.252", "255.255.0.0", "192.168.0.1", 23)
    for lines in (
        ["IP Addr: 192.168.0.252", "Netmask: 255.255.0.0", "Gateway: 192.168.0.1", "Telnet Port: 23"],
        ["IP Addr 192.168.0.252", "Netmask 255.255.0.0", "Gateway 192.168.0.1", "IP Port 23"],
    ):
        cfg = parse_ipcfg(lines)
        assert (cfg.ip, cfg.netmask, cfg.gateway, cfg.telnet_port) == expected


def test_info_with_signal() -> None:
    """A normal Info page gives audio and video values."""
    device, av = parse_info(
        {
            "info_val1": ["AT-HDR-M2C", "1.1.44", "1.13", "0-0:10:5"],
            "info_val2": ["HDMI", "1920x1080p@60", "16:9", "RGB", "8bit"],
            "info_val3": ["DTS-HD", "48 kHz", "multi-channel"],
        }
    )
    assert device.firmware == "1.1.44"
    assert device.boot == "1.13"
    assert av.signal is True
    assert av.audio_format == "DTS-HD"
    assert av.sample_rate_khz == 48
    assert av.channels == "multi-channel"
    assert av.video_format == "1920x1080p@60"
    assert av.colour_space == "RGB"


def test_info_without_signal() -> None:
    """With no signal the stale audio fields are not trusted."""
    _device, av = parse_info(
        {
            "info_val1": ["AT-HDR-M2C", "1.1.44", "1.13", ""],
            "info_val2": ["No Signal", "--", "--", "--", "--"],
            "info_val3": ["PCM", "48 kHz", "--"],
        }
    )
    assert av.signal is False
    assert av.audio_format is None
    assert av.sample_rate_khz is None


def test_info_blank_video_means_no_signal() -> None:
    """A blank video format also counts as no signal."""
    _device, av = parse_info({"info_val2": ["HDMI", "", "", "", ""], "info_val3": ["PCM", "48 kHz", "2 channel"]})
    assert av.signal is False


@pytest.mark.parametrize(
    ("text", "khz"),
    [("48 kHz", 48.0), ("44.1KHz", 44.1), ("96000 Hz", 96.0), ("--", None), (None, None)],
)
def test_sample_rate(text: str | None, khz: float | None) -> None:
    """Sampling rates become kilohertz."""
    assert parse_sample_rate(text) == khz


@pytest.mark.parametrize(
    ("code", "state"),
    [(65, "done"), (257, "done"), (129, "rejected"), (130, "rejected"), (514, "failed"),
     (519, "failed"), (1, "working"), (None, "working")],
)
def test_firmware_status(code: int | None, state: str) -> None:
    """Update status codes are classified as the unit's own page does."""
    assert classify_firmware_status(code) == state


def test_address_checks() -> None:
    """Address and mask validation."""
    assert valid_ipv4("192.168.0.5")
    assert not valid_ipv4("192.168.0.256")
    assert valid_netmask("255.255.0.0")
    assert not valid_netmask("255.0.255.0")
    assert not valid_netmask("0.0.0.0")


def test_hms() -> None:
    """The refresh interval is entered as HH:MM:SS between 1 second and 24 hours."""
    assert parse_hms("00:01:00") == 60
    assert parse_hms("00:00:01") == 1
    assert parse_hms("24:00:00") == 86400
    assert parse_hms("24:00:01") is None
    assert parse_hms("00:00:00") is None
    assert parse_hms("1:2:3") is None
    assert parse_hms("00:61:00") is None
    assert format_hms(60) == "00:01:00"
    assert format_hms(86400) == "24:00:00"


def test_parse_uptime() -> None:
    """Uptime is shown as days-hours:minutes:seconds."""
    from custom_components.atlona_m2c.protocol import parse_uptime

    assert parse_uptime("0-1:0:35") == 3635
    assert parse_uptime("2-3:4:5") == (2 * 24 + 3) * 3600 + 4 * 60 + 5
    assert parse_uptime("nonsense") is None
    assert parse_uptime(None) is None


def test_upload_reply() -> None:
    """Only HTTP 200 with the body 1 counts as accepted, and descriptions are safe to show."""
    from custom_components.atlona_m2c.protocol import UploadReply

    assert UploadReply(200, "1").accepted
    assert not UploadReply(200, "0").accepted
    assert not UploadReply(503, "1").accepted
    assert UploadReply(200, "").describe() == "HTTP 200, empty reply"
    assert UploadReply(500, "bad\x00x").describe() == "HTTP 500, reply 'bad?x'"
