"""Opening the account, and the cached start that survives a cloud outage.

Two halves of this integration fail differently when the internet is gone:

* the data plane of a hood is MQTT, and its credentials are derived from
  ``app_guid`` alone -- no token, no round trip.  With the broker reachable
  (locally, or because ``mqtt.myroki.com`` was redirected to it), the hood keeps
  working with nothing but the cached id;
* the REST half is the account API: the device list, ``user_id`` and the token
  all come from it.

On the first successful setup both are written into the config entry, so a
later start has everything the MQTT half needs.  The rules for using that cache
live here rather than in ``__init__`` so they can be tested without Home
Assistant: what counts as a usable cache, when a failure is a re-auth rather
than an outage, and which fields of the session are safe to persist.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .api import RokiAuthError, RokiClient, RokiError
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_APP_GUID,
    CONF_DEVICE_TOKEN,
    CONF_DEVICES,
    CONF_REFRESH_TOKEN,
    CONF_TOKEN_EXPIRES_AT,
    CONF_TOKEN_TYPE,
    CONF_USER_ID,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class ColdStart:
    """The part of an entry that can start without asking the cloud."""

    app_guid: str
    devices: tuple[Mapping[str, Any], ...]


@dataclass(frozen=True)
class Opened:
    """How the account was opened."""

    offline: bool
    #: Why the cloud was skipped; ``None`` when it answered.
    reason: str | None = None


def cold_start(data: Mapping[str, Any]) -> ColdStart | None:
    """The cached start state, or ``None`` when a start still needs the cloud.

    ``app_guid`` is required rather than merely useful: the MQTT client id, the
    username and the topic are all derived from it, so without it there is no
    local data plane to fall back to.  The device list is required for the same
    reason -- the entities are built from it, and a start with no devices would
    only look like a working entry.
    """
    app_guid = data.get(CONF_APP_GUID)
    devices = data.get(CONF_DEVICES) or ()
    if not app_guid or not devices:
        return None
    return ColdStart(app_guid=str(app_guid), devices=tuple(devices))


async def async_open_account(
    client: RokiClient, data: Mapping[str, Any]
) -> Opened:
    """Renew the session if needed, then report whether the cloud was reachable.

    ``async_ensure_token`` is deliberate rather than ``async_login``: it spends
    the refresh grant before the password, which keeps the stored digest cold
    and lets a session survive a password change on the account (see the note
    on that method).  Calling the password grant from here made every restart
    with an expired token a password login, and turned a changed password into
    a re-auth even though the refresh token still worked.

    A refused login is a different problem from an unreachable one: the first
    needs the user (``RokiAuthError``, which becomes the re-auth flow), the
    second only needs time -- and, with a cached account, does not have to stop
    the entry from starting at all.
    """
    try:
        if not client.token_valid:
            await client.async_ensure_token()
        if not client.user_id:
            await client.async_get_user()
        if not client.app_guid:
            await client.async_get_app_guid()
    except RokiAuthError:
        raise
    except RokiError as err:
        if cold_start(data) is None:
            raise
        return Opened(offline=True, reason=str(err))
    return Opened(offline=False)


def session_patch(
    data: Mapping[str, Any], client: RokiClient
) -> dict[str, Any]:
    """The entry data with the freshly issued session written over it.

    A locally invented ``app_guid`` is deliberately *not* persisted: the cloud
    routes pushes and authorises the MQTT client id by that id, so a wrong one
    would survive every subsequent start.  Everything else is what
    :meth:`RokiClient.restore` reads back.
    """
    return {
        **data,
        CONF_ACCESS_TOKEN: client.access_token,
        CONF_TOKEN_TYPE: client.token_type,
        CONF_REFRESH_TOKEN: client.refresh_token,
        CONF_TOKEN_EXPIRES_AT: client.expires_at,
        CONF_USER_ID: client.user_id,
        CONF_DEVICE_TOKEN: client.device_token,
        CONF_APP_GUID: (
            data.get(CONF_APP_GUID)
            if getattr(client, "app_guid_is_local", False)
            else client.app_guid
        ),
    }


def session_update(
    data: Mapping[str, Any], client: RokiClient, opened: Opened
) -> dict[str, Any] | None:
    """What to write back into the entry, or ``None`` to leave it alone.

    A cold start must never write: its client holds the *cached* session, and
    a failed login leaves ``access_token`` empty, so persisting it would wipe a
    refresh token that may still be good once the network returns.
    """
    if opened.offline:
        return None
    patched = session_patch(data, client)
    return patched if patched != dict(data) else None

