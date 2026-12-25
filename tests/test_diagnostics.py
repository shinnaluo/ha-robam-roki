"""Test diagnostics for the ROBAM / ROKI integration."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from custom_components.robam_roki.diagnostics import (
    async_get_config_entry_diagnostics,
    async_get_device_diagnostics,
)


@pytest.mark.asyncio
async def test_diagnostics_redacts_credentials():
    hass = MagicMock()

    coordinator = MagicMock()
    coordinator._sse_connected = True
    coordinator._mqtt_connected = False
    coordinator.enable_sse = True
    coordinator.devices = [
        {
            "guid": "R8229000000000000",
            "name": "油烟机",
            "dt": "R8229",
            "mac": "AA:BB:CC:DD:EE:FF",
            "deviceSource": 0,
            "deviceToken": "secret_device_token",
        }
    ]
    coordinator.data = {
        "R8229000000000000": {
            "workStatus": 1,
            "fanLevel": 2,
            "light": 0,
            "token": "sensitive_session_token",
        }
    }
    coordinator.polling_summary = lambda: {
        "mode": "per-device (batch refused, latched)",
        "supports_batch": True,
        "batch_unsupported": True,
        "polled_devices": 2,
    }

    entry = MagicMock()
    entry.title = "13800000000"
    entry.data = {
        "phone": "13800000000",
        "password": "secret_md5_password",
        "access_token": "secret_access_token",
        "refresh_token": "secret_refresh_token",
        "app_guid": "12345678901234567",
        "user_id": 99999,
        "devices": coordinator.devices,
    }
    entry.options = {
        "scan_interval": 30,
        "levels": "1,2,3",
        # Options are exported too: a credential-bearing option added later must
        # be masked exactly like the same key in entry.data.
        "password_hash": "secret_md5_digest",
    }
    entry.runtime_data = MagicMock()
    entry.runtime_data.coordinator = coordinator

    diag = await async_get_config_entry_diagnostics(hass, entry)

    # Validate that sensitive data in entry.data is redacted
    assert diag["entry"]["data"]["phone"] == "**REDACTED**"
    assert diag["entry"]["data"]["password"] == "**REDACTED**"
    assert diag["entry"]["data"]["access_token"] == "**REDACTED**"
    assert diag["entry"]["data"]["refresh_token"] == "**REDACTED**"
    assert diag["entry"]["data"]["app_guid"] == "**REDACTED**"
    assert diag["entry"]["data"]["user_id"] == "**REDACTED**"
    assert diag["entry"]["title"] == "138****0000"

    # Validate that entry.options goes through the same policy
    assert diag["entry"]["options"]["scan_interval"] == 30
    assert diag["entry"]["options"]["levels"] == "1,2,3"
    assert diag["entry"]["options"]["password_hash"] == "**REDACTED**"

    # Validate device masking
    sanitized_device = diag["devices"][0]
    assert "guid" not in sanitized_device
    assert sanitized_device["guid_masked"] == "R822...0000"
    assert sanitized_device["mac"] == "**REDACTED**"
    assert sanitized_device["deviceToken"] == "**REDACTED**"

    # Validate coordinator data masking
    assert "R8229000000000000" not in diag["coordinator"]["data"]
    assert "R822...0000" in diag["coordinator"]["data"]
    assert diag["coordinator"]["data"]["R822...0000"]["token"] == "**REDACTED**"
    assert diag["coordinator"]["data"]["R822...0000"]["fanLevel"] == 2

    # The polling decision is exported so a "batch refused" fallback is visible
    # in a user's diagnostics instead of being guessed from the logs.
    assert diag["coordinator"]["polling"]["batch_unsupported"] is True
    assert diag["coordinator"]["polling"]["mode"].startswith("per-device")


@pytest.mark.asyncio
async def test_diagnostics_reports_which_broker_the_mqtt_plane_dials():
    """ "Why is this still talking to the internet" must be answerable from the
    dump, so the effective endpoint is exported rather than inferred."""
    hass = MagicMock()
    coordinator = MagicMock()
    coordinator._sse_connected = False
    coordinator._mqtt_connected = True
    coordinator.enable_sse = False
    coordinator.devices = []
    coordinator.data = {}

    def _diag(options):
        entry = MagicMock()
        entry.title = "13800000000"
        entry.data = {}
        entry.options = options
        entry.runtime_data = MagicMock()
        entry.runtime_data.coordinator = coordinator
        return async_get_config_entry_diagnostics(hass, entry)

    vendor = (await _diag({"scan_interval": 60}))["coordinator"]
    assert vendor["mqtt_endpoint"] == {"host": "mqtt.myroki.com", "port": 1883}
    assert vendor["mqtt_local_override"] is False

    local = (
        await _diag({"mqtt_host": "192.168.1.10", "mqtt_port": 1884})
    )["coordinator"]
    assert local["mqtt_endpoint"] == {"host": "192.168.1.10", "port": 1884}
    assert local["mqtt_local_override"] is True


@pytest.mark.asyncio
async def test_diagnostics_says_when_the_entry_started_without_the_cloud():
    """A cold start leaves the REST half quiet on purpose; the dump must show
    that instead of looking like a broken poll."""
    hass = MagicMock()
    coordinator = MagicMock()
    coordinator._sse_connected = False
    coordinator._mqtt_connected = True
    coordinator.enable_sse = False
    coordinator.devices = []
    coordinator.data = {}

    entry = MagicMock()
    entry.title = "13800000000"
    entry.data = {}
    entry.options = {}
    entry.runtime_data = MagicMock()
    entry.runtime_data.coordinator = coordinator

    coordinator.cold_start_offline = False
    online = await async_get_config_entry_diagnostics(hass, entry)
    assert online["coordinator"]["cold_start_offline"] is False

    coordinator.cold_start_offline = True
    offline = await async_get_config_entry_diagnostics(hass, entry)
    assert offline["coordinator"]["cold_start_offline"] is True


@pytest.mark.asyncio
async def test_device_diagnostics():
    hass = MagicMock()
    coordinator = MagicMock()
    coordinator._sse_connected = False
    coordinator._mqtt_connected = True
    coordinator.enable_sse = False
    coordinator.devices = []
    coordinator.data = {}

    entry = MagicMock()
    entry.title = "ROBAM ROKI"
    entry.data = {}
    entry.options = {}
    entry.runtime_data = MagicMock()
    entry.runtime_data.coordinator = coordinator

    device_entry = MagicMock()
    device_entry.identifiers = {("robam_roki", "R8229000000000000")}
    device_entry.model = "R8229"
    device_entry.manufacturer = "ROBAM"
    device_entry.sw_version = "1.0.0"

    device_diag = await async_get_device_diagnostics(hass, entry, device_entry)

    assert "device_entry" in device_diag
    assert device_diag["device_entry"]["model"] == "R8229"
    assert device_diag["device_entry"]["identifiers"] == [("robam_roki", "R822...0000")]
