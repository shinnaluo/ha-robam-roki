"""Device driver registry and factory for ROBAM / ROKI appliances."""

from __future__ import annotations

import logging
from typing import Any

from ..profiles import Profile, match_profile
from ..redact import mask_guid
from .base import BinarySensorSpec, RokiDeviceDriver, SensorSpec
from .generic import GenericDriver
from .hood import HoodDriver
from .profile import ProfileDriver
from .thermal import (
    MicrowaveDriver,
    OvenDriver,
    SteamOvenDriver,
    SterilizerDriver,
    ThermalCookerDriver,
)

_LOGGER = logging.getLogger(__name__)

# Registry mapping device category code (dc) to Driver classes
#
# The stove (RRQZ), dishwasher (RXWJ) and water purifier (RJSQ) are not listed:
# their telemetry is declared in custom_components/robam_roki/profiles/*.yaml
# and served by ProfileDriver.  A category that has neither a registration nor
# a profile falls back to GenericDriver, which exposes the raw properties.
DRIVER_REGISTRY: dict[str, type[RokiDeviceDriver]] = {
    "RYYJ": HoodDriver,
    "RZQL": SteamOvenDriver,
    "RZKY": SteamOvenDriver,
    "RDKX": OvenDriver,
    "RWBL": MicrowaveDriver,
    "RXDG": SterilizerDriver,
}


# Driver names a profile may use in "extends: python:<name>".  A profile
# inherits the named Python driver's entity specs the same way it inherits a
# YAML fragment, which is how a user can tweak a built-in driver for one model.
PYTHON_DRIVERS: dict[str, type[RokiDeviceDriver]] = {
    "hood": HoodDriver,
    "thermal": ThermalCookerDriver,
    "steam_oven": SteamOvenDriver,
    "oven": OvenDriver,
    "microwave": MicrowaveDriver,
    "sterilizer": SterilizerDriver,
    "generic": GenericDriver,
}


# Property keys a cooking appliance reports but a hood never does.  Used when
# the cloud omits ``dc`` (or sends a code we do not know) so the appliance still
# gets temperature telemetry instead of an empty generic device.
THERMAL_HINT_KEYS = (
    "workState",
    "setTemp",
    "targetTemp",
    "curTopTemp",
    "curButtomTemp",
    "remainTime",
    "doorOpen",
    "OvenTemp",
    "setOvenTemp",
    "steameOvenTemp",
)


def _cached_properties(coordinator: Any, device: dict[str, Any]) -> dict[str, Any]:
    """Properties already fetched by the coordinator, or an empty dict."""
    try:
        cached = (coordinator.data or {}).get(str(device.get("guid")), {})
    except (AttributeError, TypeError):
        return {}
    return cached if isinstance(cached, dict) else {}


def _match_device_profile(
    coordinator: Any, device: dict[str, Any]
) -> Profile | None:
    """The YAML profile describing this device, if any."""
    profiles = getattr(coordinator, "profiles", None)
    if not profiles:
        return None
    try:
        profile = match_profile(device, profiles)
        if profile is not None:
            _LOGGER.debug(
                "device %s (dc=%s dt=%s) matched profile %s",
                mask_guid(str(device.get("guid") or "")),
                device.get("dc") or "?",
                device.get("dt") or "?",
                getattr(profile, "id", "?"),
            )
        return profile
    except Exception as err:  # noqa: BLE001 - a bad profile must not break setup
        _LOGGER.warning(
            "profile matching failed for device %s: %s",
            mask_guid(str(device.get("guid") or "")),
            err,
        )
        return None


def _profile_driver(
    coordinator: Any, device: dict[str, Any], profile: Profile
) -> ProfileDriver:
    """Build the profile driver, inheriting a Python driver when asked."""
    base: RokiDeviceDriver | None = None
    python_base = getattr(profile, "python_base", None)
    if python_base:
        driver_cls = PYTHON_DRIVERS.get(python_base)
        if driver_cls is None:
            _LOGGER.warning(
                "profile %s: unknown python driver %r, profile-only driver used",
                profile.id,
                python_base,
            )
        else:
            base = driver_cls(coordinator, device)
    return ProfileDriver(coordinator, device, profile, base)


def _driver_cache(coordinator: Any) -> dict[tuple[str, str, str], tuple[Any, RokiDeviceDriver]] | None:
    """The per-coordinator driver cache, created on first use.

    Returning None disables caching: a coordinator that refuses new attributes
    (some tests use a bare object) simply builds a driver each time.
    """
    cache = getattr(coordinator, "_driver_cache", None)
    if isinstance(cache, dict):
        return cache
    cache = {}
    try:
        coordinator._driver_cache = cache
    except AttributeError:  # slots / frozen coordinator
        return None
    return cache


def _cache_key(device: dict[str, Any]) -> tuple[str, str, str] | None:
    guid = str(device.get("guid") or "")
    if not guid:
        return None
    return (
        guid,
        str(device.get("dc") or "").strip().upper(),
        str(device.get("dt") or "").strip().upper(),
    )


def get_driver_for_device(coordinator: Any, device: dict[str, Any]) -> RokiDeviceDriver:
    """Instantiate and return the appropriate driver for a device.

    A matching YAML profile wins over the built-in resolution: it is layered on
    top of a Python driver when the profile extends python:<name>, or replaces
    the built-in driver when it does not (a new, read-only category).  The
    profile never adds controls in P1.

    Otherwise the old rules apply: defaults to HoodDriver if dc is missing, or
    GenericDriver if dc is unlisted.
    Before giving up on an unknown/missing ``dc``, the cached properties are
    inspected: a hood reports ``level``, a cooking appliance reports
    ``workState``/``setTemp``/``curTopTemp``.

    Devices whose category identifies the driver (a built-in ``dc`` or a
    matching profile) are cached per ``(guid, dc, dt)``.  Every entity asks for
    its driver while it is being created, so a hood with 20 entities used to
    run the profile match 20 times per platform.  The entry is tied to the
    profile list object, so reloading profiles (which replaces the list)
    drops the whole cache on the next lookup.  Resolutions that fell back to
    the reported properties are never cached: that answer can change as soon
    as the appliance reports a temperature.
    """
    cache = _driver_cache(coordinator)
    key = _cache_key(device)
    profiles = getattr(coordinator, "profiles", None)
    cached = cache.get(key) if cache is not None and key is not None else None
    if cached is not None and cached[0] is profiles:
        return cached[1]

    driver, stable = _resolve_driver(coordinator, device)
    if cache is not None and key is not None and stable:
        cache[key] = (profiles, driver)
    return driver


def _resolve_driver(
    coordinator: Any, device: dict[str, Any]
) -> tuple[RokiDeviceDriver, bool]:
    """Build the driver; the flag says whether the answer is device-stable."""
    profile = _match_device_profile(coordinator, device)
    if profile is not None:
        return _profile_driver(coordinator, device, profile), True

    raw_dc = device.get("dc")
    dc = str(raw_dc).upper().strip() if raw_dc else ""
    driver_cls = DRIVER_REGISTRY.get(dc)
    if driver_cls is not None:
        return driver_cls(coordinator, device), True

    properties = _cached_properties(coordinator, device)
    if "level" in properties:
        driver_cls = HoodDriver
    elif any(key in properties for key in THERMAL_HINT_KEYS):
        driver_cls = ThermalCookerDriver
    else:
        driver_cls = GenericDriver if dc else HoodDriver
    return driver_cls(coordinator, device), False


__all__ = [
    "PYTHON_DRIVERS",
    "BinarySensorSpec",
    "GenericDriver",
    "HoodDriver",
    "MicrowaveDriver",
    "OvenDriver",
    "ProfileDriver",
    "RokiDeviceDriver",
    "SensorSpec",
    "SteamOvenDriver",
    "SterilizerDriver",
    "get_driver_for_device",
]
