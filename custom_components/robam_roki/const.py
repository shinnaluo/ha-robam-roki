"""Constants for the ROBAM / ROKI integration."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

DOMAIN = "robam_roki"

CONF_PHONE = "phone"
CONF_PASSWORD = "password"
#: The MD5 digest the login endpoint expects, which is what we store.  The
#: plaintext ``password`` key is only read once, to migrate old entries.
CONF_PASSWORD_HASH = "password_hash"
CONF_DEVICES = "devices"
CONF_USER_ID = "user_id"
CONF_DEVICE_TOKEN = "device_token"
CONF_APP_GUID = "app_guid"
CONF_ACCESS_TOKEN = "access_token"
CONF_TOKEN_TYPE = "token_type"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_TOKEN_EXPIRES_AT = "token_expires_at"

CONF_MAX_LEVEL = "max_level"
CONF_LEVELS = "levels"
CONF_SCAN_INTERVAL = "scan_interval"
CONF_ENABLE_SSE = "enable_sse"

DEFAULT_MAX_LEVEL = 3
#: One REST request per device per interval, so the default is deliberately
#: unhurried: SSE/MQTT push carries the real-time updates, the poll is only a
#: safety net (and the sole source for devices without push).
DEFAULT_SCAN_INTERVAL = 60
DEFAULT_ENABLE_SSE = True

# -- MQTT data plane ------------------------------------------------------
# Legacy hoods are reached through one MQTT broker.  Normally that is the
# vendor's, named by ``DEFAULT_MQTT_HOST``.  A hood whose DNS for that name has
# been pointed at a broker on the LAN still works untouched -- it simply
# resolves elsewhere -- so these options exist for the cases where the LAN
# broker cannot take over the name: a broker on another machine, or one that
# has to listen on a port other than 1883 because something else already owns
# it.  An empty host means "use the vendor broker".
CONF_MQTT_HOST = "mqtt_host"
CONF_MQTT_PORT = "mqtt_port"
DEFAULT_MQTT_HOST = "mqtt.myroki.com"
DEFAULT_MQTT_PORT = 1883


def normalize_mqtt_host(value: Any) -> str:
    """Return a bare host name or IPv4 address, or ``""`` when unusable.

    The field takes a host, not a URL and not a ``host:port`` pair -- a colon,
    a slash, an ``@`` or whitespace all mean the user pasted something else,
    and silently connecting somewhere unintended is worse than falling back to
    the vendor broker.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    if "/" in text or "@" in text or ":" in text:
        return ""
    if any(char.isspace() for char in text):
        return ""
    return text


def mqtt_endpoint(options: Mapping[str, Any] | None = None) -> tuple[str, int]:
    """Return ``(host, port)`` the MQTT client should dial.

    Any unusable option falls back to the vendor endpoint field by field, so a
    half-filled form (host set, port left blank) still works.
    """
    opts: Mapping[str, Any] = options or {}
    host = normalize_mqtt_host(opts.get(CONF_MQTT_HOST)) or DEFAULT_MQTT_HOST
    raw_port = opts.get(CONF_MQTT_PORT)
    try:
        port = int(raw_port) if raw_port not in (None, "") else DEFAULT_MQTT_PORT
    except (TypeError, ValueError):
        port = DEFAULT_MQTT_PORT
    if not 1 <= port <= 65535:
        port = DEFAULT_MQTT_PORT
    return host, port


def mqtt_is_local(options: Mapping[str, Any] | None = None) -> bool:
    """Whether the MQTT data plane was redirected away from the vendor host."""
    return mqtt_endpoint(options)[0] != DEFAULT_MQTT_HOST

def local_broker_configured(options: Mapping[str, Any] | None = None) -> bool:
    """Whether the options name a broker other than the vendor one."""
    return mqtt_endpoint(options) != (DEFAULT_MQTT_HOST, DEFAULT_MQTT_PORT)


# -- choosing a broker per device -----------------------------------------
# Two brokers can be in play at once: a hood whose DNS was redirected talks to
# a broker on the LAN, another hood still dials the vendor, and a device
# reached over the cloud HTTPS API never touches MQTT at all.  So each MQTT
# device picks its broker on its own.  ``CONF_CLOUD_DEVICES`` is the escape
# hatch -- the devices the user pinned to the vendor broker, for a hood whose
# local path does not work; everything else is probed on the LAN broker when
# one is configured, and stays on the vendor broker when the probe is not
# answered.
CONF_CLOUD_DEVICES = "cloud_devices"

#: How long the probe waits for a device to answer a poll on the LAN broker
#: before it is left on the vendor broker.
LOCAL_PROBE_SECONDS = 8.0


def cloud_only_devices(
    options: Mapping[str, Any] | None = None,
) -> frozenset[str]:
    """The devices the user pinned to the vendor broker."""
    raw = (options or {}).get(CONF_CLOUD_DEVICES)
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return frozenset()
    return frozenset(
        str(item).strip() for item in raw if str(item or "").strip()
    )


def may_use_local_broker(
    options: Mapping[str, Any] | None, guid: str
) -> bool:
    """Whether this device is allowed to talk to the configured LAN broker."""
    if str(guid) in cloud_only_devices(options):
        return False
    return local_broker_configured(options)

# Countdown range in minutes.  The protocol carries FanTime as one unsigned
# byte, so 255 is the ceiling; the app's hour+minute picker tops out at
# 3 h 59 min (239), and 240 is used here to land on a round four hours.
# FanCtr8229View.onStartClock passes 0-60 to its NumberPicker, but that is
# only the hood panel entry point, not the app-wide limit.
MAX_COUNTDOWN_MINUTES = 240

# Countdown auto-off.  The appliance's own timer (command 144) only beeps at
# the deadline and keeps running; the app sends the off command itself, so the
# integration schedules it locally from a local deadline.
CONF_COUNTDOWN_AUTO_OFF = "countdown_auto_off"
DEFAULT_COUNTDOWN_AUTO_OFF = True

# Unverified (experimental) controls are hidden from the platforms and refused
# by the executor unless the user explicitly opts in.
CONF_ALLOW_UNVERIFIED_CONTROLS = "allow_unverified_controls"
DEFAULT_ALLOW_UNVERIFIED_CONTROLS = False

# Learning mode (P3-C): passively record the official App's commands for up
# to ten minutes, split them into action groups and diff the property snapshots.
LEARN_DEFAULT_SECONDS = 300
LEARN_MAX_SECONDS = 600
LEARN_GAP_SECONDS = 2.5
#: Frames kept per session, and action groups (one gap-separated burst each).
#: Reaching either bound stops the recording; the session keeps what it has.
LEARN_MAX_ACTIONS = 50
LEARN_MAX_GROUPS = 50
LEARN_MAX_BODY_BYTES = 64

# The countdown entity redraws itself on this interval while a timer runs, so
# the display walks down even when no poll comes in.
COUNTDOWN_TICK_SECONDS = 15

# After our own command the device may still report a stale snapshot; timing
# reports are ignored for this long (measured: 280 ms stale, 30 s to settle).
COUNTDOWN_COMMAND_GRACE_SECONDS = 20.0

# An empty property snapshot keeps the previous state for this long, so a
# transient poll failure does not flip every entity to unavailable.
COUNTDOWN_EMPTY_GRACE_SECONDS = 5.0

# Reports within this many minutes of the local deadline only refine it.
COUNTDOWN_TOLERANCE_MINUTES = 1

# A hood is considered offline after this many unanswered polls.  The app uses
# six consecutive failures (AbsDevice.onCheckConnection) at a 2 s foreground /
# 10 s background poll, i.e. roughly 12-60 s.
OFFLINE_AFTER_POLLS = 6

# Legacy (MQTT) hoods do not push: command 130 is the poll, so this interval is
# the update rate for them and must stay short.  It is deliberately independent
# of the REST scan interval, which is a safety net rather than a primary source.
MQTT_POLL_SECONDS = 10.0

# An idle fleet (everything off, no countdown to watch) is polled less often so
# a house sitting quiet does not ask the cloud 1440 times a day.  With SSE up
# the pushes still deliver changes immediately, so the poll is only a safety
# net and can be stretched further than when it *is* the only source.
IDLE_POLL_STRETCH_SSE = 3
IDLE_POLL_STRETCH_PLAIN = 2
# Consecutive idle polls required before stretching, so a hood that flickers
# between off and standby cannot make the interval oscillate.
IDLE_POLL_STRIKES = 2
# Ceiling for the stretched interval, in seconds.
IDLE_POLL_MAX_SECONDS = 300
# Raw work-status values that mean "nothing is running".  Both the numeric
# form from the property endpoint and the ENUM the drivers expose are listed,
# plus the profile maps' Chinese labels, since profiles report those verbatim.
IDLE_WORK_STATUSES = frozenset(
    {"0", "off", "idle", "standby", "关机", "待机", "关火"}
)

# Fallback level ladder for models the table below does not know.
DEFAULT_LEVELS = [1, 2, 3]

# Fan level ladders, taken verbatim from the official app.  Each entry maps a
# model code (``dt``) to the ordered list of levels its gear buttons offer.
#
# Sources in com.robam.roki 6.4.0:
#   * FanCtr8229View.init()          -> tags 1, 2, 3, 6  (R.layout.view_8229)
#   * FanCtr9700View.init()          -> tags 1, 2, 3, 6  (R.layout.view_9700)
#   * FanCtr66A2View.onClickLow/High -> 2 / 6
#   * FanCtr5610View.onClickLow/High -> 1 / 6
#   * FanCtr8700View.onClickHigh     -> 6 (two-button 弱档/爆炒 layout)
#   * SpeechDeviceCmdManage.levelList -> {1, 3, 6}
#
# These are static lookups on purpose: probing the device by sending levels
# would start the motor, which is exactly what we must never do on setup.
#
# ``LEVEL_SOURCES`` records how much each row is trusted.  "apk" means the
# numbers were read out of the app's control view but never confirmed on a
# device.  The fan entity publishes this so a user can tell the difference.
#
# R8229 is marked "hardware" on the strength of the hood's owner confirming
# that the panel offers exactly these four settings.  Note the limits of that
# evidence: the owner's confirmation is second-hand for the *protocol* -- only
# level 0 and level 2 have actually been observed coming back in a 131 report.
# Levels 1, 3 and 6 are still app-side knowledge until a `watch --levels` run
# captures them from the device.
MODEL_LEVELS: dict[str, list[int]] = {
    "R8229": [1, 2, 3, 6],
    "R9700": [1, 2, 3, 6],
    "R66A2": [2, 6],
    # The app lists this one without the R prefix (IPlatRokiFamily.all).
    "66A2H": [2, 6],
    "R5610": [1, 6],
    "R8700": [2, 6],
    # 82-i1 (CG5068S) is the one hood in the table whose ladder did not come
    # from the ROKI app at all: the same physical unit is also exposed through
    # the Huawei SmartHome integration (product A3C5), whose device profile
    # declares the gear enum 0=关档, 1=弱档, 3=强档, 6=爆炒档.  The owner uses
    # that channel daily, so the three gears are hardware behaviour even
    # though the ROKI-side 131 frame has not been caught carrying them yet.
    "82-I1": [1, 3, 6],
}

LEVEL_SOURCES: dict[str, str] = {
    # Owner-confirmed panel settings; 131-frame observation still pending.
    "R8229": "hardware",
    # Owner-confirmed through the Huawei A3C5 profile of the same unit.
    "82-I1": "hardware",
}

# Models whose hood exposes only two gears (a low one and 爆炒).
TWO_GEAR_MODELS = frozenset({"R66A2", "66A2H", "R8700", "R5610"})

# The model codes com.legent.plat.constant.IPlatRokiFamily.all lists.  Used by
# the tests to catch typos in the table above: a row that is not a real model
# code can never match a device.
#
# The list is not always prefixed with R (``66A2H``, ``90B8Z``, ``8230S``...),
# and a device's ``dt`` can be either spelling, so both forms are accepted.
# ``82-I1`` is not in the app list; it is the ``dt`` a real 82-i1 hood reports,
# added so its ladder row passes the same "matches a device" check.
KNOWN_MODEL_CODES: frozenset[str] = frozenset(
    {
        "R8700", "R9700", "R8230", "8230S", "5910S", "8231S", "8230C",
        "R8229", "R66A2", "R5610", "R9W70", "R9B12", "R9B37", "R9B39",
        "RR829", "RR826", "RR075", "RR039", "RR028", "RM509", "RS209",
        "RS226", "RS228", "RS275", "RJ312", "RJ321", "RJ320", "RM526",
        "RC906", "66A2H", "R0003", "90B8Z", "90B8X", "KDC01", "9B30C",
        "HI704", "HS906", "HK906", "R826L", "Q30i1", "82-I1",
    }
)


def levels_for_model(model: str | None) -> list[int]:
    """Return the gear ladder for a hood model.

    Falls back to :data:`DEFAULT_LEVELS` for unknown models.  The table is
    static on purpose -- see the comment above :data:`MODEL_LEVELS`.
    """
    return known_levels_for_model(model) or list(DEFAULT_LEVELS)


def known_levels_for_model(model: str | None) -> list[int]:
    """Return the ladder for a model in :data:`MODEL_LEVELS`, else ``[]``.

    Unlike :func:`levels_for_model` this never invents a ladder, so callers can
    tell "we know this model" from "we are guessing".
    """
    code = (model or "").strip().upper()
    return list(MODEL_LEVELS.get(code, []))


def levels_source_for_model(model: str | None) -> str:
    """How much the ladder for ``model`` is trusted.

    ``hardware`` means a real hood's owner confirmed the settings on the panel,
    ``apk`` means the numbers were only read out of the app, ``option`` is a
    ladder the user typed in, and ``fallback`` is the linear guess for unknown
    models.  See the comment above :data:`MODEL_LEVELS` for what "confirmed"
    does and does not cover.
    """
    code = (model or "").strip().upper()
    if code in LEVEL_SOURCES:
        return LEVEL_SOURCES[code]
    if code in MODEL_LEVELS:
        return "apk"
    return "fallback"


# Chinese gear labels.  The numbers match the labels both the ROKI app's
# control views and the Huawei SmartHome A3C5 profile use for the same hoods,
# so the fan presets and the gear select read identically on both channels.
LEVEL_NAMES: dict[int, str] = {
    0: "关档",
    1: "弱档",
    2: "中档",
    3: "强档",
    6: "爆炒档",
}


def level_name(level: int, ladder: Sequence[int] | None = None) -> str:
    """Chinese label for a gear.

    Two-button panels (``FanCtr66A2View``, ``FanCtr8700View``) label their low
    button 弱档 whatever its number is -- on those ladders the low gear is 2,
    which would otherwise read 中档.  Everything else follows
    :data:`LEVEL_NAMES`; an unknown number degrades to ``"N档"``.
    """
    if level <= 0:
        return LEVEL_NAMES[0]
    if ladder is not None and len(ladder) == 2 and level == ladder[0]:
        return LEVEL_NAMES[1]
    return LEVEL_NAMES.get(level, f"{level}档")


def level_names_for(ladder: Sequence[int]) -> list[str]:
    """Labels for a whole ladder, ascending."""
    return [level_name(level, ladder) for level in ladder]


def parse_levels(value: Any) -> list[int]:
    """Parse a comma separated ladder such as ``1,2,3,6``.

    Full-width commas (``，``) are accepted because Chinese IMEs produce them.
    Returns an empty list for anything that is not a clean ascending ladder of
    positive integers, so a bad option falls through to the model table.
    """
    if value is None:
        return []
    if isinstance(value, (int, float)):
        value = [value]
    if isinstance(value, str):
        chunks: list[Any] = value.replace("，", ",").split(",")
    elif isinstance(value, (list, tuple)):
        chunks = list(value)
    else:
        return []
    levels: list[int] = []
    for chunk in chunks:
        text = str(chunk).strip()
        if not text:
            continue
        try:
            number = int(text)
        except ValueError:
            return []
        if number <= 0 or number in levels:
            return []
        levels.append(number)
    return sorted(levels)


def resolve_levels(
    model: str | None,
    option: Any = None,
    max_level: int | None = None,
) -> list[int]:
    """The gear ladder for a hood, never touching the device.

    Precedence: an explicit option override, then the static model table, then
    a linear ``1..max_level`` ladder.  Sending an unsupported level would start
    the motor, so nothing here may probe the appliance.
    """
    override = parse_levels(option)
    if override:
        return override
    known = known_levels_for_model(model)
    if known:
        return known
    return list(range(1, max(2, int(max_level or DEFAULT_MAX_LEVEL)) + 1))


PLATFORMS = [
    "fan",
    "light",
    "sensor",
    "binary_sensor",
    "number",
    "select",
    "button",
]

# Cloud endpoints (see api.py).
BASE_URL = "https://api.myroki.com"
