"""Set up the ROBAM / ROKI cloud integration."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import RokiAuthError, RokiClient, RokiError, hash_password
from .startup import async_open_account, cold_start, session_update
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_APP_GUID,
    CONF_DEVICE_TOKEN,
    CONF_DEVICES,
    CONF_ENABLE_SSE,
    CONF_PASSWORD,
    CONF_PASSWORD_HASH,
    CONF_PHONE,
    CONF_REFRESH_TOKEN,
    CONF_SCAN_INTERVAL,
    CONF_TOKEN_EXPIRES_AT,
    CONF_TOKEN_TYPE,
    CONF_USER_ID,
    DEFAULT_ENABLE_SSE,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    PLATFORMS,
)
from .coordinator import RokiCoordinator
from .profiles import (
    SOURCE_BUILTIN,
    SOURCE_USER,
    FullProfile,
    load_profile_dir,
    resolve_extends,
)

_LOGGER = logging.getLogger(__name__)

#: ``async_setup`` registers the integration-wide services, but the integration
#: is configured through the UI only: YAML setup is rejected by this schema.
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

#: Profiles shipped with the integration; replaced on every update.
_BUILTIN_PROFILES_DIR = Path(__file__).parent / "profiles"
#: User profiles, relative to the Home Assistant configuration directory.
_USER_PROFILES_PATH = ("robam_roki", "profiles")
#: Everything the integration writes lives under this directory.
_ARTIFACT_ROOT = ("robam_roki",)
#: Drafts are the regenerable output of the learning flow, not user files.
_DRAFT_PATTERN = "draft-*.yaml"


@dataclass
class RokiRuntimeData:
    """Objects shared by the platforms."""

    client: RokiClient
    coordinator: RokiCoordinator
    options: dict[str, Any]


RokiConfigEntry = ConfigEntry


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Register the integration-wide services.

    Imported lazily so merely importing the package (as the offline tests do)
    does not require the Home Assistant service/notification modules.
    """
    from .services import async_setup_services

    await async_setup_services(hass)
    return True


def _load_profiles(hass: HomeAssistant) -> list[FullProfile]:
    """Load the built-in and user profiles and resolve their extends chains.

    Runs in the executor because it reads the filesystem.  The profile layer
    only ever logs and skips a broken file, and this function still guards the
    whole load, so adding a profile can never stop the integration from setting
    up.
    """
    builtin_dir = _BUILTIN_PROFILES_DIR
    user_dir = Path(hass.config.path(*_USER_PROFILES_PATH))
    try:
        builtin = load_profile_dir(builtin_dir, SOURCE_BUILTIN)
        user = load_profile_dir(user_dir, SOURCE_USER)
        resolved = resolve_extends([*builtin, *user])
    except Exception as err:  # noqa: BLE001 - profiles must never break setup
        _LOGGER.warning(
            "profiles: could not be loaded (%s); continuing without", err
        )
        return []
    # INFO on purpose: a user who put the directory in the wrong place can see
    # where the integration actually looked and that nothing was found there.
    user_label = str(user_dir) if user_dir.is_dir() else f"{user_dir} (missing)"
    _LOGGER.info(
        "profiles: builtin=%d user=%d (builtin=%s, user=%s)",
        len(builtin),
        len(user),
        builtin_dir,
        user_label,
    )
    return resolved


async def async_setup_entry(hass: HomeAssistant, entry: RokiConfigEntry) -> bool:
    """Set up one account."""
    _migrate_stored_password(hass, entry)
    session = async_get_clientsession(hass)
    client = RokiClient(
        session,
        entry.data.get(CONF_PHONE),
        entry.data.get(CONF_PASSWORD_HASH),
        password_is_hashed=True,
    )
    client.restore(
        access_token=entry.data.get(CONF_ACCESS_TOKEN),
        token_type=entry.data.get(CONF_TOKEN_TYPE),
        refresh_token=entry.data.get(CONF_REFRESH_TOKEN),
        expires_at=entry.data.get(CONF_TOKEN_EXPIRES_AT, 0.0),
        user_id=entry.data.get(CONF_USER_ID),
        device_token=entry.data.get(CONF_DEVICE_TOKEN),
        app_guid=entry.data.get(CONF_APP_GUID),
    )

    try:
        opened = await async_open_account(client, entry.data)
    except RokiAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except RokiError as err:
        # No cache to fall back to: nothing about this entry works without the
        # cloud, so let Home Assistant retry instead of publishing half an
        # integration.
        raise ConfigEntryNotReady(str(err)) from err

    if opened.offline:
        cached = cold_start(entry.data)
        cached_devices = len(cached.devices) if cached else 0
        _LOGGER.warning(
            "ROKI cloud is unreachable (%s); starting from the cached account "
            "(%d device(s), app_guid on file). The MQTT data plane keeps "
            "working, REST polls resume by themselves once the cloud answers",
            opened.reason,
            cached_devices,
        )
    else:
        data = session_update(entry.data, client, opened)
        if data is not None:
            hass.config_entries.async_update_entry(entry, data=data)

    devices: list[dict[str, Any]] = list(entry.data.get(CONF_DEVICES) or [])
    if not devices and not opened.offline:
        try:
            devices = [
                _device_to_dict(device)
                for device in await client.async_get_devices()
            ]
        except RokiAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except RokiError as err:
            raise ConfigEntryNotReady(str(err)) from err
        if not devices:
            raise ConfigEntryNotReady("No devices found on this account")
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_DEVICES: devices}
        )

    options = entry.options
    coordinator = RokiCoordinator(
        hass,
        entry,
        client,
        devices,
        scan_interval=int(options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)),
        enable_sse=bool(options.get(CONF_ENABLE_SSE, DEFAULT_ENABLE_SSE)),
        cold_start_offline=opened.offline,
    )

    coordinator.profiles = await hass.async_add_executor_job(_load_profiles, hass)

    # Surface fixable profile problems and the experimental-controls warning
    # as repair issues.  A failure here must never stop the setup.
    try:
        from . import repairs

        await repairs.async_refresh_issues(
            hass,
            coordinator,
            user_dir=Path(hass.config.path(*_USER_PROFILES_PATH)),
        )
    except Exception as err:  # noqa: BLE001 - repairs are advisory
        _LOGGER.debug("repairs: could not refresh issues: %s", err)

    await coordinator.async_config_entry_first_refresh()
    coordinator.async_start_push()

    entry.runtime_data = RokiRuntimeData(
        client=client,
        coordinator=coordinator,
        options=dict(entry.options),
    )
    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))

    await hass.config_entries.async_forward_entry_setups(
        entry, [Platform(platform) for platform in PLATFORMS]
    )
    return True


async def _async_entry_updated(hass: HomeAssistant, entry: RokiConfigEntry) -> None:
    """Reload when the user changes the options, ignore token updates."""
    runtime = getattr(entry, "runtime_data", None)
    if runtime is None:
        return
    if dict(entry.options) != runtime.options:
        await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: RokiConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(
        entry, [Platform(platform) for platform in PLATFORMS]
    )
    if unload_ok and hasattr(entry, "runtime_data") and entry.runtime_data:
        await entry.runtime_data.coordinator.async_stop_push()
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: RokiConfigEntry) -> None:
    """Delete what this integration generated and report what is left.

    A stale ``<config>/robam_roki/`` directory is not harmless: drafts are
    loaded as user profiles, so a half-finished experiment from an old install
    silently changes the behaviour of the next one.  Drafts are deleted here;
    hand-written profiles, fixtures and exports are the user's own files and
    are left alone, with a notification saying where they are.
    """
    root = Path(hass.config.path(*_ARTIFACT_ROOT))
    removed, leftover = await hass.async_add_executor_job(_remove_drafts, root)
    _LOGGER.info(
        "Removed %d generated draft(s); %d file(s) left under %s",
        removed,
        leftover,
        root,
    )
    if not leftover:
        return
    try:
        from homeassistant.components import persistent_notification

        persistent_notification.async_create(
            hass,
            f"集成已删除，并清掉了 {removed} 个自动生成的草稿。\n"
            f"`{root}` 下还留有 {leftover} 个文件（你自己写的 profile、"
            "fixtures 和 exports），它们不会再被读取，可以手动删除。",
            title="ROBAM ROKI 已卸载",
        )
    except Exception:  # noqa: BLE001 - a notification must not fail removal
        _LOGGER.debug("could not create the removal notification", exc_info=True)


def _remove_drafts(root: Path) -> tuple[int, int]:
    """Remove ``draft-*.yaml`` under ``root/profiles``; count what is left."""
    removed = 0
    profiles = root / "profiles"
    if profiles.is_dir():
        for path in sorted(profiles.glob(_DRAFT_PATTERN)):
            if not path.is_file():
                continue
            try:
                path.unlink()
            except OSError as err:
                _LOGGER.debug("could not remove %s: %s", path, err)
                continue
            removed += 1
    leftover = 0
    if root.is_dir():
        for path in root.rglob("*"):
            if path.is_file():
                leftover += 1
    return removed, leftover


def _migrate_stored_password(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Replace a plaintext password with the login digest (one-time, idempotent).

    Entries created before 0.7.0 kept the password in ``.storage``.  The digest
    is what the token endpoint expects anyway, so storing it removes the
    plaintext without adding a second format.
    """
    if CONF_PASSWORD not in entry.data:
        return
    data = dict(entry.data)
    plain = data.pop(CONF_PASSWORD, None)
    if plain and not data.get(CONF_PASSWORD_HASH):
        data[CONF_PASSWORD_HASH] = hash_password(str(plain))
    hass.config_entries.async_update_entry(entry, data=data)
    _LOGGER.debug("Migrated the stored password to its login digest")


def _device_to_dict(device: dict[str, Any]) -> dict[str, Any]:
    """Keep only the device fields the integration needs."""
    return {
        "guid": device["guid"],
        "name": device.get("name") or device["guid"],
        "dt": device.get("dt"),
        "dc": device.get("dc"),
        "deviceSource": device.get("deviceSource"),
        "isConnected": device.get("isConnected"),
    }
