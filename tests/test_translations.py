"""Every machine key the code hands Home Assistant has a translation.

Home Assistant does not fall back to anything readable when a translation is
missing: an entity shows its raw ``translation_key`` ("left_head_level"), an
ENUM sensor shows the raw state value ("delayed_off"), and a repair card shows
a blank title.  None of that is a crash, so nothing else in the suite would
notice -- these tests walk the specs the integration actually builds and check
each key against the three translation files.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

import custom_components.robam_roki.devices as devices_module
import custom_components.robam_roki.repairs as repairs_module
from custom_components.robam_roki.devices import get_driver_for_device
from custom_components.robam_roki.profiles import (
    SOURCE_BUILTIN,
    load_profile_dir,
    match_profile,
    resolve_extends,
)

COMPONENT = (
    Path(__file__).resolve().parents[1] / "custom_components" / "robam_roki"
)
TRANSLATIONS = {
    "strings.json": COMPONENT / "strings.json",
    "en.json": COMPONENT / "translations" / "en.json",
    "zh-Hans.json": COMPONENT / "translations" / "zh-Hans.json",
}

#: One device per driver the factory can pick: the hood, every thermal
#: category, the three categories served by a built-in YAML profile, and an
#: unknown category that falls back to the raw telemetry driver.
DEVICES = {
    "hood": {"dc": "RYYJ", "dt": "82-i1"},
    "steam_oven": {"dc": "RZQL"},
    "steam_oven_c98a": {"dc": "RZKY", "dt": "98AD3"},
    "oven": {"dc": "RDKX"},
    "microwave": {"dc": "RWBL"},
    "sterilizer": {"dc": "RXDG"},
    "stove": {"dc": "RRQZ"},
    "dishwasher": {"dc": "RXWJ"},
    "purifier": {"dc": "RJSQ"},
    "unknown": {"dc": "UNKNOWN"},
}

GUID = "TRANSLATIONDEVICE1"


def _translations() -> dict[str, dict[str, Any]]:
    return {
        name: json.loads(path.read_text(encoding="utf-8"))
        for name, path in TRANSLATIONS.items()
    }


def _builtin_profiles() -> list[Any]:
    return resolve_extends(
        load_profile_dir(COMPONENT / "profiles", SOURCE_BUILTIN)
    )


class _Coordinator:
    """Just enough coordinator for a driver to read the built-in profiles."""

    def __init__(self) -> None:
        self.device_profiles = _builtin_profiles()
        self.profiles = self.device_profiles

    def find_profile(self, device: dict[str, Any]) -> Any:  # pragma: no cover
        return None


def _specs() -> list[tuple[str, Any]]:
    """Every entity spec the integration can build, with its platform."""

    coordinator = _Coordinator()
    found: list[tuple[str, Any]] = []
    for label, device in DEVICES.items():
        driver = get_driver_for_device(
            coordinator, {"guid": GUID, **device}
        )
        for name in ("sensors", "binary_sensors"):
            for spec in getattr(driver, name)():
                found.append((label, spec))
    return found


def test_the_probe_actually_reaches_every_driver() -> None:
    """A key check is only worth it if the walk covers the real specs."""

    labels = {label for label, _ in _specs()}
    assert labels == set(DEVICES)
    keys = {spec.translation_key for _, spec in _specs() if spec.translation_key}
    assert len(keys) > 25


@pytest.mark.parametrize("filename", sorted(TRANSLATIONS))
def test_every_entity_translation_key_is_translated(filename: str) -> None:
    data = json.loads(TRANSLATIONS[filename].read_text(encoding="utf-8"))
    missing: list[str] = []
    for _, spec in _specs():
        key = getattr(spec, "translation_key", None)
        if not key:
            continue
        section = "binary_sensor" if spec.__class__.__name__.startswith("Binary") else "sensor"
        entry = data["entity"].get(section, {}).get(key)
        if not entry or not entry.get("name"):
            missing.append(f"{section}.{key}")
    assert missing == []


#: Platform modules that name an entity class of their own (a fan, a gear
#: selector, the online sensor) instead of taking a spec from a driver.  The
#: key they set is not reachable from ``_specs()``, so it is read from source.
PLATFORM_FILES = {
    "binary_sensor": "binary_sensor.py",
    "fan": "fan.py",
    "light": "light.py",
    "number": "number.py",
    "select": "select.py",
}


def _platform_keys() -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for section, filename in PLATFORM_FILES.items():
        source = (COMPONENT / filename).read_text(encoding="utf-8")
        found.extend(
            (section, key)
            for key in re.findall(r'_attr_translation_key = "([^"]+)"', source)
        )
    return found


@pytest.mark.parametrize("filename", sorted(TRANSLATIONS))
def test_every_entity_class_key_is_translated(filename: str) -> None:
    data = json.loads(TRANSLATIONS[filename].read_text(encoding="utf-8"))
    keys = _platform_keys()
    # Five platform entities exist today; a regex that starts matching nothing
    # would otherwise pass silently.
    assert len(keys) >= 5
    missing = [
        f'{section}.{key}'
        for section, key in keys
        if not data["entity"].get(section, {}).get(key, {}).get("name")
    ]
    assert missing == []


@pytest.mark.parametrize("filename", sorted(TRANSLATIONS))
def test_every_enum_option_has_a_state_label(filename: str) -> None:
    """An ENUM sensor with an untranslated option shows the raw code."""

    data = json.loads(TRANSLATIONS[filename].read_text(encoding="utf-8"))
    states = {
        key: entry.get("state", {})
        for key, entry in data["entity"]["sensor"].items()
    }
    missing: list[str] = []
    for _, spec in _specs():
        options = getattr(spec, "options", None)
        key = getattr(spec, "translation_key", None)
        if spec.__class__.__name__.startswith("Binary") or not options:
            continue
        labels = states.get(key or "", {})
        missing.extend(
            f"sensor.{key}.state.{option}"
            for option in options
            if option not in labels
        )
    assert missing == []


@pytest.mark.parametrize("filename", sorted(TRANSLATIONS))
def test_every_repair_issue_has_a_title(filename: str) -> None:
    data = json.loads(TRANSLATIONS[filename].read_text(encoding="utf-8"))
    issues = data["issues"]
    for issue in (
        repairs_module.ISSUE_PROFILE_PARSE,
        repairs_module.ISSUE_PROFILE_CONFLICT,
        repairs_module.ISSUE_UNVERIFIED,
    ):
        assert issues.get(issue, {}).get("title"), issue


def test_every_builtin_profile_and_category_is_probed() -> None:
    """A profile or category added later must not escape these checks.

    The walk above only proves something for the devices listed in ``DEVICES``:
    a new built-in profile with its own entity keys would silently fall outside
    it.  So every profile shipped in ``profiles/`` has to be matched by some
    probed device, and every category in the driver registry has to appear.
    """

    profiles = _builtin_profiles()
    matched_ids = set()
    for device in DEVICES.values():
        profile = match_profile({"guid": GUID, **device}, profiles)
        if profile is not None:
            matched_ids.add(profile.id)
    assert {profile.id for profile in profiles} - matched_ids == set()

    probed = {device.get("dc") for device in DEVICES.values()}
    assert set(devices_module.DRIVER_REGISTRY) - probed == set()
