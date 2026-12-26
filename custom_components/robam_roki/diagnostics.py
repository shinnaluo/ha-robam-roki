"""Diagnostics support for the ROBAM / ROKI integration."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntry

from .const import (
    CONF_CLOUD_DEVICES,
    DEFAULT_MQTT_HOST,
    DEFAULT_MQTT_PORT,
    cloud_only_devices,
    mqtt_endpoint,
)
from .coordinator import RokiCoordinator, mask_phone
from .redact import REDACTED, SENSITIVE_KEYS, mask_guid, redact_secrets

# Kept as a public name for compatibility.  The policy itself lives in
# redact.py so the diagnostics export, the CLI bundle and the fixtures all use
# exactly one set of rules.
TO_REDACT = SENSITIVE_KEYS


def _mask_guid(guid: str | None) -> str | None:
    """Mask a hardware GUID keeping only model prefix and trailing chars."""
    return mask_guid(guid)


def _polling_summary(coordinator: Any) -> dict[str, Any]:
    """The coordinator's polling decision, tolerant of test doubles."""
    summary = getattr(coordinator, "polling_summary", None)
    if not callable(summary):
        return {}
    try:
        return dict(summary())
    except Exception:  # noqa: BLE001 - diagnostics must never fail the export
        return {}


def _mqtt_transports(coordinator: Any) -> dict[str, Any]:
    """How the MQTT devices are split between the LAN and vendor brokers.

    A fleet can be in two places at once: some hoods answer on the LAN broker,
    the rest still talk to the vendor.  Which is which is the first thing to
    check when one hood updates and another does not, so the dump states it per
    broker without naming the devices.
    """
    devices_for = getattr(coordinator, "mqtt_device_ids_for", None)
    if not callable(devices_for):
        return {}
    links = getattr(coordinator, "_mqtt_links", None) or {}
    summary: dict[str, Any] = {}
    for transport in ("local", "cloud"):
        try:
            devices = list(devices_for(transport))
        except Exception:  # noqa: BLE001 - diagnostics must never fail the export
            devices = []
        summary[transport] = {
            "devices": len(devices),
            "connected": transport in links,
        }
    return summary


def _masked_cloud_devices(options: Any) -> list[str]:
    """The pinned-to-vendor list, with the guids masked like everywhere else."""
    return [mask_guid(guid) or "unknown" for guid in sorted(cloud_only_devices(options))]


def _options_for_dump(options: Any) -> dict[str, Any]:
    """The options, with every raw guid in them masked first.

    ``cloud_devices`` is stored the way the user pinned it, as raw guids.
    Echoing the options as they are would put back exactly the values the rest
    of this export masks (devices are emitted as ``guid_masked``), in the one
    file users paste into public issues.  The list keeps its order and drops
    the blank entries the config uses to mean "no pin".
    """
    cleaned = dict(options or {})
    raw = cleaned.get(CONF_CLOUD_DEVICES)
    if raw is None:
        return redact_secrets(cleaned)
    if isinstance(raw, str):
        items: list[Any] = [raw]
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = [item for item in raw if str(item or "").strip()]
    else:
        items = []
    cleaned[CONF_CLOUD_DEVICES] = [mask_guid(str(item)) for item in items]
    return redact_secrets(cleaned)


def _sanitize_device_data(raw_device: dict[str, Any]) -> dict[str, Any]:
    """Sanitize raw device representation."""
    cleaned = dict(raw_device)
    if "guid" in cleaned:
        cleaned["guid_masked"] = _mask_guid(str(cleaned["guid"]))
        del cleaned["guid"]
    if "mac" in cleaned:
        cleaned["mac"] = REDACTED
    return redact_secrets(cleaned)


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator: RokiCoordinator = entry.runtime_data.coordinator

    # Sanitize devices first (guid -> guid_masked, mac -> REDACTED), then let
    # the shared redaction policy remove the remaining credential values.  The
    # order keeps the published fields identical to the previous implementation.
    entry_data = dict(entry.data)
    if "devices" in entry_data:
        entry_data["devices"] = [
            _sanitize_device_data(d) if isinstance(d, dict) else d
            for d in entry_data["devices"]
        ]
    entry_data = redact_secrets(entry_data)

    # Redact live coordinator cache
    sanitized_coordinator_data: dict[str, Any] = {}
    if coordinator.data:
        for guid, state in coordinator.data.items():
            masked_key = _mask_guid(guid) or "unknown"
            sanitized_coordinator_data[masked_key] = redact_secrets(state)

    # Sanitize known registered devices
    mqtt_host, mqtt_port = mqtt_endpoint(dict(entry.options))
    sanitized_devices = [
        _sanitize_device_data(d) for d in coordinator.devices
    ]

    return {
        "entry": {
            "title": mask_phone(entry.title),
            "data": entry_data,
            # Same policy as ``data``: today the options hold no credentials,
            # but a future option that does must not slip out unmasked.
            "options": _options_for_dump(entry.options),
        },
        "coordinator": {
            "sse_connected": coordinator._sse_connected,
            "mqtt_connected": coordinator._mqtt_connected,
            "enable_sse": coordinator.enable_sse,
            # Which broker the MQTT data plane dials, so a "why is this still
            # going to the internet" report can be answered from the dump.
            "mqtt_endpoint": {"host": mqtt_host, "port": mqtt_port},
            "mqtt_local_override": (mqtt_host, mqtt_port)
            != (DEFAULT_MQTT_HOST, DEFAULT_MQTT_PORT),
            # Set when the entry started from the cached account because the
            # cloud was unreachable: the answer to "why is the REST poll quiet".
            "cold_start_offline": bool(
                getattr(coordinator, "cold_start_offline", False)
            ),
            # Which broker each half of an MQTT fleet is on right now, and the
            # list of devices the user pinned to the vendor broker.
            "mqtt_transports": _mqtt_transports(coordinator),
            "mqtt_cloud_devices": _masked_cloud_devices(entry.options),
            "polling": _polling_summary(coordinator),
            "data": sanitized_coordinator_data,
        },
        "devices": sanitized_devices,
    }


async def async_get_device_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry, device: DeviceEntry
) -> dict[str, Any]:
    """Return diagnostics for a specific device."""
    diagnostics_data = await async_get_config_entry_diagnostics(hass, entry)
    diagnostics_data["device_entry"] = {
        "identifiers": [
            (domain, _mask_guid(ident))
            for domain, ident in device.identifiers
        ],
        "model": device.model,
        "manufacturer": device.manufacturer,
        "sw_version": device.sw_version,
    }
    return diagnostics_data
