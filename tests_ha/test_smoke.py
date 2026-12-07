"""Smoke test against a real Home Assistant.

Nothing here talks to the cloud: every client call is replaced, so the test is
about the integration's own plumbing -- setup, entity creation, one command
through the service call path, and a clean unload.
"""

from __future__ import annotations

import pathlib
import shutil
import time

import pytest
from homeassistant.config_entries import ConfigEntryState
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.robam_roki import api
from custom_components.robam_roki.const import (
    CONF_APP_GUID,
    CONF_DEVICES,
    CONF_ENABLE_SSE,
    CONF_PASSWORD_HASH,
    CONF_PHONE,
    DOMAIN,
)

# The root ``pyproject.toml`` leaves pytest-asyncio in strict mode.
pytestmark = pytest.mark.asyncio

DEVICE = {
    "guid": "RYYJ0000000000AB",
    "name": "Kitchen Hood",
    "dt": "R8229",
    "dc": "RYYJ",
    "deviceSource": 1,
    "isConnected": True,
}

PROPERTIES = {"workStatus": 1, "level": 2, "lightStatus": 0, "timing": 20}


async def _setup(hass, monkeypatch, writes: list[dict], data=None) -> MockConfigEntry:
    async def fake_login(self) -> dict:
        self.access_token = "test-token"
        self.token_type = "bearer"
        self.refresh_token = "test-refresh"
        self.expires_at = time.time() + 3600
        self.user_id = "user-1"
        return {}

    async def fake_get_user(self, *, _ensure: bool = True) -> dict:
        self.user_id = "user-1"
        return {"id": "user-1", "nickName": "tester"}

    async def fake_app_guid(self) -> str:
        self.app_guid = "RKDRD00000000AB"
        self.app_guid_is_local = False
        return self.app_guid

    async def noop(self, **kwargs) -> None:
        return None

    async def fake_properties(self, device_id: str) -> dict:
        return dict(PROPERTIES)

    async def fake_online(self, device_ids: list[str]) -> dict:
        return {device_id: 1 for device_id in device_ids}

    async def fake_set_properties(self, device_id: str, body: dict) -> None:
        writes.append({"device_id": device_id, **body})

    monkeypatch.setattr(api.RokiClient, "async_login", fake_login)
    monkeypatch.setattr(api.RokiClient, "async_get_user", fake_get_user)
    monkeypatch.setattr(api.RokiClient, "async_get_app_guid", fake_app_guid)
    monkeypatch.setattr(api.RokiClient, "async_bind_app_guid", noop)
    monkeypatch.setattr(api.RokiClient, "async_get_properties", fake_properties)
    monkeypatch.setattr(api.RokiClient, "async_get_online_state", fake_online)
    monkeypatch.setattr(api.RokiClient, "async_set_properties", fake_set_properties)

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="tester",
        data=data
        if data is not None
        else {
            CONF_PHONE: "13800000000",
            CONF_PASSWORD_HASH: "5f4dcc3b5aa765d61d8327deb882cf99",
            CONF_APP_GUID: "RKDRD00000000AB",
            CONF_DEVICES: [dict(DEVICE)],
        },
        # Polling is the only source here; no push loop may start without a
        # broker/SSE endpoint to talk to.
        options={CONF_ENABLE_SSE: False},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_setup_creates_the_enum_sensor_and_unloads(hass, monkeypatch) -> None:
    writes: list[dict] = []
    entry = await _setup(hass, monkeypatch, writes)
    assert entry.state is ConfigEntryState.LOADED

    sensors = [
        state
        for state in hass.states.async_all("sensor")
        if state.entity_id.startswith("sensor.")
    ]
    # The hood reports workStatus 1 with a 20 minute timer: the ENUM sensor has
    # to publish the machine value, not a translated label.
    assert any(state.state == "delayed_off" for state in sensors), [
        (state.entity_id, state.state) for state in sensors
    ]

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_a_fan_command_reaches_the_client(hass, monkeypatch) -> None:
    writes: list[dict] = []
    entry = await _setup(hass, monkeypatch, writes)

    fans = hass.states.async_all("fan")
    assert fans, "no fan entity was created for the hood"
    # The fake reports the hood as running, so turn_on would be a no-op; turning
    # it off is the command that has to travel all the way to the property API.
    await hass.services.async_call(
        "fan",
        "turn_off",
        {"entity_id": fans[0].entity_id},
        blocking=True,
    )
    await hass.async_block_till_done()

    assert writes, "the fan command never reached the property API"
    assert writes[0]["device_id"] == DEVICE["guid"]
    assert any(
        value == 0 for key, value in writes[0].items() if key != "device_id"
    ), writes[0]

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_a_plaintext_password_is_migrated_without_a_reauth(
    hass, monkeypatch
) -> None:
    """0.6 entries stored the password; 0.7 must swap it in place."""

    writes: list[dict] = []
    entry = await _setup(
        hass,
        monkeypatch,
        writes,
        data={
            CONF_PHONE: "13800000000",
            "password": "secret",
            CONF_APP_GUID: "RKDRD00000000AB",
            CONF_DEVICES: [dict(DEVICE)],
        },
    )
    assert entry.state is ConfigEntryState.LOADED
    assert "password" not in entry.data, entry.data
    # md5("secret"), i.e. what the token endpoint expects.
    assert entry.data[CONF_PASSWORD_HASH] == "5ebe2294ecd0e0f08eab7690d2a6ee69"

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_removing_the_entry_deletes_only_the_drafts(
    hass, monkeypatch
) -> None:
    from custom_components.robam_roki import async_remove_entry

    root = pathlib.Path(hass.config.path("robam_roki"))
    profiles = root / "profiles"
    # The HA test harness points at a shared config dir; leave it as we found it.
    (profiles / "exports").mkdir(parents=True, exist_ok=True)
    draft = profiles / "draft-RYYJ-R8229.yaml"
    draft.write_text("match: {dc: RYYJ}\n", encoding="utf-8")
    handwritten = profiles / "kitchen.yaml"
    handwritten.write_text("match: {dc: RYYJ, dt: R8229}\n", encoding="utf-8")
    export = profiles / "exports" / "note.md"
    export.write_text("kept\n", encoding="utf-8")

    try:
        await async_remove_entry(
            hass, MockConfigEntry(domain=DOMAIN, title="tester")
        )

        assert not draft.exists(), "the generated draft should be gone"
        assert handwritten.exists(), "a hand-written profile must survive"
        assert export.exists(), "an export must survive"
    finally:
        shutil.rmtree(root, ignore_errors=True)


async def test_a_rest_hood_gets_no_countdown_entity(hass, monkeypatch) -> None:
    """The countdown command is unimplemented on this transport.

    The fake reports ``timing: 20``, so a driver that still declared the
    capability would create a slider that can only raise when moved.
    """
    writes: list[dict] = []
    entry = await _setup(hass, monkeypatch, writes)

    numbers = [
        state.entity_id
        for state in hass.states.async_all("number")
        if state.entity_id.startswith("number.")
    ]
    assert numbers == [], numbers

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_diagnostics_are_redacted_and_report_the_poll_mode(
    hass, monkeypatch
) -> None:
    """The download has to be safe to share in a bug report.

    This is the only place the real serialiser runs: the offline suite stubs
    Home Assistant away, so a key added here but missed by the redaction table
    would go unnoticed until a user pasted their diagnostics in public.
    """
    import json

    from custom_components.robam_roki.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    writes: list[dict] = []
    entry = await _setup(hass, monkeypatch, writes)

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    dumped = json.dumps(diagnostics, ensure_ascii=False, default=str)

    assert "13800000000" not in dumped
    assert "5f4dcc3b5aa765d61d8327deb882cf99" not in dumped
    assert "test-token" not in dumped
    # The polling decision is what a batch fallback looks like from the outside.
    assert diagnostics["coordinator"]["polling"]["mode"] in {
        "batch",
        "per-device",
        "per-device (batch refused, latched)",
        "single",
    }

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

