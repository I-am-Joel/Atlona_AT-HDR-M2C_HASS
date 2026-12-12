"""Constants for the Atlona AT-HDR-M2C HASS integration."""

from __future__ import annotations

import re

DOMAIN = "atlona_m2c"
INTEGRATION_NAME = "Atlona AT-HDR-M2C HASS"
MANUFACTURER = "Atlona"
MODEL = "AT-HDR-M2C"

# Config entry data
CONF_TELNET_PORT = "telnet_port"
CONF_WEB_PORT = "web_port"
CONF_MAC = "mac"

DEFAULT_TELNET_PORT = 23
DEFAULT_WEB_PORT = 80

# Options
CONF_POLL_INTERVAL = "poll_interval"  # seconds, stored as an integer
DEFAULT_POLL_INTERVAL = 60
MIN_POLL_INTERVAL = 1
MAX_POLL_INTERVAL = 24 * 60 * 60

# How long a changed audio/video reading must stay the same before it is accepted.
AV_SETTLE_SECONDS = 5.0
AV_SETTLE_READS = 2  # consecutive identical readings needed when a signal is present
AV_NO_SIGNAL_READS = 3  # ... and when the unit reports no signal
AV_SETTLE_MAX_LOOPS = 12

# Settings that arrive by announcement are re-read at least this often even
# when the unit says Broadcast is on (a safety net for missed announcements).
RESYNC_SECONDS = 300

# Telnet
TELNET_COMMAND_TIMEOUT = 5.0
TELNET_CONNECT_TIMEOUT = 5.0
TELNET_KEEPALIVE_SECONDS = 40.0
TELNET_TIMEOUT_MIN = 30
TELNET_TIMEOUT_MAX = 3600
RECONNECT_DELAYS = (5, 10, 20, 40, 60, 120)

# Web
WEB_TIMEOUT = 8.0
WEB_UPLOAD_TIMEOUT = 300.0

# Refresh action
SERVICE_REFRESH = "refresh"
ATTR_DELAY = "delay"
DEFAULT_REFRESH_DELAY = 15

# Firmware
FIRMWARE_FOLDER = "atlona_at-hdr-m2c_firmware"
FIRMWARE_MIN_BYTES = 100 * 1024
FIRMWARE_MAX_BYTES = 16 * 1024 * 1024
FIRMWARE_REBOOT_DELAY = 5.0
FIRMWARE_RESTART_GRACE_SECONDS = 45.0
FIRMWARE_POLL_SECONDS = 1.0
FIRMWARE_BACK_STEP_SECONDS = 3.0
FIRMWARE_WAIT_BACK_SECONDS = 180
FIRMWARE_CHECK_SECONDS = 300
FW_STATUS_DONE = (65, 257)
FW_STATUS_REJECTED = (129, 130)
FW_STATUS_FAILED = (514, 515, 516, 517, 518, 519)

# Prefer Timing (index -> label), as listed by the unit's own web page.
PREFER_TIMING = {
    0: "1280x800",
    1: "1920x1080",
    2: "1024x768",
    3: "1280x720",
    4: "1920x1200",
    5: "1366x768",
    6: "800x600",
    7: "1600x900",
    8: "2560x1440",
    9: "3840x2160@30",
    10: "3840x2160@60",
    11: "HDMI OUT",
    12: "HDMI PCM 2",
}
PREFER_TIMING_HDMI_OUT = 11
PREFER_TIMING_HDMI_PCM2 = 12

# Ranges proven on the unit
VOLUME_RANGE = (-80, 6)
TONE_RANGE = (-15, 15)
AUDIO_DELAY_RANGE = (0, 140)

MAC_RE = re.compile(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")
