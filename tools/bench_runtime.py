"""Micro-benchmark for the coordinator and driver hot paths.

Development tool, not a gate: it prints numbers, never asserts on them, and
runs outside Home Assistant by borrowing the stubs tests/conftest.py installs.
Use it to compare a change against the previous revision:

    python tools/bench_runtime.py

Each figure is microseconds per call, measured without the network -- what it
shows is this integration's own CPU cost, which is what a poll, a pushed frame
or an entity state write adds on top of whatever the cloud and Home Assistant
already spend.
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from typing import Any
from collections.abc import Callable

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

import conftest  # noqa: E402  installs the Home Assistant stubs

conftest.install_ha_stubs()

from custom_components.robam_roki.api import normalize_properties  # noqa: E402
from custom_components.robam_roki.coordinator import RokiCoordinator  # noqa: E402
from custom_components.robam_roki.devices import (  # noqa: E402
    get_driver_for_device,
)
from custom_components.robam_roki.profiles import (  # noqa: E402
    load_profile_dir,
    resolve_extends,
)

#: A payload shaped like a real shadow snapshot: a few named properties plus
#: enough filler to make the per-key work visible.
PROPS: dict[str, Any] = {
    "working_status": 1,
    "workStatus": 2,
    "level": 3,
    "light": 1,
    "timing": 0,
    "cleanRequired": 0,
    "deviceOnline": 1,
    "faultCode": 0,
    "filterLife": 92,
    "totalWorkTime": 137,
    "runTime": 55,
} | {f"prop{index}": str(index) for index in range(40)}


class _Task:
    def done(self) -> bool:
        return True


class _Hass:
    def async_create_task(self, coro: Any) -> _Task:
        coro.close()
        return _Task()

    def async_create_background_task(self, coro: Any, name: str | None = None) -> _Task:
        coro.close()
        return _Task()


class _Entry:
    title = "bench"
    entry_id = "bench-entry"
    options: dict[str, Any] = {}
    data = {
        "access_token": "token",
        "token_type": "bearer",
        "token_expires_at": 1.0,
        "app_guid": "guid",
    }


class _Client:
    supports_batch = True
    access_token = "token"
    token_type = "bearer"
    expires_at = 1.0
    app_guid = "guid"
    app_guid_is_local = False
    user_id = "1234567890"

    async def async_get_properties_many(self, device_ids: list[str]) -> dict[str, Any]:
        return {guid: dict(PROPS) for guid in device_ids}

    async def async_get_properties(self, device_id: str) -> dict[str, Any]:
        return dict(PROPS)

    async def async_get_online_state(self, device_ids: list[str]) -> dict[str, int]:
        return dict.fromkeys(device_ids, 1)


def _devices(count: int) -> list[dict[str, Any]]:
    return [
        {
            "guid": f"R9700abcdef{index:05d}",
            "dc": "RYYJ",
            "dt": "R9700",
            "name": f"hood{index}",
            "deviceSource": 1,
        }
        for index in range(count)
    ]


def _coordinator(count: int = 4) -> RokiCoordinator:
    coordinator = RokiCoordinator(
        _Hass(), _Entry(), _Client(), _devices(count), scan_interval=30
    )
    # A coordinator built through its constructor already holds these; the
    # test stub base class does not, so fill in what the polling path reads.
    coordinator.hass = _Hass()
    coordinator.entry = _Entry()
    coordinator.data = {device["guid"]: dict(PROPS) for device in _devices(count)}
    return coordinator


def _time(call: Callable[[], Any], repeat: int) -> float:
    start = time.perf_counter()
    for _ in range(repeat):
        call()
    return (time.perf_counter() - start) / repeat * 1e6


def _line(label: str, value: float) -> None:
    print(f"  {label:<34}{value:7.2f} us")


def _poll_cost(coordinator: RokiCoordinator, repeat: int = 300) -> float:
    async def poll() -> None:
        await coordinator._async_update_data()

    loop = asyncio.new_event_loop()
    try:
        start = time.perf_counter()
        for _ in range(repeat):
            loop.run_until_complete(poll())
        return (time.perf_counter() - start) / repeat * 1e6
    finally:
        loop.close()


def main() -> None:
    coordinator = _coordinator(4)
    coordinator8 = _coordinator(8)

    print("coordinators (4 and 8 REST devices, 51 properties each)")
    _line("poll, one interval", _poll_cost(coordinator))
    _line("device_ids", _time(lambda: coordinator.device_ids, 200000))
    _line(
        "is_rest_device",
        _time(lambda: coordinator.is_rest_device("R9700abcdef00001"), 200000),
    )
    _line(
        "mqtt_device_ids (8 devices)",
        _time(lambda: coordinator8.mqtt_device_ids, 100000),
    )
    _line(
        "_fleet_is_idle",
        _time(lambda: coordinator._fleet_is_idle(coordinator.data), 100000),
    )
    _line(
        "_debounce_empty_snapshots",
        _time(lambda: coordinator._debounce_empty_snapshots(coordinator.data), 50000),
    )
    _line(
        "async_apply, identical frame",
        _time(lambda: coordinator8.async_apply("R9700abcdef00000", dict(PROPS)), 20000),
    )
    _line(
        "async_apply, changed frame",
        _time(
            lambda: coordinator8.async_apply("R9700abcdef00000", {"level": 4}), 20000
        ),
    )
    _line(
        "normalize_properties (51 keys)",
        _time(lambda: normalize_properties(PROPS), 50000),
    )

    profiles = resolve_extends(
        load_profile_dir(REPO / "custom_components/robam_roki/profiles", "builtin")
    )
    coordinator.profiles = profiles
    profile_driver = get_driver_for_device(
        coordinator,
        {"guid": "RRQZ000000000001", "dc": "RRQZ", "dt": "RRQZ", "name": "stove"},
    )
    hood = get_driver_for_device(coordinator, _devices(1)[0])

    print("drivers")
    _line(
        f"{type(profile_driver).__name__}.sensors()",
        _time(profile_driver.sensors, 20000),
    )
    _line(
        f"{type(profile_driver).__name__}.commands()",
        _time(profile_driver.commands, 20000),
    )
    _line(f"{type(hood).__name__}.sensors()", _time(hood.sensors, 20000))
    _line(
        f"{type(hood).__name__}.capabilities", _time(lambda: hood.capabilities, 50000)
    )

    spec = hood.sensors()[0]
    props = coordinator8.data["R9700abcdef00000"]
    _line(
        "one entity's value + attributes",
        _time(lambda: (spec.value_fn(props), spec.attrs_fn(props)), 20000),
    )


if __name__ == "__main__":
    main()
