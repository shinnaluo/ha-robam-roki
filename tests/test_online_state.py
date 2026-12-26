"""Online-state decision tests for the coordinator, plus the countdown command.

The coordinator imports ``homeassistant.helpers.update_coordinator``, which is
not available outside a Home Assistant install, so the module is loaded with
those symbols stubbed.  What is under test is the *decision*: which transport
answers, what "unknown" means, and that losing our own socket is not reported
as the hood being offline -- and, for the countdown, that command 144 carries
the gear the hood is actually running on.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import importlib.util
import logging
import sys
import time
import types
from pathlib import Path
from typing import Any

import pytest

COMPONENT = (
    Path(__file__).resolve().parents[1] / "custom_components" / "robam_roki"
)
PACKAGE = "roki_coordinator_pkg_test"

MQTT_GUID = "R8229000000000000"
REST_GUID = "R9700abcdef01234"


class _Stub:
    def __init__(self, name: str = "stub") -> None:
        self._name = name

    def __getattr__(self, item: str) -> Any:
        value = _Stub(f"{self._name}.{item}")
        setattr(self, item, value)
        return value

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return _Stub(f"{self._name}()")


def _module(name: str) -> types.ModuleType:
    module = types.ModuleType(name)
    module.__path__ = []
    return module


def _ensure(name: str) -> types.ModuleType:
    """The module of that name, or a fresh empty one.

    Tests/conftest.py installs a wider Home Assistant stub tree at import
    time.  Creating a replacement here replaced that tree wholesale, which
    stripped names other test modules import later (ConfigEntryNotReady)
    and made a subset run fail depending on import order; filling in an
    existing module keeps both harnesses working.
    """
    module = sys.modules.get(name)
    if module is None:
        module = _module(name)
    return module


def _install_stubs() -> None:
    """Stub the Home Assistant symbols coordinator.py imports at module level."""
    ha = _ensure("homeassistant")
    config_entries = _ensure("homeassistant.config_entries")

    class ConfigEntry:
        pass

    config_entries.ConfigEntry = ConfigEntry
    ha.config_entries = config_entries

    core = _ensure("homeassistant.core")
    core.HomeAssistant = _Stub("HomeAssistant")
    ha.core = core

    exceptions = _ensure("homeassistant.exceptions")

    class ConfigEntryAuthFailed(Exception):
        pass

    # Keep the shared tree's exception classes alive: this stub replaces
    # ``homeassistant.exceptions`` wholesale, and later-collected modules
    # (test_select_gear) import HomeAssistantError from it.
    class HomeAssistantError(Exception):
        pass

    exceptions.ConfigEntryAuthFailed = ConfigEntryAuthFailed
    exceptions.HomeAssistantError = HomeAssistantError
    ha.exceptions = exceptions

    helpers = _ensure("homeassistant.helpers")
    update_coordinator = _ensure("homeassistant.helpers.update_coordinator")

    class DataUpdateCoordinator:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.data = None
            self.name = kwargs.get("name")
            self.update_interval = kwargs.get("update_interval")

        # The real base class is Generic[...]; the coordinator subscripts it.
        def __class_getitem__(cls, item: Any) -> type:
            return cls

        # The real one notifies listeners too; the integration only reads
        # ``self.data`` afterwards, so storing it is enough here.
        def async_set_updated_data(self, data: Any) -> None:
            self.data = data

    class UpdateFailed(Exception):
        pass

    update_coordinator.DataUpdateCoordinator = DataUpdateCoordinator
    update_coordinator.UpdateFailed = UpdateFailed
    helpers.update_coordinator = update_coordinator

    sys.modules.update(
        {
            "homeassistant": ha,
            "homeassistant.config_entries": config_entries,
            "homeassistant.core": core,
            "homeassistant.exceptions": exceptions,
            "homeassistant.helpers": helpers,
            "homeassistant.helpers.update_coordinator": update_coordinator,
        }
    )


def _load_package_module(name: str, relative: str) -> types.ModuleType:
    package = _module(PACKAGE)
    package.__path__ = [str(COMPONENT)]
    sys.modules[PACKAGE] = package
    path = COMPONENT / relative
    spec = importlib.util.spec_from_file_location(f"{PACKAGE}.{name}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[f"{PACKAGE}.{name}"] = module
    spec.loader.exec_module(module)
    return module


_install_stubs()
api = _load_package_module("api", "api.py")
const = _load_package_module("const", "const.py")
mqtt = _load_package_module("mqtt", "mqtt.py")
coordinator_module = _load_package_module("coordinator", "coordinator.py")

RokiCoordinator = coordinator_module.RokiCoordinator

MQTT_DEVICE = {"guid": MQTT_GUID, "name": "油烟机8229", "dt": "R8229", "deviceSource": 0}
REST_DEVICE = {"guid": REST_GUID, "name": "油烟机9700", "dt": "R9700", "deviceSource": 1}


class _FakeClient:
    user_id = "1234567890"

    async def async_get_app_guid(self) -> str:
        return "RKDRD000000000000"


class _RecordingMqtt:
    """Stands in for the broker session, recording published frames."""

    app_guid = "RKDRD000000000000"

    def __init__(self) -> None:
        self.published: list[bytes] = []

    async def async_publish(self, topic, payload):
        self.published.append(payload)

    async def async_stop(self):
        pass


class _FakeHass:
    """Records task creation so the startup contract can be asserted."""

    def __init__(self) -> None:
        self.background: list[str] = []
        self.foreground = 0

    def async_create_task(self, coro):
        self.foreground += 1
        coro.close()
        return types.SimpleNamespace(done=lambda: False)

    def async_create_background_task(self, coro, name, eager_start=True):
        self.background.append(name)
        coro.close()
        return types.SimpleNamespace(done=lambda: False)


def _make_coordinator(
    devices: list[dict[str, Any]],
    scan_interval: int = 30,
    options: dict[str, Any] | None = None,
) -> Any:
    """Build a coordinator without running its __init__ side effects."""
    instance = object.__new__(RokiCoordinator)
    instance.entry = types.SimpleNamespace(
        options=dict(options or {}), data={}, entry_id="test"
    )
    instance.client = _FakeClient()
    instance.devices = devices
    instance.update_interval = __import__("datetime").timedelta(seconds=scan_interval)
    instance._last_seen = {}
    instance._last_publish = {}
    instance._cloud_online = {}
    instance._mqtt_connected = False
    instance._mqtt = None
    instance.hass = _FakeHass()
    instance.enable_sse = True
    instance._sse_task = None
    instance._mqtt_task = None
    instance._stopping = False
    instance._countdowns = {}
    instance._idle_strikes = 0
    return instance


# -- MQTT devices -------------------------------------------------------


def test_mqtt_hood_is_online_right_after_a_report():
    instance = _make_coordinator([MQTT_DEVICE])
    instance._mqtt_connected = True
    instance._last_seen[MQTT_GUID] = time.time()
    assert instance.online_state(MQTT_GUID) is True


def test_mqtt_hood_goes_offline_after_the_threshold():
    instance = _make_coordinator([MQTT_DEVICE])
    instance._mqtt_connected = True
    poll_interval = instance._mqtt_poll_interval
    # Just inside the window: still online.
    instance._last_seen[MQTT_GUID] = time.time() - (
        poll_interval * const.OFFLINE_AFTER_POLLS - 1
    )
    assert instance.online_state(MQTT_GUID) is True
    # Just outside: offline.
    instance._last_seen[MQTT_GUID] = time.time() - (
        poll_interval * const.OFFLINE_AFTER_POLLS + 1
    )
    assert instance.online_state(MQTT_GUID) is False


def test_mqtt_hood_that_never_reported_is_unknown():
    instance = _make_coordinator([MQTT_DEVICE])
    instance._mqtt_connected = True
    assert instance.online_state(MQTT_GUID) is None


def test_losing_our_own_socket_is_not_the_hood_going_offline():
    # The regression that matters: a dead broker connection must read as
    # "unknown", not as "the hood is offline".
    instance = _make_coordinator([MQTT_DEVICE])
    instance._mqtt_connected = False
    instance._last_seen[MQTT_GUID] = time.time() - 3600
    assert instance.online_state(MQTT_GUID) is None


def test_mqtt_poll_interval_does_not_follow_the_rest_interval():
    # For a legacy hood the poll is the only update path, so it stays at the
    # app's background cadence however slowly the REST safety net runs.
    instance = _make_coordinator([MQTT_DEVICE], scan_interval=30)
    assert instance._mqtt_poll_interval == const.MQTT_POLL_SECONDS
    instance.update_interval = __import__("datetime").timedelta(seconds=600)
    assert instance._mqtt_poll_interval == const.MQTT_POLL_SECONDS
    assert instance._mqtt_poll_interval >= 5.0


# -- two brokers, two answers -------------------------------------------


class _Link:
    """Stands in for one broker connection."""

    def __init__(self, connected: bool = True) -> None:
        self.connected = connected


LOCAL_OPTIONS = {const.CONF_MQTT_HOST: "192.168.1.10"}


def test_a_cloud_hood_is_unknown_when_only_the_lan_link_is_up():
    """A dead vendor link must not read as "this hood is offline".

    In a mixed fleet the LAN link keeps the coordinator "connected" on its
    own, so one global flag says the socket is fine while the broker this
    hood actually talks to is gone -- and its stale last report then looks
    like the hood went away.  There is no signal, which is ``None``.
    """
    instance = _make_coordinator([MQTT_DEVICE], options=dict(LOCAL_OPTIONS))
    instance._mqtt_connected = True
    instance._mqtt_links = {coordinator_module.MQTT_LOCAL: _Link(True)}
    instance._last_seen[MQTT_GUID] = time.time() - 3600
    assert instance.online_state(MQTT_GUID) is None


def test_a_local_hood_is_still_judged_on_its_own_reports():
    """The per-link guard must not swallow the answer it was asked for.

    Its own broker is up, so the usual threshold applies: recent report means
    online, a silent hood means offline -- not "unknown" just because the
    other link happens to be down.
    """
    instance = _make_coordinator([MQTT_DEVICE], options=dict(LOCAL_OPTIONS))
    instance._mqtt_connected = True
    instance._local_devices = {MQTT_GUID}
    instance._mqtt_links = {
        coordinator_module.MQTT_LOCAL: _Link(True),
        coordinator_module.MQTT_CLOUD: _Link(False),
    }
    instance._last_seen[MQTT_GUID] = time.time()
    assert instance.online_state(MQTT_GUID) is True
    instance._last_seen[MQTT_GUID] = time.time() - 3600
    assert instance.online_state(MQTT_GUID) is False


def test_a_local_hood_reads_unknown_when_its_own_link_dropped():
    instance = _make_coordinator([MQTT_DEVICE], options=dict(LOCAL_OPTIONS))
    instance._mqtt_connected = True
    instance._local_devices = {MQTT_GUID}
    instance._mqtt_links = {
        coordinator_module.MQTT_LOCAL: _Link(False),
        coordinator_module.MQTT_CLOUD: _Link(True),
    }
    instance._last_seen[MQTT_GUID] = time.time() - 3600
    assert instance.online_state(MQTT_GUID) is None


def test_details_report_the_link_the_hood_uses():
    instance = _make_coordinator([MQTT_DEVICE], options=dict(LOCAL_OPTIONS))
    instance._mqtt_connected = True
    instance._local_devices = {MQTT_GUID}
    instance._mqtt_links = {
        coordinator_module.MQTT_LOCAL: _Link(True),
        coordinator_module.MQTT_CLOUD: _Link(False),
    }
    assert instance.online_details(MQTT_GUID)["MQTT 已连接"] is True
    instance._local_devices = set()
    assert instance.online_details(MQTT_GUID)["MQTT 已连接"] is False


# -- REST/SSE devices ---------------------------------------------------


def test_rest_hood_uses_the_cloud_answer():
    instance = _make_coordinator([REST_DEVICE])
    instance._cloud_online[REST_GUID] = 1
    assert instance.online_state(REST_GUID) is True
    instance._cloud_online[REST_GUID] = 0
    assert instance.online_state(REST_GUID) is False


def test_rest_hood_is_unknown_before_the_first_answer():
    instance = _make_coordinator([REST_DEVICE])
    assert instance.online_state(REST_GUID) is None


def test_rest_hood_online_state_does_not_depend_on_the_socket():
    instance = _make_coordinator([REST_DEVICE])
    instance._mqtt_connected = False
    instance._cloud_online[REST_GUID] = 1
    assert instance.online_state(REST_GUID) is True


# -- diagnostics --------------------------------------------------------


def test_details_explain_the_mqtt_decision():
    instance = _make_coordinator([MQTT_DEVICE])
    instance._mqtt_connected = True
    instance._last_seen[MQTT_GUID] = time.time()
    details = instance.online_details(MQTT_GUID)
    assert details["通道"] == "mqtt"
    assert details["MQTT 已连接"] is True
    assert details["最近上报"] is not None
    assert str(const.OFFLINE_AFTER_POLLS) in details["判定"]


def test_details_explain_the_rest_decision():
    instance = _make_coordinator([REST_DEVICE])
    instance._cloud_online[REST_GUID] = 1
    details = instance.online_details(REST_GUID)
    assert details == {"通道": "rest", "云端状态码": 1}


def test_mixed_account_reports_each_device_on_its_own_channel():
    instance = _make_coordinator([MQTT_DEVICE, REST_DEVICE])
    instance._mqtt_connected = True
    instance._last_seen[MQTT_GUID] = time.time()
    instance._cloud_online[REST_GUID] = 0
    assert instance.online_state(MQTT_GUID) is True
    assert instance.online_state(REST_GUID) is False


# -- the countdown (command 144) -----------------------------------------


def _timing_coordinator(level: int = 6) -> Any:
    instance = _make_coordinator([MQTT_DEVICE])
    instance._mqtt = _RecordingMqtt()
    instance.data = {MQTT_GUID: {"workStatus": 1, "level": level}}
    return instance


def _frames(instance) -> list[bytes]:
    return instance._mqtt.published


def _decode_144(payload: bytes) -> tuple[int, int] | None:
    if len(payload) < 31 or payload[17] != mqtt.CMD_FAN_TIME:
        return None
    return payload[29], payload[30]


def test_the_countdown_carries_the_level_the_caller_passed():
    # The hood reports gear and countdown in separate frames, so a level read
    # back from coordinator data right after a gear change can be the previous
    # one.  An explicit level keeps command 144 from dragging the fan back.
    instance = _timing_coordinator(level=2)
    asyncio.run(instance.async_set_timing(MQTT_GUID, 30, level=6))
    frame = next(p for p in _frames(instance) if _decode_144(p))
    assert _decode_144(frame) == (6, 30)


def test_the_countdown_falls_back_to_the_reported_level():
    instance = _timing_coordinator(level=3)
    asyncio.run(instance.async_set_timing(MQTT_GUID, 15))
    frame = next(p for p in _frames(instance) if _decode_144(p))
    assert _decode_144(frame) == (3, 15)


def test_the_countdown_is_refused_while_the_hood_is_off():
    # Command 144 restarts the fan on the level it carries; with no level there
    # is nothing honest to send.
    instance = _timing_coordinator(level=0)
    with pytest.raises(coordinator_module.RokiApiError):
        asyncio.run(instance.async_set_timing(MQTT_GUID, 30, level=0))
    assert _frames(instance) == []


def test_the_countdown_clamps_to_the_app_range():
    instance = _timing_coordinator(level=2)
    asyncio.run(instance.async_set_timing(MQTT_GUID, 999))
    frame = next(p for p in _frames(instance) if _decode_144(p))
    assert _decode_144(frame) == (2, const.MAX_COUNTDOWN_MINUTES)


def test_the_countdown_rejects_a_value_the_byte_cannot_hold():
    # The coordinator clamps to the offered range; anything past the protocol's
    # own 255 must not be silently truncated by the encoder.
    instance = _timing_coordinator(level=2)
    with pytest.raises(ValueError):
        mqtt.encode_fan_command(
            instance._mqtt.app_guid, mqtt.CMD_FAN_TIME, level=2, minutes=300
        )


def test_the_countdown_polls_before_the_command():
    # AbsFan sends 130 before every command; the hood answers 131 and only then
    # accepts the 144.
    instance = _timing_coordinator(level=2)
    asyncio.run(instance.async_set_timing(MQTT_GUID, 10))
    commands = [p[17] for p in _frames(instance)]
    assert commands == [mqtt.CMD_FAN_POLL, mqtt.CMD_FAN_TIME]


def test_the_countdown_updates_the_optimistic_state():
    instance = _timing_coordinator(level=2)
    asyncio.run(instance.async_set_timing(MQTT_GUID, 45))
    assert instance.data[MQTT_GUID]["timing"] == 45


def test_the_countdown_is_refused_for_rest_devices():
    # The app calls set_air_fresh on IoT devices, which is not a countdown.
    instance = _make_coordinator([REST_DEVICE])
    instance._mqtt = _RecordingMqtt()
    with pytest.raises(coordinator_module.RokiApiError):
        asyncio.run(instance.async_set_timing(REST_GUID, 30))


# -- startup contract ----------------------------------------------------


def test_start_push_tracks_long_running_loops_as_background_tasks():
    # Regression: these loops never finish, so tracking them as regular tasks
    # made Home Assistant's bootstrap wait ~5 minutes for them on every start.
    instance = _make_coordinator([MQTT_DEVICE, REST_DEVICE])
    instance.async_start_push()
    assert "robam_roki sse" in instance.hass.background
    assert any(
        name.startswith("robam_roki mqtt") for name in instance.hass.background
    )
    assert instance.hass.foreground == 0


def test_start_push_is_idempotent():
    instance = _make_coordinator([MQTT_DEVICE, REST_DEVICE])
    instance.async_start_push()
    instance.async_start_push()
    assert instance.hass.background.count("robam_roki sse") == 1
    assert (
        sum(
            1
            for name in instance.hass.background
            if name.startswith("robam_roki mqtt")
        )
        == 1
    )


def test_coordinator_name_masks_the_account_phone():
    instance = RokiCoordinator(
        _FakeHass(),
        types.SimpleNamespace(title="13800000000"),
        _FakeClient(),
        [MQTT_DEVICE],
    )
    assert instance.name == "robam_roki 138****0000"
    assert "13800000000" not in instance.name


# -- polling scope -------------------------------------------------------


class _PollClient:
    """Records which devices the REST property endpoint is asked about."""

    user_id = "1234567890"
    # ``_persist_session`` compares these against the (empty) entry data.
    access_token = None
    token_type = None
    expires_at = None
    app_guid = None
    refresh_token = None

    def __init__(self, properties: dict[str, dict[str, Any]] | None = None) -> None:
        self.properties = properties or {}
        self.polls: list[str] = []

    async def async_get_properties(self, guid: str) -> dict[str, Any]:
        self.polls.append(guid)
        return dict(self.properties.get(guid, {}))

    async def async_get_online_state(self, guids: list[str]) -> dict[str, int]:
        return dict.fromkeys(guids, 1)


def _poll_coordinator(
    devices: list[dict[str, Any]],
    data: dict[str, dict[str, Any]],
    *,
    enable_sse: bool = True,
) -> Any:
    instance = _make_coordinator(devices)
    instance.client = _PollClient({guid: dict(props) for guid, props in data.items()})
    instance.data = {guid: dict(props) for guid, props in data.items()}
    instance.enable_sse = enable_sse
    return instance


def test_an_empty_client_never_writes_over_the_cached_session():
    """The offline start declines to write the session; nothing else may.

    A cold start whose login was refused leaves the client without a token, and
    the update that follows can still succeed -- the MQTT hoods answer over
    their own socket.  Persisting that empty session then drops the cached token
    the offline path deliberately preserved, and the next restart has to log in
    from scratch (or ask the user, if the password no longer works).
    """
    instance = _poll_coordinator([REST_DEVICE], {REST_GUID: {"power": 1}})
    instance.entry.data = {
        const.CONF_ACCESS_TOKEN: "cached-token",
        const.CONF_TOKEN_TYPE: "bearer",
        const.CONF_TOKEN_EXPIRES_AT: 1234.5,
    }
    writes: list[dict[str, Any]] = []
    instance.hass.config_entries = types.SimpleNamespace(
        async_update_entry=lambda entry, data: writes.append(data)
    )

    asyncio.run(instance._async_update_data())

    assert writes == []


def test_a_refreshed_session_is_still_written():
    """The guard above must not swallow the write it exists to allow."""
    instance = _poll_coordinator([REST_DEVICE], {REST_GUID: {"power": 1}})
    instance.entry.data = {const.CONF_ACCESS_TOKEN: "old", const.CONF_TOKEN_TYPE: None}
    instance.client.access_token = "fresh"
    instance.client.token_type = "bearer"
    writes: list[dict[str, Any]] = []
    instance.hass.config_entries = types.SimpleNamespace(
        async_update_entry=lambda entry, data: writes.append(data)
    )

    asyncio.run(instance._async_update_data())

    assert len(writes) == 1
    assert writes[0][const.CONF_ACCESS_TOKEN] == "fresh"


def test_a_rotated_refresh_token_is_written_back():
    """A new refresh token has to land in the entry, or the grant is lost.

    A refresh grant may hand back a fresh refresh token and retire the one it
    was given.  Keeping only the access token leaves the entry holding a dead
    grant, so the next start spends the password -- and a password changed
    since then forces a re-auth the rotated grant had made unnecessary.
    """
    instance = _poll_coordinator([REST_DEVICE], {REST_GUID: {"power": 1}})
    instance.entry.data = {
        const.CONF_ACCESS_TOKEN: "old",
        const.CONF_REFRESH_TOKEN: "cached-refresh",
    }
    instance.client.access_token = "fresh"
    instance.client.refresh_token = "rotated-refresh"
    writes: list[dict[str, Any]] = []
    instance.hass.config_entries = types.SimpleNamespace(
        async_update_entry=lambda entry, data: writes.append(data)
    )

    asyncio.run(instance._async_update_data())

    assert len(writes) == 1
    assert writes[0][const.CONF_REFRESH_TOKEN] == "rotated-refresh"


def test_an_absent_refresh_token_never_erases_the_cached_one():
    # A refresh answer without a new grant leaves the client without one; the
    # cached token is still the only way in after the next restart.
    instance = _poll_coordinator([REST_DEVICE], {REST_GUID: {"power": 1}})
    instance.entry.data = {
        const.CONF_ACCESS_TOKEN: "old",
        const.CONF_REFRESH_TOKEN: "cached-refresh",
    }
    instance.client.access_token = "fresh"
    instance.client.refresh_token = None
    writes: list[dict[str, Any]] = []
    instance.hass.config_entries = types.SimpleNamespace(
        async_update_entry=lambda entry, data: writes.append(data)
    )

    asyncio.run(instance._async_update_data())

    assert len(writes) == 1
    # The write carries the whole entry, so "not overwritten" is what to check.
    assert writes[0][const.CONF_REFRESH_TOKEN] == "cached-refresh"


def test_a_pushed_hood_is_not_polled_over_rest():
    # The REST endpoint only answers with the cloud's cache for MQTT hoods;
    # asking on every interval overwrote each fresh frame with a stale one.
    instance = _poll_coordinator(
        [MQTT_DEVICE, REST_DEVICE],
        {
            MQTT_GUID: {"workStatus": 1, "level": 2},
            REST_GUID: {"power": 1},
        },
    )
    asyncio.run(instance._async_update_data())
    assert MQTT_GUID not in instance.client.polls
    assert REST_GUID in instance.client.polls


def test_a_hood_that_never_reported_is_polled_once_to_seed_it():
    # Before the first frame lands the entities would read "unavailable"; one
    # poll gives them something to show -- but an empty answer must not blank
    # the device either.
    instance = _poll_coordinator([MQTT_DEVICE], {})
    data = asyncio.run(instance._async_update_data())
    assert instance.client.polls == [MQTT_GUID]
    assert MQTT_GUID not in data


def test_turning_push_off_falls_back_to_polling_every_device():
    instance = _poll_coordinator(
        [MQTT_DEVICE, REST_DEVICE],
        {MQTT_GUID: {"workStatus": 1}, REST_DEVICE["guid"]: {"power": 1}},
        enable_sse=False,
    )
    asyncio.run(instance._async_update_data())
    assert set(instance.client.polls) == {MQTT_GUID, REST_GUID}


def test_one_failed_poll_keeps_that_devices_previous_frame():
    other = {
        "guid": "R9700abcdef09999",
        "name": "烤箱9700",
        "dt": "R9700",
        "deviceSource": 1,
    }
    instance = _poll_coordinator(
        [REST_DEVICE, other],
        {REST_GUID: {"power": 1}, other["guid"]: {"power": 0}},
    )

    async def boom(guid: str) -> dict[str, Any]:
        if guid == other["guid"]:
            raise coordinator_module.RokiApiError("cloud down")
        return {"power": 1}

    instance.client.async_get_properties = boom
    data = asyncio.run(instance._async_update_data())
    assert data[other["guid"]] == {"power": 0}
    assert data[REST_GUID] == {"power": 1}


def test_the_sse_flag_is_not_waiting_for_the_first_event():
    instance = _make_coordinator([REST_DEVICE])
    instance._sse_connected = False
    instance._on_sse_open()
    assert instance._sse_connected is True


def test_a_slow_cloud_does_not_stack_online_refreshes():
    instance = _make_coordinator([REST_DEVICE])
    instance._online_task = None
    instance._schedule_online_refresh()
    instance._schedule_online_refresh()
    assert instance.hass.foreground == 1


# -- batched property polling -------------------------------------------


OTHER_REST = {
    "guid": "R9700abcdef09999",
    "name": "烤箱9700",
    "dt": "R9700",
    "deviceSource": 1,
}


class _BatchClient(_PollClient):
    """A poll client that also answers the batch form."""

    supports_batch = True

    def __init__(self, properties=None, batch=None, error=None):
        super().__init__(properties)
        self.batch = batch or {}
        self.error = error
        self.batch_calls: list[list[str]] = []

    async def async_get_properties_many(self, guids):
        self.batch_calls.append(list(guids))
        if self.error is not None:
            raise self.error
        return {
            guid: dict(value) for guid, value in self.batch.items() if guid in guids
        }


class _ExpiredClient(_BatchClient):
    """Every request, batched or not, reports an expired session."""

    def __init__(self) -> None:
        super().__init__(error=coordinator_module.RokiAuthError("HTTP 401"))

    async def async_get_properties(self, guid):
        self.polls.append(guid)
        raise coordinator_module.RokiAuthError("HTTP 401")


def _batch_coordinator(batch=None, error=None, data=None):
    devices = [REST_DEVICE, OTHER_REST]
    instance = _make_coordinator(devices)
    instance.client = _BatchClient(data or {}, batch=batch, error=error)
    instance.data = dict(data or {})
    return instance


def test_two_devices_are_asked_for_in_one_request():
    instance = _batch_coordinator(
        batch={REST_GUID: {"power": 1}, OTHER_REST["guid"]: {"power": 0}}
    )
    data = asyncio.run(instance._async_update_data())

    assert instance.client.batch_calls == [[REST_GUID, OTHER_REST["guid"]]]
    assert instance.client.polls == []  # no per-device request was needed
    assert data[REST_GUID] == {"power": 1}
    assert data[OTHER_REST["guid"]] == {"power": 0}


def test_a_partial_batch_only_re_asks_the_devices_it_missed():
    instance = _batch_coordinator(
        batch={REST_GUID: {"power": 1}},
        data={REST_GUID: {"power": 1}, OTHER_REST["guid"]: {"power": 0}},
    )
    data = asyncio.run(instance._async_update_data())

    assert instance.client.polls == [OTHER_REST["guid"]]
    assert data[REST_GUID] == {"power": 1}
    assert data[OTHER_REST["guid"]] == {"power": 0}
    assert instance._batch_unsupported is False


def test_a_cloud_that_ignores_the_list_falls_back_and_stays_fallen_back():
    # The endpoint answers for the first device only when the backend does not
    # understand a list; that must be detected once, not every interval.
    instance = _batch_coordinator(
        batch={},
        data={REST_GUID: {"power": 1}, OTHER_REST["guid"]: {"power": 0}},
    )
    data = asyncio.run(instance._async_update_data())

    assert instance._batch_unsupported is True
    assert set(instance.client.polls) == {REST_GUID, OTHER_REST["guid"]}
    assert data[REST_GUID] == {"power": 1}

    instance.client.polls.clear()
    asyncio.run(instance._async_update_data())
    assert len(instance.client.batch_calls) == 1  # not asked again
    assert set(instance.client.polls) == {REST_GUID, OTHER_REST["guid"]}


def test_a_rejected_batch_is_not_an_outage():
    instance = _batch_coordinator(
        error=coordinator_module.RokiApiError("bad request"),
        data={REST_GUID: {"power": 1}, OTHER_REST["guid"]: {"power": 0}},
    )
    data = asyncio.run(instance._async_update_data())

    assert instance._batch_unsupported is True
    assert data[REST_GUID] == {"power": 1}
    assert data[OTHER_REST["guid"]] == {"power": 0}


def test_a_batch_refused_for_auth_falls_back_instead_of_asking_for_a_reauth():
    # A 401/403 on the batched endpoint describes that request, not the account:
    # a gateway rejecting the list form looks exactly like it.  The per-device
    # calls are what decides whether the session expired -- raising
    # ConfigEntryAuthFailed from the batch started a reauth flow that could
    # never succeed and repeated on every reload.
    instance = _batch_coordinator(
        error=coordinator_module.RokiAuthError("HTTP 403: denied"),
        data={REST_GUID: {"power": 1}, OTHER_REST["guid"]: {"power": 0}},
    )
    data = asyncio.run(instance._async_update_data())

    assert instance._batch_unsupported is True
    assert set(instance.client.polls) == {REST_GUID, OTHER_REST["guid"]}
    assert data[REST_GUID] == {"power": 1}
    assert data[OTHER_REST["guid"]] == {"power": 0}


def test_an_expired_session_still_reaches_the_reauth_flow():
    # The fallback must not swallow a genuinely expired token: when the
    # per-device calls fail the same way, the auth failure is still raised.
    instance = _batch_coordinator(
        data={REST_GUID: {"power": 1}, OTHER_REST["guid"]: {"power": 1}},
    )
    instance.client = _ExpiredClient()

    with pytest.raises(coordinator_module.ConfigEntryAuthFailed):
        asyncio.run(instance._async_update_data())

    assert len(instance.client.batch_calls) == 1
    assert set(instance.client.polls) == {REST_GUID, OTHER_REST["guid"]}


class _UnreachableClient(_BatchClient):
    """Every request fails with a connection error, not an auth one."""

    def __init__(self) -> None:
        super().__init__(error=coordinator_module.RokiApiError("Connection error: refused"))

    async def async_get_properties(self, guid: str) -> dict[str, Any]:
        self.polls.append(guid)
        raise coordinator_module.RokiApiError("Connection error: refused")


def test_a_rest_only_fleet_still_fails_when_the_cloud_is_unreachable():
    """The documented edge of the cached start: it keeps the *local* data plane
    alive, and a REST/SSE-only account has none.  Raising keeps Home Assistant
    retrying with backoff; publishing an entry that can never show data would
    look like a working integration and hide the outage."""
    instance = _batch_coordinator()
    instance.client = _UnreachableClient()

    with pytest.raises(coordinator_module.UpdateFailed):
        asyncio.run(instance._async_update_data())


def test_an_mqtt_fleet_survives_the_same_outage():
    """The mirror case, so the rule above cannot be satisfied by failing
    everything: with one MQTT device present the coordinator stays successful
    and only the polled devices are dropped."""
    instance = _make_coordinator([MQTT_DEVICE])
    instance.client = _UnreachableClient()
    # Push off, so the hood is polled and the failed poll has to be absorbed.
    instance.enable_sse = False
    instance.data = {MQTT_GUID: {"fanLevel": 2}}

    data = asyncio.run(instance._async_update_data())

    assert data == {}


def test_one_device_is_never_batched():
    instance = _batch_coordinator(batch={REST_GUID: {"power": 1}})
    instance.devices = [REST_DEVICE]
    asyncio.run(instance._async_update_data())

    assert instance.client.batch_calls == []
    assert instance.client.polls == [REST_GUID]


# -- idle back-off ------------------------------------------------------

IDLE_STATE = {"workStatus": 0, "fanLevel": 0, "remainingTime": 0}
ACTIVE_STATE = {"workStatus": 2, "fanLevel": 2, "remainingTime": 0}


def _idle_coordinator(state=None, *, scan_interval=30, sse=True):
    """A REST-only coordinator whose cloud answers ``state`` every poll."""
    payload = dict(state or IDLE_STATE)
    instance = _batch_coordinator(
        batch={REST_GUID: payload, OTHER_REST["guid"]: dict(payload)},
    )
    instance.update_interval = datetime.timedelta(seconds=scan_interval)
    instance._sse_connected = sse
    return instance


def test_a_quiet_fleet_is_polled_less_often():
    # Two consecutive idle polls are what authorise the stretch; the first one
    # only records a strike, so a hood that flickers cannot make it oscillate.
    instance = _idle_coordinator()
    asyncio.run(instance._async_update_data())
    assert instance.update_interval == datetime.timedelta(seconds=30)

    asyncio.run(instance._async_update_data())
    assert instance.update_interval == datetime.timedelta(
        seconds=30 * const.IDLE_POLL_STRETCH_SSE
    )


def test_without_sse_the_stretch_is_shorter():
    # With pushes delivering changes the poll is a safety net; without them it
    # is the only source, so it may only be stretched half as far.
    instance = _idle_coordinator(sse=False)
    asyncio.run(instance._async_update_data())
    asyncio.run(instance._async_update_data())
    assert instance.update_interval == datetime.timedelta(
        seconds=30 * const.IDLE_POLL_STRETCH_PLAIN
    )


def test_a_running_hood_keeps_the_normal_interval():
    instance = _idle_coordinator(ACTIVE_STATE)
    for _ in range(4):
        asyncio.run(instance._async_update_data())
    assert instance.update_interval == datetime.timedelta(seconds=30)


def test_an_armed_countdown_keeps_the_normal_interval():
    # While a countdown is being watched the poll is what confirms the shut-off
    # actually happened, so it must not slow down.
    instance = _idle_coordinator()
    instance._countdowns[REST_GUID] = object()
    for _ in range(4):
        asyncio.run(instance._async_update_data())
    assert instance.update_interval == datetime.timedelta(seconds=30)


def test_the_fleet_coming_back_resumes_the_normal_interval():
    instance = _idle_coordinator()
    asyncio.run(instance._async_update_data())
    asyncio.run(instance._async_update_data())
    assert instance.update_interval > datetime.timedelta(seconds=30)

    instance.client.batch = {
        REST_GUID: dict(ACTIVE_STATE),
        OTHER_REST["guid"]: dict(ACTIVE_STATE),
    }
    asyncio.run(instance._async_update_data())
    assert instance.update_interval == datetime.timedelta(seconds=30)


def test_the_stretch_has_a_ceiling():
    # A user who already runs a slow interval must not end up slower than the
    # documented ceiling just because the fleet is idle.
    instance = _idle_coordinator(scan_interval=200)
    asyncio.run(instance._async_update_data())
    asyncio.run(instance._async_update_data())
    assert instance.update_interval == datetime.timedelta(
        seconds=const.IDLE_POLL_MAX_SECONDS
    )


# -- device index -------------------------------------------------------


def test_the_index_answers_every_lookup_without_walking_the_devices():
    instance = _make_coordinator([MQTT_DEVICE, REST_DEVICE])
    assert instance.device_ids == [MQTT_GUID, REST_GUID]
    assert instance.mqtt_device_ids == [MQTT_GUID]
    assert instance.is_rest_device(REST_GUID) is True
    assert instance.is_rest_device(MQTT_GUID) is False
    assert instance.is_rest_device("R0000unknown00000") is False
    assert instance.device_info_for(REST_GUID) is REST_DEVICE
    # An unknown guid still has to show up as itself, never as a real device.
    assert instance.device_info_for("R0000unknown00000") == {
        "guid": "R0000unknown00000",
        "name": "R0000unknown00000",
    }


def test_the_index_is_built_once_per_device_list():
    instance = _make_coordinator([MQTT_DEVICE, REST_DEVICE])
    index = instance._index()
    # Reading through the public API must not build a second index.
    assert instance.device_ids == [MQTT_GUID, REST_GUID]
    assert instance.mqtt_device_ids == [MQTT_GUID]
    assert instance.is_rest_device(REST_GUID) is True
    assert instance.device_info_for(MQTT_GUID) is MQTT_DEVICE
    assert instance._index() is index


def test_replacing_the_device_list_rebuilds_the_index():
    # A rescan swaps the list in; the cached index must not outlive it.
    instance = _make_coordinator([MQTT_DEVICE])
    first = instance._index()
    assert instance.mqtt_device_ids == [MQTT_GUID]
    instance.devices = [REST_DEVICE]
    assert instance._index() is not first
    assert instance.mqtt_device_ids == []
    assert instance.is_rest_device(REST_GUID) is True
    assert instance.device_info_for(MQTT_GUID)["name"] == MQTT_GUID


# -- publishing only real changes --------------------------------------


def test_a_healthy_snapshot_is_passed_through_without_a_copy():
    instance = _make_coordinator([REST_DEVICE])
    instance.data = {REST_GUID: {"level": 2}}
    snapshot = {REST_GUID: {"level": 2}}
    assert instance._debounce_empty_snapshots(snapshot) is snapshot


def test_an_empty_snapshot_is_still_held_during_the_grace_window():
    instance = _make_coordinator([REST_DEVICE])
    instance.data = {REST_GUID: {"level": 2}}
    held = instance._debounce_empty_snapshots({REST_GUID: {}})
    assert held == {REST_GUID: {"level": 2}}


def test_an_empty_snapshot_that_persists_is_accepted():
    instance = _make_coordinator([REST_DEVICE])
    instance.data = {REST_GUID: {"level": 2}}
    instance._empty_since = {
        REST_GUID: time.monotonic() - (const.COUNTDOWN_EMPTY_GRACE_SECONDS + 1)
    }
    assert instance._debounce_empty_snapshots({REST_GUID: {}}) == {REST_GUID: {}}
    assert REST_GUID not in instance._empty_since


def test_a_frame_that_repeats_the_state_is_not_published_again():
    instance = _make_coordinator([REST_DEVICE])
    data = {REST_GUID: {"level": 2, "working_status": 1}}
    instance.data = data
    instance._last_publish[REST_GUID] = time.monotonic()
    # The SSE stream and the 10 s MQTT poll both repeat the current snapshot;
    # normalisation makes "2" and 2 the same value.
    instance.async_apply(REST_GUID, {"level": "2", "working_status": "1"})
    assert instance.data is data


def test_a_repeated_frame_is_still_published_once_the_window_passes():
    # Dropping identical frames must not freeze the connectivity sensor's
    # "last report" attribute: once the silence window has passed, the repeated
    # frame is published and the attribute moves again.
    instance = _make_coordinator([REST_DEVICE])
    instance.data = {REST_GUID: {"level": 2}}
    window = instance._mqtt_poll_interval * const.OFFLINE_AFTER_POLLS
    instance._last_publish[REST_GUID] = time.monotonic() - (window + 1)

    instance.async_apply(REST_GUID, {"level": 2})
    assert instance.data[REST_GUID] == {"level": 2}
    assert instance._last_publish[REST_GUID] > time.monotonic() - 1


def test_a_frame_with_a_new_key_is_published_even_when_it_is_none():
    instance = _make_coordinator([REST_DEVICE])
    data = {REST_GUID: {"level": 2}}
    instance.data = data
    # A property that appears with a null value is news: prop() decides by
    # membership, not by truthiness.
    instance.async_apply(REST_GUID, {"timing": None})
    assert instance.data is not data
    assert "timing" in instance.data[REST_GUID]


def test_a_frame_with_a_changed_value_is_published():
    instance = _make_coordinator([REST_DEVICE])
    data = {REST_GUID: {"level": 2}}
    instance.data = data
    instance.async_apply(REST_GUID, {"level": 3})
    assert instance.data is not data
    assert instance.data[REST_GUID] == {"level": 3}


def test_a_first_frame_for_an_unknown_device_is_published():
    instance = _make_coordinator([REST_DEVICE])
    instance.data = {}
    instance.async_apply(REST_GUID, {"level": 2})
    assert instance.data == {REST_GUID: {"level": 2}}


# -- local broker --------------------------------------------------------


class _DialingMqtt:
    """Records the endpoint the loop dialled, then refuses to connect."""

    def __init__(self, app_guid: str, *, host: str, port: int) -> None:
        self.app_guid = app_guid
        self.dialled = (host, port)
        self.topics: set[str] = set()

    def add_topics(self, topics) -> None:
        self.topics = set(topics)

    async def async_start(self) -> None:
        raise mqtt.RokiMqttError("nothing is listening in this test")

    async def async_wait_connected(
        self, timeout: float = 0.0, *, give_up_after: int | None = None
    ) -> None:
        raise mqtt.RokiMqttError("nothing is listening in this test")

    async def async_stop(self) -> None:
        pass


class _AcceptingMqtt:
    """Starts cleanly and records how the loop waits for the socket."""

    def __init__(self, app_guid: str, *, host: str, port: int) -> None:
        self.app_guid = app_guid
        self.connected = False
        self.topics: set[str] = set()
        self.waits: list[tuple[float, int | None]] = []

    def add_topics(self, topics) -> None:
        self.topics = set(topics)

    async def async_start(self) -> None:
        pass

    async def async_wait_connected(
        self, timeout: float = 0.0, *, give_up_after: int | None = None
    ) -> None:
        self.waits.append((timeout, give_up_after))
        raise mqtt.RokiMqttError("recorded, then let the loop retry")

    async def async_stop(self) -> None:
        pass


def test_the_loop_redials_with_a_failure_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """The dial must give up on its own instead of waiting out the timeout.

    The client retries inside its own run loop and swallows every connection
    error, so a wait without a budget can only end at the timeout.  A LAN
    broker that refuses the connection then costs the full twenty seconds with
    every device still routed to a link that cannot answer.  The client is
    tested for honouring the budget; this pins that the loop asks for one --
    dropping the argument leaves every other test green.
    """
    instance = _make_coordinator(
        [MQTT_DEVICE], options={const.CONF_MQTT_HOST: "192.168.1.10"}
    )
    dialled: list[_AcceptingMqtt] = []

    def _factory(app_guid: str, *, host: str, port: int, on_message=None):
        client = _AcceptingMqtt(app_guid, host=host, port=port)
        dialled.append(client)
        return client

    real_sleep = asyncio.sleep

    async def _no_wait(_delay: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr(coordinator_module.asyncio, "sleep", _no_wait)
    monkeypatch.setattr(coordinator_module, "RokiMqttClient", _factory)

    async def _scenario() -> None:
        task = asyncio.create_task(instance._mqtt_loop(coordinator_module.MQTT_LOCAL))
        for _ in range(100):
            await real_sleep(0.01)
            if dialled and dialled[0].waits:
                break
        instance._stopping = True
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(_scenario())

    assert dialled and dialled[0].waits, "the loop never waited on the socket"
    timeout, give_up_after = dialled[0].waits[0]
    # Twenty seconds stays the outer limit for a broker that simply does not
    # answer; the budget is what keeps a refusal from costing all of it.
    assert timeout == 20
    assert give_up_after == 2


@pytest.mark.parametrize(
    ("options", "expected", "transport"),
    [
        (
            {},
            (const.DEFAULT_MQTT_HOST, const.DEFAULT_MQTT_PORT),
            coordinator_module.MQTT_CLOUD,
        ),
        (
            {const.CONF_MQTT_HOST: ""},
            (const.DEFAULT_MQTT_HOST, const.DEFAULT_MQTT_PORT),
            coordinator_module.MQTT_CLOUD,
        ),
        (
            {const.CONF_MQTT_HOST: "192.168.1.10", const.CONF_MQTT_PORT: 1884},
            ("192.168.1.10", 1884),
            coordinator_module.MQTT_LOCAL,
        ),
    ],
)
def test_async_start_push_dials_the_configured_broker(
    monkeypatch: pytest.MonkeyPatch,
    options: dict[str, Any],
    expected: tuple[str, int],
    transport: str,
) -> None:
    """The options reach the socket, not just the schema.

    A hood whose DNS points the vendor name at a local broker needs nothing
    from these options; one on another machine or port needs exactly this
    hand-off, and silently dialling the cloud instead would look like the
    hood being offline rather than a misconfiguration.
    """
    instance = _make_coordinator([MQTT_DEVICE], options=options)
    dialled: list[_DialingMqtt] = []

    def _factory(app_guid: str, *, host: str, port: int, on_message=None):
        client = _DialingMqtt(app_guid, host=host, port=port)
        dialled.append(client)
        return client

    monkeypatch.setattr(coordinator_module, "RokiMqttClient", _factory)

    async def _scenario() -> None:
        task = asyncio.create_task(instance._mqtt_loop(transport))
        for _ in range(100):
            await asyncio.sleep(0.01)
            if dialled:
                break
        instance._stopping = True
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(_scenario())

    assert dialled, "the MQTT loop never built a client"
    assert dialled[0].dialled == expected


def test_the_polling_summary_counts_only_the_devices_the_interval_asks_about():
    """Diagnostics must not claim a batch poll that never happens.

    The summary is how "why is the REST half quiet" gets answered from a dump.
    Counting against an empty snapshot reported every push-fed hood as a
    pending seed poll, so a fleet that is entirely MQTT came back with
    ``mode: batch`` and a polled count above zero while the interval in fact
    sent nothing to the cloud.
    """
    instance = _make_coordinator([MQTT_DEVICE])
    instance.client.supports_batch = True

    unseeded = instance.polling_summary()
    assert unseeded["polled_devices"] == 1
    assert unseeded["mode"] == "single"

    instance.data = {MQTT_GUID: {"power": 1}}
    seeded = instance.polling_summary()
    assert seeded["polled_devices"] == 0
    assert seeded["mode"].startswith("none")
    assert seeded["supports_batch"] is True


def test_the_polling_summary_reports_a_batch_only_while_it_is_used():
    instance = _make_coordinator([REST_DEVICE, {**REST_DEVICE, "guid": "R9700extra00000"}])
    instance.client.supports_batch = True
    assert instance.polling_summary()["mode"] == "batch"

    instance._batch_unsupported = True
    latched = instance.polling_summary()
    assert latched["mode"].startswith("per-device")
    assert latched["batch_unsupported"] is True


def test_the_local_broker_is_announced_once_however_often_the_loop_retries(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The "which broker" line belongs to setup, not to every attempt.

    A local broker that is simply not listening gets the loop's backoff, and at
    the capped delay that means an attempt every two minutes for as long as the
    outage lasts.  Logging the endpoint from inside the loop repeated the same
    sentence on every one of them, while the actual news -- the broker is down,
    the hood is not -- is the one line the retry never prints.
    """
    instance = _make_coordinator(
        [MQTT_DEVICE], options={const.CONF_MQTT_HOST: "192.168.1.10"}
    )
    dialled: list[_DialingMqtt] = []

    def _factory(app_guid: str, *, host: str, port: int, on_message=None):
        client = _DialingMqtt(app_guid, host=host, port=port)
        dialled.append(client)
        return client

    real_sleep = asyncio.sleep

    async def _no_wait(_delay: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr(coordinator_module.asyncio, "sleep", _no_wait)
    monkeypatch.setattr(coordinator_module, "RokiMqttClient", _factory)

    async def _scenario() -> None:
        task = asyncio.create_task(instance._mqtt_loop(coordinator_module.MQTT_LOCAL))
        for _ in range(500):
            await real_sleep(0)
            if len(dialled) >= 3:
                break
        instance._stopping = True
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    with caplog.at_level(logging.INFO):
        asyncio.run(_scenario())

    announcements = [
        record
        for record in caplog.records
        if "instead of the vendor broker" in record.getMessage()
    ]
    assert len(dialled) >= 3, "the loop did not retry"
    assert len(announcements) == 1
    assert "192.168.1.10" in announcements[0].getMessage()


def test_an_unreachable_broker_is_reported_once_at_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A dead broker has to leave a trace an ordinary log actually shows.

    The README tells the user the log explains a silent MQTT half, and a debug
    line is not that: custom-component debug logging is off by default, so the
    retry loop looked exactly like an integration doing nothing.  One warning
    naming the endpoint and the reason answers "why is the hood quiet", and the
    rest of the retries stay at debug so a long outage does not fill the log.
    """
    instance = _make_coordinator(
        [MQTT_DEVICE], options={const.CONF_MQTT_HOST: "192.168.1.10"}
    )
    dialled: list[_DialingMqtt] = []

    def _factory(app_guid: str, *, host: str, port: int, on_message=None):
        client = _DialingMqtt(app_guid, host=host, port=port)
        dialled.append(client)
        return client

    real_sleep = asyncio.sleep

    async def _no_wait(_delay: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr(coordinator_module.asyncio, "sleep", _no_wait)
    monkeypatch.setattr(coordinator_module, "RokiMqttClient", _factory)

    async def _scenario() -> None:
        task = asyncio.create_task(instance._mqtt_loop(coordinator_module.MQTT_LOCAL))
        for _ in range(500):
            await real_sleep(0)
            if len(dialled) >= 3:
                break
        instance._stopping = True
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    with caplog.at_level(logging.DEBUG):
        asyncio.run(_scenario())

    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and "is unavailable" in record.getMessage()
    ]
    assert len(dialled) >= 3, "the loop did not retry"
    assert len(warnings) == 1, [w.getMessage() for w in warnings]
    message = warnings[0].getMessage()
    assert "192.168.1.10" in message
    assert "nothing is listening in this test" in message


class _FlakyMqtt:
    """Connects on the attempts its pattern allows, refuses the rest."""

    pattern: tuple[bool, ...] = (True,)
    attempts = 0

    def __init__(self, app_guid: str, *, host: str, port: int) -> None:
        type(self).attempts += 1
        self.number = type(self).attempts
        self.allowed = (
            type(self).pattern[self.number - 1]
            if self.number <= len(type(self).pattern)
            else False
        )
        self.app_guid = app_guid
        self.dialled = (host, port)
        self.topics: set[str] = set()
        self.connected = self.allowed

    def add_topics(self, topics) -> None:
        self.topics = set(topics)

    def _refuse(self) -> mqtt.RokiMqttError:
        return mqtt.RokiMqttError(f"attempt {self.number} refused")

    async def async_start(self) -> None:
        if not self.connected:
            raise self._refuse()

    async def async_wait_connected(
        self, timeout: float = 0.0, *, give_up_after: int | None = None
    ) -> None:
        if not self.connected:
            raise self._refuse()

    async def async_publish(self, topic: str, payload: bytes) -> None:
        # The hood answers nothing here, so the connection "drops" after the
        # first poll and the loop goes back to the top to try again.
        self.connected = False

    async def async_stop(self) -> None:
        self.connected = False


def test_a_failure_after_a_working_connection_is_reported_again(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The warning re-arms, or a broker that dies later would go silent for good.

    Quieting the retries must not quiet the news: once a connection has worked,
    the next failure is a new fact about the install and deserves its own line.
    """
    _FlakyMqtt.pattern = (False, True)
    _FlakyMqtt.attempts = 0
    instance = _make_coordinator(
        [MQTT_DEVICE], options={const.CONF_MQTT_HOST: "192.168.1.10"}
    )
    dialled: list[_FlakyMqtt] = []

    def _factory(app_guid: str, *, host: str, port: int, on_message=None):
        client = _FlakyMqtt(app_guid, host=host, port=port)
        dialled.append(client)
        return client

    real_sleep = asyncio.sleep

    async def _no_wait(_delay: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr(coordinator_module.asyncio, "sleep", _no_wait)
    monkeypatch.setattr(coordinator_module, "RokiMqttClient", _factory)

    async def _scenario() -> None:
        task = asyncio.create_task(instance._mqtt_loop(coordinator_module.MQTT_LOCAL))
        for _ in range(500):
            await real_sleep(0)
            if len(dialled) >= 3:
                break
        instance._stopping = True
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    with caplog.at_level(logging.DEBUG):
        asyncio.run(_scenario())

    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and "is unavailable" in record.getMessage()
    ]
    assert len(dialled) >= 3, "the loop did not retry"
    # Refused, then connected, then refused again: the second refusal is new
    # news, so the warning comes back exactly once more.
    assert len(warnings) == 2, [w.getMessage() for w in warnings]
    assert "attempt 1 refused" in warnings[0].getMessage()
    assert "attempt 3 refused" in warnings[1].getMessage()
