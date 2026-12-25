"""Cold-start tests: what an entry can do when the cloud is unreachable.

Everything the MQTT data plane needs (``app_guid``, the device list) is already
in the config entry after the first setup, but the bootstrap used to insist on
a fresh login, so a hood behind a local broker still left the entry in
``ConfigEntryNotReady`` whenever the internet was down.  The rules that decide
this live in ``startup.py`` and are tested here without Home Assistant: what
counts as a usable cache, which failures are re-auths rather than outages, and
which writes must not happen during a cold start.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path

import pytest

COMPONENT = (
    Path(__file__).resolve().parents[1] / "custom_components" / "robam_roki"
)
PACKAGE = "robam_roki_coldstart_test"

_package = types.ModuleType(PACKAGE)
_package.__path__ = [str(COMPONENT)]
sys.modules[PACKAGE] = _package


def _load(name: str) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(
        f"{PACKAGE}.{name}", COMPONENT / f"{name}.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[f"{PACKAGE}.{name}"] = module
    spec.loader.exec_module(module)
    return module


# api and const first: startup imports them relatively, and a later reload
# would hand the test a second copy of the exception classes.
const = _load("const")
api = _load("api")
startup = _load("startup")

APP_GUID = "R8229000000000000"
DEVICES = [{"guid": "R8229000000000000", "name": "油烟机", "deviceSource": 0}]


def _data(**overrides):
    data = {
        const.CONF_APP_GUID: APP_GUID,
        const.CONF_DEVICES: list(DEVICES),
        const.CONF_ACCESS_TOKEN: "cached-token",
        const.CONF_REFRESH_TOKEN: "cached-refresh",
        const.CONF_USER_ID: "u1",
        const.CONF_TOKEN_TYPE: "bearer",
        const.CONF_TOKEN_EXPIRES_AT: 0.0,
        const.CONF_DEVICE_TOKEN: "devtoken",
    }
    data.update(overrides)
    return data


class _Client:
    """A RokiClient stand-in: records the calls, fails on demand."""

    def __init__(
        self,
        *,
        token_valid: bool = True,
        user_id: str | None = "u1",
        app_guid: str | None = APP_GUID,
        error: Exception | None = None,
        app_guid_is_local: bool = False,
    ) -> None:
        self.token_valid = token_valid
        self.user_id = user_id
        self.app_guid = app_guid
        self.app_guid_is_local = app_guid_is_local
        self.error = error
        self.calls: list[str] = []
        self.access_token: str | None = "cached-token"
        self.token_type: str | None = "bearer"
        self.refresh_token: str | None = "cached-refresh"
        self.expires_at: float = 0.0
        self.device_token: str = "devtoken"

    async def async_login(self) -> None:
        self.calls.append("login")
        if self.error:
            raise self.error
        self.token_valid = True
        self.access_token = "fresh-token"

    async def async_get_user(self) -> None:
        self.calls.append("user")
        if self.error:
            raise self.error
        self.user_id = "u1"

    async def async_get_app_guid(self) -> str:
        self.calls.append("app_guid")
        if self.error:
            raise self.error
        self.app_guid = APP_GUID
        return APP_GUID


def _open(client):
    return asyncio.run(startup.async_open_account(client, _data()))


# -- what counts as a usable cache ---------------------------------------


def test_a_cache_needs_the_app_guid_and_a_device_list():
    assert startup.cold_start(_data()) is not None
    # No app_guid: the MQTT client id and topic cannot be derived, so there is
    # nothing to fall back to.
    assert startup.cold_start(_data(**{const.CONF_APP_GUID: None})) is None
    # No devices: entities would be built from nothing.
    assert startup.cold_start(_data(**{const.CONF_DEVICES: []})) is None
    assert startup.cold_start(_data(**{const.CONF_DEVICES: None})) is None


def test_the_cached_start_keeps_the_device_dicts_as_they_are():
    cached = startup.cold_start(_data())
    assert cached is not None
    assert cached.app_guid == APP_GUID
    assert cached.devices[0]["name"] == "油烟机"


# -- opening the account -------------------------------------------------


def test_a_valid_session_needs_no_round_trip():
    client = _Client()
    opened = _open(client)
    assert opened.offline is False
    assert client.calls == []


def test_an_expired_token_logs_in_again():
    client = _Client(token_valid=False)
    opened = _open(client)
    assert opened.offline is False
    assert client.calls == ["login"]


def test_an_unreachable_cloud_starts_from_the_cache():
    client = _Client(
        token_valid=False, error=api.RokiApiError("Connection error: refused")
    )
    opened = _open(client)
    assert opened.offline is True
    assert "Connection error" in (opened.reason or "")
    assert client.calls == ["login"]


def test_an_unreachable_cloud_without_a_cache_still_fails():
    """A REST-only account (or one that never completed setup) cannot start."""
    client = _Client(token_valid=False, error=api.RokiApiError("Connection error"))
    with pytest.raises(api.RokiApiError):
        asyncio.run(
            startup.async_open_account(
                client, {const.CONF_APP_GUID: None, const.CONF_DEVICES: []}
            )
        )


def test_a_refused_login_is_a_reauth_even_with_a_cache():
    """Wrong credentials are the user's problem, not the network's: starting
    from the cache would hide a broken password behind a working hood."""
    client = _Client(token_valid=False, error=api.RokiAuthError("HTTP 401"))
    with pytest.raises(api.RokiAuthError):
        _open(client)


def test_a_missing_app_guid_is_asked_for_when_the_cloud_answers():
    client = _Client(app_guid=None)
    opened = _open(client)
    assert opened.offline is False
    assert client.calls == ["app_guid"]


def test_a_missing_app_guid_offline_is_a_cold_start_not_a_crash():
    client = _Client(
        app_guid=None,
        error=api.RokiApiError("Connection error: name not resolved"),
    )
    opened = _open(client)
    assert opened.offline is True


# -- what gets written back ---------------------------------------------


def test_an_online_start_persists_the_new_session():
    client = _Client(token_valid=False)
    opened = _open(client)
    data = startup.session_update(_data(), client, opened)
    assert data is not None
    assert data[const.CONF_ACCESS_TOKEN] == "fresh-token"


def test_a_cold_start_never_rewrites_the_session():
    """The cold-start client carries the cached (expired) session, and a failed
    login leaves its token empty -- persisting that would delete a refresh
    token that may still be good once the network is back."""
    client = _Client(
        token_valid=False, error=api.RokiApiError("Connection error: refused")
    )
    client.access_token = None
    opened = _open(client)
    assert opened.offline is True
    assert startup.session_update(_data(), client, opened) is None


def test_nothing_is_written_when_the_session_did_not_change():
    client = _Client()
    opened = _open(client)
    data = _data(**{const.CONF_DEVICE_TOKEN: "devtoken"})
    assert startup.session_update(data, client, opened) is None


def test_a_locally_invented_app_guid_is_never_persisted():
    client = _Client(app_guid="LOCAL000000000000", app_guid_is_local=True)
    # Something else changed, so there *is* a write to inspect: the invented
    # guid must not ride along into the entry.
    client.device_token = "rotated"
    opened = _open(client)
    data = startup.session_update(_data(), client, opened)
    assert data is not None
    assert data[const.CONF_DEVICE_TOKEN] == "rotated"
    assert data[const.CONF_APP_GUID] == APP_GUID


def test_a_cloud_issued_app_guid_replaces_the_cached_one():
    client = _Client(app_guid="R8300000000000000")
    opened = _open(client)
    data = startup.session_update(_data(), client, opened)
    assert data is not None
    assert data[const.CONF_APP_GUID] == "R8300000000000000"
