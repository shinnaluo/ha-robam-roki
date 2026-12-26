"""Data coordinator for the ROBAM / ROKI integration."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    RokiApiError,
    RokiAuthError,
    RokiClient,
    RokiError,
    as_int,
    normalize_properties,
)
from .commands import UnverifiedCommandError
from .commands import execute as execute_command
from .countdown import (
    ADOPTED,
    CANCELLED,
    RESCHEDULED,
    SEND_OFF,
    Countdown,
    CountdownBook,
)
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_ALLOW_UNVERIFIED_CONTROLS,
    CONF_APP_GUID,
    CONF_COUNTDOWN_AUTO_OFF,
    CONF_REFRESH_TOKEN,
    CONF_TOKEN_EXPIRES_AT,
    CONF_TOKEN_TYPE,
    COUNTDOWN_COMMAND_GRACE_SECONDS,
    COUNTDOWN_EMPTY_GRACE_SECONDS,
    DEFAULT_ALLOW_UNVERIFIED_CONTROLS,
    DEFAULT_COUNTDOWN_AUTO_OFF,
    DEFAULT_MQTT_HOST,
    DEFAULT_MQTT_PORT,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    IDLE_POLL_MAX_SECONDS,
    IDLE_POLL_STRIKES,
    IDLE_POLL_STRETCH_PLAIN,
    IDLE_POLL_STRETCH_SSE,
    IDLE_WORK_STATUSES,
    LOCAL_PROBE_SECONDS,
    MAX_COUNTDOWN_MINUTES,
    MQTT_POLL_SECONDS,
    OFFLINE_AFTER_POLLS,
    may_use_local_broker,
    mqtt_endpoint,
)
from . import learn
from .coordinator_learn import LearnMixin
from .mqtt import (
    CMD_FAN_LEVEL,
    CMD_FAN_LIGHT,
    CMD_FAN_POLL,
    CMD_FAN_STATUS,
    CMD_FAN_TIME,
    GUID_LENGTH,
    TERMINAL_TYPE_APP,
    RokiMqttClient,
    RokiMqttError,
    decode_fan_message,
    encode_fan_command,
    topic_for,
)

_LOGGER = logging.getLogger(__name__)

_PHONE_RE = re.compile(r"(?<!\d)(1\d{2})\d{4}(\d{4})(?!\d)")


def mask_phone(value: str) -> str:
    """Mask a mainland phone number so logs and diagnostics stay anonymous."""
    return _PHONE_RE.sub(r"\1****\2", str(value))


#: MQTT property writes map onto dedicated command frames; the REST transport
#: writes the very same property through the cloud property API instead.
_MQTT_PROPERTY_COMMANDS: dict[str, int] = {
    "working_status": CMD_FAN_STATUS,
    "light_status": CMD_FAN_LIGHT,
}

#: The two brokers a device can be reached through.  ``local`` is the LAN
#: broker named in the options; ``cloud`` is always the vendor's.
MQTT_LOCAL = "local"
MQTT_CLOUD = "cloud"

#: Legacy hoods speak the fan frame protocol, which is what the poll frame
#: is.  Other categories reached over MQTT have no poll frame of their own
#: and are read from the reports they push.
HOOD_CATEGORY = "RYYJ"


class _DeviceIndex:
    """One pass over the device list, answering the questions the hot paths ask.

    ``device_ids`` was rebuilt as a fresh list on every access, and every lookup
    behind ``device_info_for`` re-walked the list; ``mqtt_device_ids`` walked it
    once per device, so a fleet of ``n`` devices cost ``n^2`` comparisons on
    each push frame.  The list is immutable for the life of a coordinator, so
    the answers belong in an index built once.
    """

    __slots__ = ("devices", "ids", "by_id", "rest_ids", "mqtt_ids")

    def __init__(self, devices: list[dict[str, Any]]) -> None:
        self.devices = devices
        self.ids: tuple[str, ...] = tuple(str(device["guid"]) for device in devices)
        self.by_id: dict[str, dict[str, Any]] = {
            str(device["guid"]): device for device in devices
        }
        # IoT/SSE devices (deviceSource == 1) use the REST write API.
        self.rest_ids: frozenset[str] = frozenset(
            guid
            for guid in self.ids
            if str(self.by_id[guid].get("deviceSource")) == "1"
        )
        self.mqtt_ids: tuple[str, ...] = tuple(
            guid for guid in self.ids if guid not in self.rest_ids
        )


class _DeviceTransport:
    """Bind the declarative executor to one device and its channel.

    The transport does the protocol translation and nothing else; choosing a
    command, optimistic state and the countdown policies belong to the
    coordinator (see async_execute).
    """

    def __init__(self, coordinator: RokiCoordinator, device_id: str) -> None:
        self._coordinator = coordinator
        self._device_id = device_id

    async def async_set_property(self, key: str, value: Any) -> None:
        coordinator = self._coordinator
        if coordinator.is_rest_device(self._device_id):
            try:
                await coordinator.client.async_set_properties(
                    self._device_id, {key: value}
                )
            except RokiApiError:
                if key != "light_status":
                    raise
                # The write API accepts both spellings; the old light helper
                # retried camelCase when snake_case was rejected.
                await coordinator.client.async_set_properties(
                    self._device_id, {"lightStatus": value}
                )
            return
        command = _MQTT_PROPERTY_COMMANDS.get(key)
        if command is None:
            raise RokiApiError(f"Unknown MQTT property command: {key}")
        await coordinator._async_mqtt_command(
            self._device_id, command, on=bool(value)
        )

    async def async_invoke(
        self, function: str, params: dict[str, Any]
    ) -> None:
        coordinator = self._coordinator
        if coordinator.is_rest_device(self._device_id):
            await coordinator.client.async_invoke(
                self._device_id, function, params
            )
            return
        try:
            command = int(function)
        except (TypeError, ValueError) as err:
            raise RokiApiError(
                f"Unsupported MQTT function: {function!r}"
            ) from err
        if command == CMD_FAN_LEVEL:
            await coordinator._async_mqtt_command(
                self._device_id,
                command,
                level=as_int(params.get("level"), 0),
            )
            return
        if command == CMD_FAN_TIME:
            await coordinator._async_mqtt_command(
                self._device_id,
                command,
                level=as_int(params.get("level"), 0),
                minutes=as_int(params.get("minutes"), 0),
            )
            return
        raise RokiApiError(f"Unsupported MQTT function: {function!r}")

    async def async_send_frame(self, command: int, body: bytes) -> None:
        coordinator = self._coordinator
        if coordinator.is_rest_device(self._device_id):
            raise RokiApiError(
                "Raw MQTT frames are not supported by REST devices"
            )
        # The link this device is routed to, not whichever link is up: a hood
        # whose DNS points at the LAN broker cannot be reached through the
        # vendor one, and a raw frame published there would report success
        # while nothing happens at the appliance.
        mqtt = coordinator._link_for(self._device_id)
        if mqtt is None:
            raise coordinator._mqtt_off_error()
        from .devices.base import MAX_MQTT_BODY_BYTES

        if len(body) > MAX_MQTT_BODY_BYTES:
            raise RokiApiError(
                f"raw command body exceeds {MAX_MQTT_BODY_BYTES} bytes"
            )
        source = str(getattr(mqtt, "app_guid", ""))
        if len(source) != GUID_LENGTH:
            raise RokiApiError(
                f"MQTT app guid must be {GUID_LENGTH} characters"
            )
        user_id = str(getattr(coordinator.client, "user_id", "") or "")
        # Frame layout: 17-byte source guid, command byte, terminal type,
        # 10-byte zero-padded user id, then the declarative body.
        payload = (
            source.encode("ascii")
            + bytes([int(command) & 0xFF, TERMINAL_TYPE_APP])
            + user_id.encode("utf-8")[:10].ljust(10, b"\x00")
            + bytes(body)
        )
        try:
            await mqtt.async_publish(topic_for(self._device_id), payload)
        except RokiMqttError as err:
            raise RokiApiError(str(err)) from err


# Command 144 carries the gear to run on, and the appliance applies it a
# little later.  If the user changes gear right after arming a timer, the
# timer's gear can land last and drag the fan back for a few seconds.  A
# single idempotent 134 re-assert fixes the flicker without touching 144.
COUNTDOWN_LEVEL_REASSERT_SECONDS = 2.5


# Kept as module-level names because the frame helpers are part of how the
# coordinator reads a payload; the implementation lives in learn.py.
IGNORED_LEARN_COMMANDS = learn.IGNORED_LEARN_COMMANDS
_device_from_topic = learn.device_from_topic
_snapshot_diff = learn.snapshot_diff


class RokiCoordinator(LearnMixin, DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Poll the hood properties and merge SSE pushes."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: RokiClient,
        devices: list[dict[str, Any]],
        *,
        scan_interval: int = DEFAULT_SCAN_INTERVAL,
        enable_sse: bool = True,
        cold_start_offline: bool = False,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} {mask_phone(entry.title)}",
            update_interval=timedelta(seconds=scan_interval),
            # Home Assistant 2026.2 warns -- and in tests raises -- when a
            # coordinator leans on the ContextVar instead of being handed the
            # entry; the old form stops working in 2026.8.
            config_entry=entry,
        )
        self.entry = entry
        self.client = client
        self.devices = devices
        self.enable_sse = enable_sse
        # True when the entry started from the cached account because the
        # cloud was unreachable.  Only the REST half is affected; it retries
        # the login on every poll, so the flag is informational.
        self.cold_start_offline = cold_start_offline

        self._sse_task: asyncio.Task[None] | None = None
        self._sse_connected = False
        # One link per broker: a fleet can be split between the LAN broker
        # and the vendor's, and each half needs its own connection, its own
        # subscriptions and its own poll loop.
        self._mqtt_tasks: dict[str, asyncio.Task[None]] = {}
        self._mqtt_links: dict[str, RokiMqttClient] = {}
        self._mqtt_connected = False
        # Devices the LAN broker has actually answered for during this run.
        # Memory only: it is an observation, not configuration.
        self._local_devices: set[str] = set()
        # When each device was last heard *on the LAN link*, which is the
        # evidence the probe reads -- what the vendor link heard says nothing
        # about the device being reachable at home.
        self._local_seen: dict[str, float] = {}
        # Categories already told that no poll frame is known for them, so a
        # five second loop cannot repeat the same line.
        self._no_poll_categories: set[str] = set()
        self._refresh_task: asyncio.Task[None] | None = None
        self._online_task: asyncio.Task[None] | None = None
        self._stopping = False
        # Wall clock (time.time) of the last inbound frame per device, used to
        # decide whether a hood has gone quiet.
        self._last_seen: dict[str, float] = {}
        # Monotonic clock of the last published snapshot per device, so a run of
        # identical frames cannot freeze the freshness attributes.
        self._last_publish: dict[str, float] = {}
        # Cloud-side online codes for REST/SSE devices, refreshed in step with
        # the coordinator interval.
        self._cloud_online: dict[str, int | None] = {}
        # Countdown state: a local deadline per device, plus the last positive
        # timing report used by the fallback path.
        self._countdowns: dict[str, Countdown] = {}
        self._last_positive_timing: dict[str, int] = {}
        self._fallback_strikes: dict[str, int] = {}
        # First time each device reported an empty snapshot (available debounce).
        self._empty_since: dict[str, float] = {}
        # Learning mode buffer; None when no session runs.  Memory only: a
        # reload drops it, which is exactly what the workflow asks for.
        self._learn: dict[str, Any] | None = None
        # Set once when the cloud answers none of the devices in a batched
        # property request; the rest of the run polls one device at a time.
        self._batch_unsupported = False
        # Idle back-off: consecutive polls that found the whole fleet quiet.
        self._idle_strikes = 0

    @property
    def _mqtt(self) -> RokiMqttClient | None:
        """The link a device uses when it has no link of its own.

        The cloud link wins, because a device stays on the vendor broker
        until the LAN broker proves it can reach it.  A coordinator built by
        a test -- or before the split -- can be handed a link directly, and
        that link is the fallback.
        """
        links = self.__dict__.get("_mqtt_links") or {}
        for transport in (MQTT_CLOUD, MQTT_LOCAL):
            link = links.get(transport)
            if link is not None:
                return link
        return self.__dict__.get("_mqtt_fallback")

    @_mqtt.setter
    def _mqtt(self, link: RokiMqttClient | None) -> None:
        self._mqtt_fallback = link

    @property
    def device_ids(self) -> list[str]:
        return list(self._index().ids)

    def _index(self) -> _DeviceIndex:
        """The device list, indexed once and rebuilt only if it is replaced.

        ``devices`` is assigned once in ``__init__`` and only read afterwards, so
        the identity of the list is a sound cache key: a coordinator that swaps
        in a new list (a rescan, or a test) gets a freshly built index.  The
        lookup tolerates a coordinator built with ``object.__new__``, which is
        how some tests skip the constructor.
        """
        devices = self.__dict__.get("devices") or []
        cached = self.__dict__.get("_device_index")
        if cached is not None and cached.devices is devices:
            return cached
        index = _DeviceIndex(devices)
        self._device_index = index
        return index

    def device_info_for(self, guid: str) -> dict[str, Any]:
        device = self._index().by_id.get(guid)
        return device if device is not None else {"guid": guid, "name": guid}

    def is_rest_device(self, guid: str) -> bool:
        """IoT/SSE devices (``deviceSource == 1``) use the REST write API."""
        return guid in self._index().rest_ids

    @property
    def mqtt_device_ids(self) -> list[str]:
        return list(self._index().mqtt_ids)

    # -- which broker a device talks to -------------------------------

    def _mqtt_transport(self, guid: str) -> str:
        """Which broker this device speaks to right now.

        REST/SSE devices never use MQTT at all, so they answer ``cloud`` and
        are ignored by the MQTT half.  An MQTT device only moves to the LAN
        broker once a probe on that broker was actually answered -- being
        listed in the options is not enough, because the hood can be out of
        the house, or simply not redirected.
        """
        if self.is_rest_device(guid):
            return MQTT_CLOUD
        options = getattr(self.entry, "options", None)
        if not may_use_local_broker(options, guid):
            return MQTT_CLOUD
        confirmed = self.__dict__.get("_local_devices") or ()
        return MQTT_LOCAL if guid in confirmed else MQTT_CLOUD

    def _link_for(self, guid: str) -> RokiMqttClient | None:
        """The live link that can reach this device, if any.

        A device is only reachable through the broker it is routed to.  Once
        a hood has been heard on the LAN broker its DNS points there, so the
        vendor broker cannot deliver a command to it any more: handing that
        command to whatever link happens to be up -- the vendor link in a
        mixed fleet, while the LAN link is being redialled -- would publish
        it where nothing listens and still report success.  Say there is no
        link instead, so the caller fails loudly and the state is not faked.

        The same holds in the other direction for a device the options pin
        to the vendor broker: while that link is down the LAN link is the
        only one left, and publishing a pinned hood's command there is just
        as quiet.  A device that is merely unproven still gets the try --
        its DNS may already have been redirected ahead of the probe.
        """
        links = self.__dict__.get("_mqtt_links") or {}
        transport = self._mqtt_transport(guid)
        link = links.get(transport)
        if link is not None:
            return link
        if transport == MQTT_LOCAL:
            return None
        fallback = self._mqtt
        if (
            fallback is not None
            and fallback is links.get(MQTT_LOCAL)
            and not may_use_local_broker(
                getattr(self.entry, "options", None), guid
            )
        ):
            # Only the LAN link is up, and this device is kept off it on
            # purpose: its DNS still points at the vendor broker, so the
            # publish would be accepted here and never read by the hood.
            return None
        return fallback

    def mqtt_device_ids_for(self, transport: str) -> list[str]:
        """The MQTT devices whose broker is ``transport`` right now."""
        return [
            guid
            for guid in self._index().mqtt_ids
            if self._mqtt_transport(guid) == transport
        ]

    def _wanted_transports(self) -> list[str]:
        """Which brokers hold at least one device that could use them."""
        options = getattr(self.entry, "options", None)
        mqtt_ids = self._index().mqtt_ids
        wanted: list[str] = []
        if any(may_use_local_broker(options, guid) for guid in mqtt_ids):
            wanted.append(MQTT_LOCAL)
        if any(self._mqtt_transport(guid) == MQTT_CLOUD for guid in mqtt_ids):
            # Pinned to the vendor broker, not proven on the LAN broker yet,
            # or no LAN broker configured: it has nowhere else to go.
            wanted.append(MQTT_CLOUD)
        return wanted

    def _ensure_cloud_link(self) -> None:
        """Start the vendor link once some device needs it.

        The vendor link is what a device falls back to when the LAN broker
        did not answer the probe, or stopped working afterwards, so it is
        started on demand rather than always -- a fully local fleet must not
        keep a connection to the vendor broker open just in case.
        """
        if self.__dict__.get('_stopping'):
            return
        if not self.mqtt_device_ids_for(MQTT_CLOUD):
            return
        tasks = self.__dict__.setdefault("_mqtt_tasks", {})
        if self._mqtt_task_running(MQTT_CLOUD):
            return
        tasks[MQTT_CLOUD] = self.hass.async_create_background_task(
            self._mqtt_loop(MQTT_CLOUD), f'{DOMAIN} mqtt cloud'
        )

    def _mqtt_task_running(self, transport: str) -> bool:
        """Whether a loop is still alive on this transport.

        The table is not a reliable answer on its own: the vendor link is
        cancelled on purpose once every device is local (see
        ``_prune_unused_links``), and a cancelled task stays in the table until
        it has actually unwound.  Reading the entry alone would then refuse to
        start the vendor link again, and a LAN broker that goes down later
        would leave its devices without any link at all -- silently, because
        the LAN loop keeps retrying and nothing else looks wrong.
        """
        task = (self.__dict__.get("_mqtt_tasks") or {}).get(transport)
        if task is None:
            return False
        done = getattr(task, "done", None)
        if callable(done) and done():
            return False
        cancelling = getattr(task, "cancelling", None)
        if callable(cancelling):
            with contextlib.suppress(RuntimeError):
                return not cancelling()
        return True

    def _link_is_up(self, transport: str) -> bool:
        """Whether the broker this device talks to has a live socket.

        The two links fail apart -- the vendor broker can be unreachable
        while the LAN broker is fine -- so "some link is up" is not the
        question worth asking about one device.
        """
        link = (self.__dict__.get("_mqtt_links") or {}).get(transport)
        if link is None:
            return False
        return bool(getattr(link, "connected", True))

    async def _async_resubscribe_cloud(self, moved: list[str]) -> None:
        """Point the live vendor link at the devices that just came back.

        Its topics were fixed when it dialled, and a hood only moves back to
        it later, when the LAN broker stopped answering.  Without this the
        link publishes commands the hood never answers, because its reports
        go to a topic nobody subscribed: the state freezes while every
        command still looks delivered.
        """
        link = (self.__dict__.get("_mqtt_links") or {}).get(MQTT_CLOUD)
        subscribe = getattr(link, "async_subscribe", None)
        if link is None or not moved or not callable(subscribe):
            return
        topics: set[str] = set()
        for guid in moved:
            topics.add(topic_for(guid))
            topics.add(topic_for(guid, broadcast=True))
        try:
            await subscribe(topics)
        except Exception as err:  # noqa: BLE001 - the fallback must still run
            _LOGGER.debug(
                "could not resubscribe the vendor link (%s): %s", MQTT_CLOUD, err
            )

    def _prune_unused_links(self) -> None:
        """Drop the vendor link once no device is left on it."""
        tasks = self.__dict__.get("_mqtt_tasks") or {}
        task = tasks.get(MQTT_CLOUD)
        if task is None:
            return
        try:
            current = asyncio.current_task()
        except RuntimeError:  # no running loop: nobody is the caller
            current = None
        if task is current:
            return
        if self.mqtt_device_ids_for(MQTT_CLOUD):
            return
        _LOGGER.debug('every MQTT device is on the LAN broker; closing the vendor link')
        task.cancel()

    # -- online state -----------------------------------------------------

    def online_state(self, device_id: str) -> bool | None:
        """Whether the hood is currently reachable, or ``None`` if unknown.

        The two transports answer this differently and are deliberately kept
        apart:

        * MQTT devices do not report connectivity anywhere, so the only signal
          is whether they answered the last polls.  When our own socket to
          that device's broker is down we have no signal at all and return
          ``None`` -- losing one broker is not the same as the hood being
          offline.
        * REST/SSE devices get a real answer from the cloud's online-state
          endpoint.
        """
        if self.is_rest_device(device_id):
            code = self._cloud_online.get(device_id)
            if code is None:
                return None
            # The code's exact meaning is unconfirmed, so anything non-zero
            # counts as reachable and the raw value stays in the attributes.
            return code != 0
        links = self.__dict__.get("_mqtt_links") or {}
        if links:
            # With more than one link on record the answer is per broker:
            # the vendor link being down says nothing about a hood that
            # talks to the LAN broker, and the reverse holds too.  One
            # flag for both would call that hood offline instead of
            # unknown, which is what this method exists to avoid.
            if not self._link_is_up(self._mqtt_transport(device_id)):
                return None
        elif not self._mqtt_connected:
            return None
        last_seen = self._last_seen.get(device_id)
        if last_seen is None:
            return None
        timeout = self._mqtt_poll_interval * OFFLINE_AFTER_POLLS
        return (time.time() - last_seen) <= timeout

    @property
    def _mqtt_poll_interval(self) -> float:
        """How often an MQTT hood is asked for its state.

        Fixed rather than derived from the REST scan interval: for a legacy
        device this poll *is* the update rate (the hood never pushes), so
        relaxing the REST interval must not slow it down.
        """
        return max(5.0, MQTT_POLL_SECONDS)

    def polling_summary(self) -> dict[str, Any]:
        """How the property endpoint is being asked, for diagnostics.

        The batched form is undocumented and cannot be verified without a live
        account, so the only way to tell "batch works here" from "the cloud
        refused it once and we fell back" is to publish the decision.
        """
        latched = bool(self.__dict__.get("_batch_unsupported"))
        supports = getattr(self.client, "supports_batch", False) is True
        # Against the live snapshot, not an empty one: a hood that already
        # pushed its state is not polled on this interval, and an empty
        # ``known`` made every MQTT hood look like a pending seed poll -- so a
        # push-only fleet reported ``mode: batch`` while the interval asked the
        # cloud about nothing at all.
        known = self.__dict__.get("data") or {}
        polled = sum(1 for guid in self.device_ids if self._should_poll(guid, known))
        if not polled:
            # Every device is fed by push: the interval has nothing to do, and
            # naming a batch mode here would be an outright false statement.
            mode = "none (push only)"
        elif not supports:
            mode = "per-device"
        elif latched:
            mode = "per-device (batch refused, latched)"
        elif polled > 1:
            mode = "batch"
        else:
            mode = "single"
        return {
            "mode": mode,
            "supports_batch": supports,
            "batch_unsupported": latched,
            "polled_devices": polled,
        }

    def online_details(self, device_id: str) -> dict[str, Any]:
        """Diagnostics explaining how :meth:`online_state` was decided."""
        if self.is_rest_device(device_id):
            return {
                "通道": "rest",
                "云端状态码": self._cloud_online.get(device_id),
            }
        last_seen = self._last_seen.get(device_id)
        return {
            "通道": "mqtt",
            "判定": f"超过 {OFFLINE_AFTER_POLLS} 轮未应答",
            "最近上报": (
                datetime.fromtimestamp(last_seen).isoformat()
                if last_seen
                else None
            ),
            "MQTT 已连接": (
                self._link_is_up(self._mqtt_transport(device_id))
                if (self.__dict__.get("_mqtt_links") or {})
                else self._mqtt_connected
            ),
        }

    # -- polling ----------------------------------------------------------

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        known = dict(self.data or {})
        targets = [
            guid for guid in self._index().ids if self._should_poll(guid, known)
        ]
        results = await self._async_fetch_properties(targets)

        data: dict[str, dict[str, Any]] = known
        auth_errors = 0
        other_errors: list[Exception] = []

        for guid, result in zip(targets, results, strict=True):
            if isinstance(result, RokiAuthError):
                auth_errors += 1
            elif isinstance(result, Exception):
                other_errors.append(result)
                _LOGGER.debug("Property query for %s failed: %s", guid, result)
            else:
                if not result and not self.is_rest_device(guid):
                    # A seed poll that came back empty tells us nothing; leaving
                    # the device unknown is better than blanking its entities.
                    continue
                data[guid] = result
                if self.is_rest_device(guid):
                    # REST polls are authoritative for these devices.
                    self.observe_report(guid, result)

        if targets and auth_errors == len(targets):
            raise ConfigEntryAuthFailed("ROKI session expired")
        if targets and len(other_errors) == len(targets):
            # Every poll failed.  Devices that report over MQTT are unaffected
            # by a REST outage, and DataUpdateCoordinator failure is global:
            # raising here would mark a hood that is pushing fine unavailable.
            # Refresh only the polled devices instead, and keep the coordinator
            # successful so the push-driven ones stay as they are.
            if not self.mqtt_device_ids:
                raise UpdateFailed(
                    f"Could not reach the ROKI cloud: {other_errors[0]}"
                )
            _LOGGER.debug(
                "All property polls failed (%s); serving pushed state only",
                other_errors[0],
            )
            for guid in targets:
                data.pop(guid, None)

        self._persist_session()
        self._schedule_online_refresh()
        self._apply_poll_interval(data)
        return data

    def _fleet_is_idle(self, data: dict[str, dict[str, Any]]) -> bool:
        """Whether every polled hood is off with nothing to watch.

        Only REST devices are considered: MQTT hoods are polled on their own
        fixed cadence and are unaffected by this decision.
        """
        rest_ids = self._index().rest_ids
        if not rest_ids:
            return False
        for guid in rest_ids:
            state = data.get(guid)
            if not state:
                return False
            if guid in self._countdowns:
                return False
            status = state.get("work_status", state.get("workStatus"))
            if str(status).lower() not in IDLE_WORK_STATUSES:
                return False
            timing = state.get("timing", state.get("remainingTime"))
            if timing not in (None, 0, "0"):
                return False
        return True

    def _apply_poll_interval(self, data: dict[str, dict[str, Any]]) -> None:
        """Stretch the poll interval while the whole fleet sits idle."""
        base = self.__dict__.get("_base_interval")
        if base is None:
            base = self.update_interval or timedelta(
                seconds=DEFAULT_SCAN_INTERVAL
            )
            self._base_interval = base
        if self._fleet_is_idle(data):
            self._idle_strikes += 1
        else:
            self._idle_strikes = 0

        if self._idle_strikes >= IDLE_POLL_STRIKES:
            stretch = (
                IDLE_POLL_STRETCH_SSE if self._sse_connected
                else IDLE_POLL_STRETCH_PLAIN
            )
            target = base * stretch
            ceiling = timedelta(
                seconds=max(IDLE_POLL_MAX_SECONDS, base.total_seconds())
            )
            target = min(target, ceiling)
        else:
            target = base

        if target != self.update_interval:
            _LOGGER.debug(
                "Poll interval %s -> %s (%s)",
                self.update_interval,
                target,
                "idle fleet" if target > base else "fleet active",
            )
            self.update_interval = target

    def _batch_polling_enabled(self) -> bool:
        """Whether the cloud is asked for all polled devices in one request."""
        if self.__dict__.get("_batch_unsupported"):
            return False
        return getattr(self.client, "supports_batch", False) is True

    async def _async_fetch_properties(
        self, targets: list[str]
    ) -> list[Any]:
        """One properties result per target, in order.

        Several devices are asked in a single ``property/latest`` call.  A
        backend that does not honour the list answers nothing (or only the
        first device); that is detected once, latched, and the rest of the
        session polls one device at a time, so an unsupported batch costs one
        extra request per Home Assistant run and never loses an update.
        """
        self.__dict__.setdefault("_batch_unsupported", False)
        if len(targets) > 1 and self._batch_polling_enabled():
            try:
                batch = await self.client.async_get_properties_many(targets)
            except RokiAuthError as err:
                # A 401/403 on the *batch* endpoint does not prove the account's
                # session is gone: a gateway can reject the list form while the
                # per-device endpoint answers fine.  Latch it like any other
                # refusal and let the per-device calls below decide whether the
                # token really expired -- raising auth failure from here
                # started a reauth flow that could never succeed.
                _LOGGER.debug(
                    "Batch property query was refused (%s); polling per device",
                    err,
                )
                self._batch_unsupported = True
                batch = {}
            except Exception as err:  # noqa: BLE001 - any refusal means "no batch"
                _LOGGER.debug(
                    "Batch property query failed (%s); polling per device", err
                )
                self._batch_unsupported = True
                batch = {}
            else:
                answered = [guid for guid in targets if guid in batch]
                if not answered:
                    _LOGGER.debug(
                        "The cloud ignores the batched deviceId list; "
                        "polling per device"
                    )
                    self._batch_unsupported = True
            missing = [guid for guid in targets if guid not in batch]
            fetched: dict[str, Any] = {}
            if missing:
                fetched = dict(
                    zip(
                        missing,
                        await asyncio.gather(
                            *(
                                self.client.async_get_properties(guid)
                                for guid in missing
                            ),
                            return_exceptions=True,
                        ),
                        strict=True,
                    )
                )
            return [
                batch[guid] if guid in batch else fetched.get(guid)
                for guid in targets
            ]

        return list(
            await asyncio.gather(
                *(self.client.async_get_properties(guid) for guid in targets),
                return_exceptions=True,
            )
        )

    def _should_poll(self, guid: str, known: dict[str, dict[str, Any]]) -> bool:
        """Whether the REST property endpoint is worth asking about ``guid``.

        IoT/SSE devices are polled on every interval: the poll is the only
        source of truth for them.  MQTT hoods push their state on the broker,
        while the same endpoint only answers with the cloud's cache, so polling
        them on a timer would overwrite every fresh frame with a stale one.
        They are polled once to seed the entities before the first frame lands,
        and continuously when push is switched off and the poll is all we have.
        """
        if self.is_rest_device(guid):
            return True
        return not self.enable_sse or not known.get(guid)

    def _schedule_online_refresh(self) -> None:
        """Refresh the cloud online codes in the background, one task at a time.

        The query is not worth delaying an update for, but an unguarded task per
        interval piles up whenever the cloud is slow (every request can take the
        full 30 s timeout).
        """
        current = getattr(self, "_online_task", None)
        if current is not None and not current.done():
            return
        self._online_task = self.hass.async_create_task(
            self._async_refresh_online_state()
        )

    async def _async_refresh_online_state(self) -> None:
        """Ask the cloud which REST/SSE devices are online.

        Fire-and-forget on the coordinator's own interval: a failure here only
        leaves the previous answer in place, and the sensor keeps reporting the
        last known state instead of flipping to unknown.
        """
        rest_ids = self._index().rest_ids
        if not rest_ids:
            return
        try:
            states = await self.client.async_get_online_state(list(rest_ids))
        except RokiError as err:
            _LOGGER.debug("Online state query failed: %s", err)
            return
        except Exception as err:  # noqa: BLE001 - never fail an untracked task
            _LOGGER.debug("Online state query crashed: %s", err)
            return
        finally:
            current = asyncio.current_task()
            if current is not None and getattr(self, "_online_task", None) is current:
                self._online_task = None
        for device_id, status in states.items():
            self._cloud_online[device_id] = status

    def _persist_session(self) -> None:
        """Store a refreshed token back into the config entry."""
        if not self.client.access_token:
            # A cold start whose login was refused holds an empty client, and
            # this runs after an update that only succeeded because the MQTT
            # hoods answered.  Writing that empty session over the cached one
            # would undo exactly what the offline path leaves alone.
            return
        updates: dict[str, Any] = {}
        if self.entry.data.get(CONF_ACCESS_TOKEN) != self.client.access_token:
            updates[CONF_ACCESS_TOKEN] = self.client.access_token
        if self.entry.data.get(CONF_TOKEN_TYPE) != self.client.token_type:
            updates[CONF_TOKEN_TYPE] = self.client.token_type
        if self.entry.data.get(CONF_TOKEN_EXPIRES_AT) != self.client.expires_at:
            updates[CONF_TOKEN_EXPIRES_AT] = self.client.expires_at
        if (
            self.client.app_guid
            and not getattr(self.client, "app_guid_is_local", False)
            and self.entry.data.get(CONF_APP_GUID) != self.client.app_guid
        ):
            updates[CONF_APP_GUID] = self.client.app_guid
        if (
            self.client.refresh_token
            and self.entry.data.get(CONF_REFRESH_TOKEN)
            != self.client.refresh_token
        ):
            # A refresh grant may hand back a new refresh token and retire
            # the one it was given.  Keeping only the access token would
            # leave the entry with a dead grant after the next restart, so
            # the next start would have to spend the password instead --
            # and a password changed since then would force a re-auth that
            # the rotated grant made unnecessary.
            updates[CONF_REFRESH_TOKEN] = self.client.refresh_token
        if updates:
            self.hass.config_entries.async_update_entry(
                self.entry, data={**self.entry.data, **updates}
            )

    # -- optimistic updates ----------------------------------------------

    def async_set_updated_data(self, data: Any) -> None:
        """Publish new data, debouncing transient empty snapshots."""
        super().async_set_updated_data(self._debounce_empty_snapshots(data))

    def _debounce_empty_snapshots(self, data: Any) -> dict[str, dict[str, Any]]:
        """Keep the previous properties during a short empty snapshot.

        The real-device log showed every entity becoming unavailable for about
        a second while the poll briefly returned nothing.  An empty snapshot is
        held for COUNTDOWN_EMPTY_GRACE_SECONDS; if it persists, it is accepted
        and the entities go unavailable as before.

        Only a snapshot that actually needs holding is rebuilt: the common case
        (every device reported) hands the incoming dict straight through, instead
        of copying it on every poll and every pushed frame.
        """
        incoming = data or {}
        previous_all = self.__dict__.get("data") or {}
        empty_since = self._state("_empty_since")
        now = time.monotonic()
        held: dict[str, dict[str, Any]] = {}
        for guid in self._index().ids:
            if incoming.get(guid):
                empty_since.pop(guid, None)
                continue
            previous = previous_all.get(guid) or {}
            if not previous:
                continue
            since = empty_since.setdefault(guid, now)
            if now - since < COUNTDOWN_EMPTY_GRACE_SECONDS:
                held[guid] = previous
            else:
                empty_since.pop(guid, None)
        if not held:
            return incoming if isinstance(incoming, dict) else dict(incoming)
        merged = dict(incoming)
        merged.update(held)
        return merged

    def async_apply(self, device_id: str, properties: dict[str, Any]) -> None:
        """Merge an optimistic state update into the coordinator data.

        A frame that carries nothing new is dropped: the SSE stream and the
        MQTT answer to every poll repeat the current snapshot, and publishing it
        again made every entity of the appliance recompute its state for
        identical values -- and rewrote the connectivity sensor's "last report"
        attribute, which is what put a row in the recorder every 10 s per hood.

        The drop is bounded, not permanent: an identical frame is published
        anyway once the last publish is older than the window in which a silent
        hood would be called offline, so the freshness attributes keep moving
        without carrying their own update rate.
        """
        now = time.monotonic()
        publishes = self._state("_last_publish")
        current = self.__dict__.get("data") or {}
        previous = current.get(device_id) or {}
        normalized = normalize_properties(properties)
        if previous and all(
            key in previous and previous[key] == value
            for key, value in normalized.items()
        ):
            last = publishes.get(device_id)
            if (
                last is not None
                and now - last < self._mqtt_poll_interval * OFFLINE_AFTER_POLLS
            ):
                return
        merged = {**previous, **normalized}
        updated = dict(current)
        updated[device_id] = merged
        publishes[device_id] = now
        self.async_set_updated_data(updated)

    def async_schedule_refresh(
        self, device_id: str | None = None, delay: float = 2.0
    ) -> None:
        """Refresh a moment after a command so the cloud state settles.

        MQTT devices report their new state on the broker, so polling them
        right away can overwrite it with a stale cloud cache value.
        """
        if device_id is not None and not self.is_rest_device(device_id):
            return
        if self._refresh_task is not None and not self._refresh_task.done():
            return

        async def _refresh() -> None:
            await asyncio.sleep(delay)
            await self.async_request_refresh()

        self._refresh_task = self.hass.async_create_task(_refresh())

    # -- commands ---------------------------------------------------------

    def allow_unverified_controls(self) -> bool:
        """Whether experimental (unverified) controls may be shown and sent."""
        entry = self.__dict__.get("entry")
        options = getattr(entry, "options", None) or {}
        return bool(
            options.get(
                CONF_ALLOW_UNVERIFIED_CONTROLS,
                DEFAULT_ALLOW_UNVERIFIED_CONTROLS,
            )
        )

    async def async_execute(
        self, device_id: str, capability: str, **kwargs: Any
    ) -> None:
        """Execute one capability through the declarative command table.

        Policy stays here: the countdown delegates to async_set_timing (its
        deadline, grace and auto-off behaviour is untouched), powering off
        cancels the countdown, and a gear change while a countdown runs
        schedules the single re-assert the real-device run needed.
        """
        if capability == "timing":
            await self.async_set_timing(
                device_id,
                int(kwargs.get("minutes", 0)),
                level=kwargs.get("level"),
            )
            return
        if capability == "power" and kwargs.get("on") is False:
            self.cancel_countdown(device_id)
        await self._async_execute_command(device_id, capability, **kwargs)
        if capability == "level" and kwargs.get("level") is not None:
            self._schedule_level_reassert(device_id, int(kwargs["level"]))

    async def _async_execute_command(
        self, device_id: str, capability: str, **kwargs: Any
    ) -> None:
        """Send the command frames only; callers own the state policy."""
        # devices imports this module, so the factory is imported lazily.
        from .devices import get_driver_for_device

        driver = get_driver_for_device(self, self.device_info_for(device_id))
        spec = driver.commands().get(capability)
        if spec is None:
            raise RokiApiError(
                f"{capability} is not supported by this device"
            )
        try:
            await execute_command(
                spec,
                _DeviceTransport(self, device_id),
                allow_unverified=self.allow_unverified_controls(),
                **kwargs,
            )
        except UnverifiedCommandError as err:
            raise RokiApiError(str(err)) from err

    async def async_set_power(self, device_id: str, on: bool) -> None:
        """Thin wrapper kept for callers that predate the executor."""
        await self.async_execute(device_id, "power", on=on)

    async def async_set_level(self, device_id: str, level: int) -> None:
        await self.async_execute(device_id, "level", level=level)

    async def _async_write_level(self, device_id: str, level: int) -> None:
        """Send a gear command without scheduling another re-assert."""
        await self._async_execute_command(device_id, "level", level=level)

    def _schedule_level_reassert(self, device_id: str, level: int) -> None:
        """Re-assert the gear once when a countdown is armed."""
        if not self.countdown_active(device_id):
            return
        store = self._state("_level_reassert")
        previous = store.pop(device_id, None)
        if previous is not None:
            previous.cancel()
        store[device_id] = self.hass.async_create_task(
            self._reassert_level_later(device_id, level)
        )

    async def _reassert_level_later(self, device_id: str, level: int) -> None:
        await asyncio.sleep(COUNTDOWN_LEVEL_REASSERT_SECONDS)
        if not self.countdown_active(device_id):
            return
        properties = (self.__dict__.get("data") or {}).get(device_id) or {}
        if as_int(properties.get("workStatus"), 0) != 1:
            return
        if as_int(properties.get("level"), -1) == level:
            return
        try:
            await self._async_write_level(device_id, level)
        except RokiError as err:
            _LOGGER.debug("gear re-assert for %s failed: %s", device_id, err)

    async def async_set_light(self, device_id: str, on: bool) -> None:
        """Thin wrapper kept for callers that predate the executor."""
        await self.async_execute(device_id, "light", on=on)

    async def async_set_timing(
        self, device_id: str, minutes: int, *, level: int | None = None
    ) -> None:
        """Set (or clear) the countdown in minutes.

        Command 144 always carries the level to run on, and the app sends the
        level the hood is currently on, so the countdown survives the command
        instead of restarting the fan at another gear.  A minutes value of 0
        cancels the countdown, exactly like the app's confirm dialog.

        ``level`` should be passed by callers that just issued a gear change:
        the hood reports gear and countdown in separate frames, so reading the
        level back from coordinator data right after a change can return the
        previous gear and silently drag the fan back to it.
        """
        minutes = max(0, min(MAX_COUNTDOWN_MINUTES, int(minutes)))
        if self.is_rest_device(device_id):
            # The app calls set_air_fresh on IoT devices, which looks like a
            # ventilation helper rather than a countdown; not implemented until
            # it can be verified on real hardware.
            raise RokiApiError(
                "Countdown is not supported for this device model"
            )
        if level is None:
            level = self._current_level(device_id)
        if level <= 0:
            raise RokiApiError(
                "The hood must be running before a countdown can be set"
            )
        await self._async_mqtt_command(
            device_id, CMD_FAN_TIME, level=level, minutes=minutes
        )
        self.async_apply(device_id, {"timing": minutes})
        self._arm_countdown(device_id, minutes)

    def _current_level(self, device_id: str) -> int:
        properties = (self.data or {}).get(device_id) or {}
        return as_int(properties.get("level"), 0)

    # -- countdown (local deadline + auto-off) ----------------------------

    def _now(self) -> datetime:
        return datetime.now(UTC)

    def _state(self, name: str) -> dict[str, Any]:
        """Return a lazily created state store.

        Some tests build the coordinator with object.__new__ to skip the
        __init__ side effects, so the stores must tolerate a missing attribute.
        """
        store: dict[str, Any] | None = self.__dict__.get(name)
        if store is None:
            store = {}
            setattr(self, name, store)
        return store

    def countdown_auto_off_enabled(self) -> bool:
        """Whether the integration should send the off command itself."""
        return bool(
            self.entry.options.get(
                CONF_COUNTDOWN_AUTO_OFF, DEFAULT_COUNTDOWN_AUTO_OFF
            )
        )

    def countdown_active(self, device_id: str) -> bool:
        return self._book().active(device_id)

    def countdown_deadline(self, device_id: str) -> datetime | None:
        return self._book().deadline(device_id)

    def countdown_remaining(self, device_id: str) -> int | None:
        """Minutes left on the local deadline, never increasing mid-run."""
        return self._book().remaining(device_id)

    def _book(self) -> CountdownBook:
        """The countdown state machine, backed by the coordinator's stores.

        Built lazily and passed the live dicts rather than owning them, so
        diagnostics and the tests that read ``_state("_countdowns")`` keep
        seeing the same objects the machine mutates.
        """
        book = self.__dict__.get("_countdown_book")
        if book is None:
            book = CountdownBook(
                self._state("_countdowns"),
                self._state("_last_positive_timing"),
                self._state("_fallback_strikes"),
                # Resolved per call, not captured: the clock is what tests
                # patch to move the deadline, and a captured bound method would
                # keep the real one.
                now=lambda: self._now(),
            )
            self._countdown_book = book
        return book

    def restore_countdown(self, device_id: str) -> None:
        """Rebuild the timer from the cached timing after a restart."""
        if self.countdown_active(device_id):
            return
        properties = (self.__dict__.get("data") or {}).get(device_id) or {}
        if self._book().restore(device_id, properties) and (
            self.countdown_auto_off_enabled()
        ):
            self._schedule_auto_off(device_id)

    def cancel_countdown(self, device_id: str) -> None:
        """Forget the countdown and its timer (manual off, or set to 0)."""
        pending = self._state("_level_reassert").pop(device_id, None)
        if pending is not None:
            pending.cancel()
        state = self._book().cancel(device_id)
        if state is not None and state.handle is not None:
            state.handle()
            state.handle = None

    def _arm_countdown(
        self, device_id: str, minutes: int, *, sent: bool = True
    ) -> None:
        self._cancel_timer(device_id)
        if not self._book().arm(device_id, minutes, sent=sent):
            return
        if self.countdown_auto_off_enabled():
            self._schedule_auto_off(device_id)

    def _cancel_timer(self, device_id: str) -> None:
        state = self._state("_countdowns").get(device_id)
        if state is not None and state.handle is not None:
            state.handle()
            state.handle = None

    def _schedule_auto_off(self, device_id: str) -> None:
        """Schedule the single off command at the local deadline."""
        state = self._state("_countdowns").get(device_id)
        if state is None:
            return
        self._cancel_timer(device_id)
        try:
            from homeassistant.helpers.event import (
                async_track_point_in_utc_time,
            )
        except ImportError:  # offline test harness without event helpers
            return

        async def _fire(_now: datetime) -> None:
            state.handle = None
            # HA runs sync callbacks in a worker thread, where creating a task is
            # not thread safe; await here instead.
            await self._async_auto_off(device_id)

        state.handle = async_track_point_in_utc_time(
            self.hass, _fire, state.deadline
        )

    async def _async_auto_off(self, device_id: str) -> None:
        """Send the off command once the local deadline has really passed."""
        state = self._state("_countdowns").get(device_id)
        if state is None or state.off_sent:
            return
        if self._book().remaining_of(state) > 0:
            self._schedule_auto_off(device_id)
            return
        state.off_sent = True
        state.handle = None
        try:
            await self._async_send_off(device_id)
        finally:
            self._state("_countdowns").pop(device_id, None)
            self._state("_last_positive_timing").pop(device_id, None)

    async def _async_send_off(self, device_id: str) -> None:
        try:
            await self.async_set_power(device_id, False)
        except RokiError as err:
            _LOGGER.warning(
                "countdown auto-off for %s failed: %s", device_id, err
            )

    def observe_report(
        self, device_id: str, properties: dict[str, Any]
    ) -> None:
        """Use a device report only to confirm or refine the local deadline."""
        result = self._book().observe(
            device_id,
            properties,
            auto_off=self.countdown_auto_off_enabled(),
            grace_seconds=COUNTDOWN_COMMAND_GRACE_SECONDS,
        )
        if result in (ADOPTED, RESCHEDULED):
            self._schedule_auto_off(device_id)
        elif result == CANCELLED:
            self.cancel_countdown(device_id)
        elif result == SEND_OFF:
            self.hass.async_create_task(self._async_send_off(device_id))

    def _coerce_short_frame_timing(
        self, device_id: str, properties: dict[str, Any]
    ) -> dict[str, Any]:
        """Reinterpret a short-frame 2 as the countdown while one is running.

        The decision lives in CountdownBook, which owns the timer state; this
        used to be duplicated here and the stale copy called a helper that had
        moved into countdown.py, so the name only survived because nothing
        called it.
        """
        return self._book().coerce_short_frame_timing(device_id, properties)

    # -- learning mode lives in coordinator_learn.LearnMixin --------------

    def _mqtt_off_error(self) -> RokiApiError:
        """Why a command found no link to leave through.

        "Retry in a few seconds" only holds while a link is being dialled.
        Real-time push is the one switch that opens those links, so with it
        off there is nothing to wait for: the retry would fail for as long as
        the option stays off, and the user would keep retrying a knob that is
        not going to turn itself back on.  Name the option instead.
        """
        if not getattr(self, "enable_sse", True):
            return RokiApiError(
                "Real-time push is off in the options, so MQTT hoods cannot be "
                "controlled; turn push back on to send commands"
            )
        return RokiApiError("MQTT is not connected yet, retry in a few seconds")

    async def _async_mqtt_command(
        self,
        device_id: str,
        command: int,
        *,
        level: int | None = None,
        on: bool | None = None,
        minutes: int | None = None,
    ) -> None:
        mqtt = self._link_for(device_id)
        if mqtt is None:
            raise self._mqtt_off_error()
        payload = encode_fan_command(
            mqtt.app_guid,
            command,
            user_id=self.client.user_id or "",
            level=level,
            on=on,
            minutes=minutes,
        )
        try:
            # The app always polls (130) right before a command; the hood
            # answers 131 and then accepts the command with a 133/135/137 rc.
            await mqtt.async_publish(
                topic_for(device_id),
                encode_fan_command(mqtt.app_guid, CMD_FAN_POLL),
            )
            await mqtt.async_publish(topic_for(device_id), payload)
        except RokiMqttError as err:
            raise RokiApiError(str(err)) from err

    # -- push updates (SSE for IoT devices, MQTT for legacy ones) ---------

    def async_start_push(self) -> None:
        if not self.enable_sse:
            if self._index().mqtt_ids:
                # The option closes the MQTT links along with the SSE stream,
                # and for a legacy hood that link is not only its push but its
                # command channel.  Say so once, while the fleet is built,
                # instead of surprising the first command.
                _LOGGER.warning(
                    "Real-time push is off, so the MQTT links stay closed: "
                    "legacy hoods are read over the cloud API but cannot be "
                    "controlled until push is turned back on"
                )
            return
        if self._index().rest_ids and self._sse_task is None:
            self._sse_task = self.hass.async_create_background_task(
                self._sse_loop(), f"{DOMAIN} sse"
            )
        if not self._index().mqtt_ids:
            return
        tasks = self.__dict__.setdefault("_mqtt_tasks", {})
        # The vendor link goes first: a device the LAN broker has not proven
        # yet belongs to it, and a command that arrives during the probe has
        # to have somewhere to go.
        for transport in reversed(self._wanted_transports()):
            if self._mqtt_task_running(transport):
                continue
            tasks[transport] = self.hass.async_create_background_task(
                self._mqtt_loop(transport), f"{DOMAIN} mqtt {transport}"
            )

    async def async_stop_push(self) -> None:
        self._stopping = True
        # Drop the pending auto-off timers.  A reload (options change, entry
        # update) builds a fresh coordinator, and an orphaned callback would
        # otherwise fire against a client that is already gone.
        for device_id in list(self._state("_countdowns")):
            self.cancel_countdown(device_id)
        for pending in list(self._state("_level_reassert").values()):
            pending.cancel()
        self._state("_level_reassert").clear()
        self._clear_learn_session()
        self._state("_learned_groups").clear()
        tasks = [
            getattr(self, "_sse_task", None),
            getattr(self, "_refresh_task", None),
            getattr(self, "_online_task", None),
        ]
        tasks.extend((self.__dict__.get("_mqtt_tasks") or {}).values())
        for task in tasks:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._sse_task = None
        self._online_task = None
        (self.__dict__.get("_mqtt_tasks") or {}).clear()
        links = self.__dict__.get("_mqtt_links") or {}
        for link in list(links.values()):
            await link.async_stop()
        links.clear()
        self._mqtt_fallback = None

    # -- server sent events ----------------------------------------------

    def _on_sse_open(self) -> None:
        """The event stream is established: no event has to arrive for that.

        Diagnostics and the connectivity sensor read this flag, so it must not
        depend on an appliance actually pushing something -- a hood can sit idle
        for hours.
        """
        self._sse_connected = True

    async def _sse_loop(self) -> None:
        rest_ids = list(self._index().rest_ids)
        if not rest_ids:
            return
        backoff = 5
        while not self._stopping:
            try:
                connect_id = await self.client.async_get_app_guid()
                if not self.client.user_id:
                    await self.client.async_get_user()
                async for event in self.client.async_sse_events(
                    rest_ids,
                    connect_id=connect_id or self.entry.entry_id,
                    uid=self.client.user_id or "",
                    on_open=self._on_sse_open,
                ):
                    backoff = 5
                    self._handle_sse_event(event)
                # The server closed the stream normally; reconnect after a
                # short pause instead of spinning.
                self._sse_connected = False
                if not self._stopping:
                    await asyncio.sleep(backoff)
            except asyncio.CancelledError:
                raise
            except RokiAuthError as err:
                self._sse_connected = False
                _LOGGER.debug("SSE auth error: %s", err)
                with contextlib.suppress(RokiError):
                    await self.client.async_force_relogin()
                await asyncio.sleep(30)
            except Exception as err:  # noqa: BLE001 - keep the stream alive
                self._sse_connected = False
                _LOGGER.debug("SSE disconnected: %s", err)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 120)

    def _handle_sse_event(self, event: dict[str, Any]) -> None:
        device_id = event.get("deviceId") or event.get("device_id")
        properties = event.get("data")
        if not device_id or not isinstance(properties, dict):
            return
        guid = str(device_id)
        if guid not in self._index().by_id:
            return
        self.async_apply(guid, properties)

    # -- MQTT (deviceSource == 0) ---------------------------------------

    def _endpoint_for(self, transport: str) -> tuple[str, int]:
        """The broker address this link dials."""
        if transport == MQTT_LOCAL:
            return mqtt_endpoint(getattr(self.entry, "options", None) or {})
        return DEFAULT_MQTT_HOST, DEFAULT_MQTT_PORT

    def _topics_for(self, transport: str, app_guid: str) -> set[str]:
        """The topics this link must hear.

        The LAN link also subscribes every device it is allowed to reach, even
        an unproven one: its report is the proof.  The vendor link subscribes
        whatever is assigned to it right now, which at startup is everything
        that has not been confirmed on the LAN yet.
        """
        options = getattr(self.entry, "options", None)
        topics: set[str] = set()
        for guid in self._index().mqtt_ids:
            if transport == MQTT_LOCAL:
                wanted = may_use_local_broker(options, guid)
            else:
                wanted = self._mqtt_transport(guid) == MQTT_CLOUD
            if not wanted:
                continue
            topics.add(topic_for(guid))
            topics.add(topic_for(guid, broadcast=True))
        # Direct replies/acks are unicast to the app guid.
        topics.add(topic_for(app_guid))
        return topics

    async def _mqtt_loop(self, transport: str) -> None:
        """Keep one broker connected and poll the devices assigned to it."""
        backoff = 5
        # Resolved once, not once per attempt: an options change reloads the
        # entry (see _async_entry_updated), so the endpoint cannot move under
        # this loop -- and a broker that is merely unreachable must not print
        # this on every reconnect, which at the capped backoff means the same
        # line every two minutes for as long as the outage lasts.
        host, port = self._endpoint_for(transport)
        if transport == MQTT_LOCAL:
            _LOGGER.info(
                "ROKI MQTT dials %s:%s instead of the vendor broker", host, port
            )
        # One retry loop can run for hours, and at the capped backoff it dials
        # every two minutes: say why that half is quiet exactly once -- as a
        # warning, because that is what the README promises a user will find in
        # the log -- then drop back to debug until a connection succeeds again.
        reported_failure = False
        while not self._stopping:
            mqtt: RokiMqttClient | None = None
            try:
                app_guid = await self.client.async_get_app_guid()
                if not app_guid:
                    raise RokiMqttError("No app guid for MQTT")
                if not self.client.user_id:
                    await self.client.async_get_user()

                mqtt = RokiMqttClient(
                    app_guid,
                    host=host,
                    port=port,
                    on_message=functools.partial(
                        self._handle_mqtt_message, transport=transport
                    ),
                )
                mqtt.add_topics(self._topics_for(transport, app_guid))

                await mqtt.async_start()
                # Two failed attempts is enough to call this broker down: the
                # client retries on its own, so waiting out the full timeout
                # only keeps every device on a link that cannot answer -- for a
                # broker that refuses the connection, twenty seconds of it.
                await mqtt.async_wait_connected(20, give_up_after=2)
                links = self.__dict__.setdefault("_mqtt_links", {})
                links[transport] = mqtt
                self._mqtt_connected = True
                backoff = 5
                reported_failure = False
                _LOGGER.debug(
                    "ROKI MQTT connected as %s via %s", app_guid, transport
                )

                if transport == MQTT_LOCAL:
                    # A hood that answers here is reachable here; one that does
                    # not stays on the vendor broker.  Reconnects re-run the
                    # probe, so a hood that comes home later moves over without
                    # a reload.
                    await self._async_probe_local(mqtt)
                    self._prune_unused_links()

                # The hood does not broadcast its state: the app asks for it
                # with command 130 (AbsFan.onPolling) and the device answers
                # with 131 on our unicast topic.
                poll_interval = self._mqtt_poll_interval
                while not self._stopping and mqtt.connected:
                    await self._async_mqtt_poll(mqtt, transport)
                    await asyncio.sleep(poll_interval)
                _LOGGER.debug("ROKI MQTT connection lost (%s)", transport)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - keep retrying
                if reported_failure:
                    _LOGGER.debug(
                        "ROKI MQTT setup failed (%s): %s", transport, err
                    )
                else:
                    reported_failure = True
                    _LOGGER.warning(
                        "ROKI MQTT to %s:%s is unavailable (%s); retrying in the "
                        "background",
                        host,
                        port,
                        err,
                    )
                if transport == MQTT_LOCAL:
                    # Nothing is reachable on the LAN broker, so hand every
                    # device back to the vendor broker until it answers again.
                    moved = sorted(
                        self.__dict__.setdefault("_local_devices", set())
                    )
                    self._local_devices.clear()
                    self._ensure_cloud_link()
                    # The vendor link may already be up with the topic set it
                    # dialled with, which does not include these devices.
                    await self._async_resubscribe_cloud(moved)
            finally:
                links = self.__dict__.get("_mqtt_links") or {}
                if links.get(transport) is mqtt:
                    links.pop(transport, None)
                self._mqtt_connected = bool(links)
                if mqtt is not None:
                    await mqtt.async_stop()
            if not self._stopping:
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 120)

    async def _async_probe_local(self, mqtt: RokiMqttClient) -> None:
        """Ask the LAN broker which devices actually answer there.

        A device is only moved off the vendor broker once it has been heard on
        the LAN broker: being listed in the options is a wish, a report is
        evidence.  The answer is remembered for this run only -- it is an
        observation, not configuration, and a reload simply looks again.
        """
        options = getattr(self.entry, "options", None)
        confirmed = self.__dict__.setdefault("_local_devices", set())
        pending = [
            guid
            for guid in self._index().mqtt_ids
            if may_use_local_broker(options, guid) and guid not in confirmed
        ]
        if not pending:
            return
        heard: dict[str, float] = self.__dict__.setdefault("_local_seen", {})
        # A device without a poll frame cannot be asked anything; it can still
        # be *heard* here, which is just as good an answer, so both kinds wait
        # on the same window -- one is prompted, the other only listened to.
        probeable: list[str] = []
        listening: list[str] = []
        for guid in pending:
            if self._speaks_fan_protocol(guid):
                probeable.append(guid)
            else:
                self._note_missing_poll_frame(guid)
                listening.append(guid)
        wanted = probeable + listening
        before = {guid: heard.get(guid, 0.0) for guid in wanted}
        payload = encode_fan_command(mqtt.app_guid, CMD_FAN_POLL)
        for guid in probeable:
            with contextlib.suppress(RokiMqttError):
                await mqtt.async_publish(topic_for(guid), payload)
        deadline = time.monotonic() + LOCAL_PROBE_SECONDS
        while (
            wanted
            and mqtt.connected
            and not self._stopping
            and time.monotonic() < deadline
        ):
            await asyncio.sleep(0.25)
            for guid in list(wanted):
                if heard.get(guid, 0.0) > before[guid]:
                    confirmed.add(guid)
                    wanted.remove(guid)
        if wanted:
            _LOGGER.debug(
                "ROKI LAN broker did not answer for %d device(s); they stay on "
                "the vendor broker",
                len(wanted),
            )

    def _speaks_fan_protocol(self, guid: str) -> bool:
        """Whether the fan poll frame means anything to this device."""
        device = self._index().by_id.get(guid) or {}
        dc = str(device.get("dc") or "").upper().strip()
        # No dc at all is a legacy hood, which is what the driver falls back to.
        return not dc or dc == HOOD_CATEGORY

    def _note_missing_poll_frame(self, guid: str) -> None:
        device = self._index().by_id.get(guid) or {}
        category = str(device.get("dc") or "unknown").upper().strip()
        seen = self.__dict__.setdefault("_no_poll_categories", set())
        if category in seen:
            return
        seen.add(category)
        _LOGGER.info(
            "No poll frame is known for %s devices; they are read from their own "
            "reports",
            category,
        )

    async def _async_mqtt_poll(
        self, mqtt: RokiMqttClient, transport: str
    ) -> None:
        """Ask the devices on this link for their current state (command 130).

        The transport is required rather than inferred from the link: the one
        caller is the link's own loop, which knows which broker it dialled, and
        a guess keyed on the link table answers wrongly for a link that has not
        been registered yet.
        """
        payload = encode_fan_command(mqtt.app_guid, CMD_FAN_POLL)
        for guid in self.mqtt_device_ids_for(transport):
            if not self._speaks_fan_protocol(guid):
                self._note_missing_poll_frame(guid)
                continue
            try:
                await mqtt.async_publish(topic_for(guid), payload)
            except RokiMqttError as err:
                _LOGGER.debug("Polling %s over MQTT failed: %s", guid, err)

    def _handle_mqtt_message(
        self, topic: str, payload: bytes, transport: str | None = None
    ) -> None:
        self._record_learn_frame(topic, payload)
        decoded = decode_fan_message(payload)
        if decoded is None:
            return
        device_id, command, properties = decoded
        if device_id not in self._index().by_id:
            return
        properties = self._coerce_short_frame_timing(device_id, properties)
        self._last_seen[device_id] = time.time()
        if transport == MQTT_LOCAL:
            # Evidence for the probe: this device really is on our link, and
            # that is what moves it off the vendor broker.
            heard = self.__dict__.setdefault("_local_seen", {})
            heard[device_id] = self._last_seen[device_id]
        if "rc" in properties:
            # 133/135/137: the hood's answer to a command we published.
            rc = properties["rc"]
            if rc:
                _LOGGER.warning(
                    "ROKI MQTT command %s on %s was refused (rc=%s)",
                    command,
                    device_id,
                    rc,
                )
            return
        self.observe_report(device_id, properties)
        self.async_apply(device_id, properties)

    @property
    def sse_connected(self) -> bool:
        return self._sse_connected

    @property
    def mqtt_connected(self) -> bool:
        return self._mqtt_connected
