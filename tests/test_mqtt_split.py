"""A fleet split between the LAN broker and the vendor broker.

The integration used to dial one broker for every MQTT device, because one
broker was the whole story.  Two are: a hood whose DNS points the vendor name
at the LAN broker talks to that one, another hood in the same account still
goes to the vendor, and a device reached over the cloud API never touches MQTT
at all.  What is tested here is the routing -- which broker a device ends up
on, what each link subscribes and polls, and that a device only moves once the
LAN broker has actually answered for it.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import time
import types
from typing import Any

import pytest

from custom_components.robam_roki import const
from custom_components.robam_roki import coordinator as coordinator_module
from custom_components.robam_roki import diagnostics as diagnostics_module
from custom_components.robam_roki.coordinator import MQTT_CLOUD, MQTT_LOCAL
from custom_components.robam_roki.mqtt import CMD_FAN_LIGHT, CMD_FAN_POLL, REPORT_FAN_STATUS
from custom_components.robam_roki.mqtt import RokiMqttError
from custom_components.robam_roki.mqtt import topic_for

APP_GUID = "RKDRD000000000000"
HOOD = "R8229000000000000"
HOOD_TWO = "R8229000000000001"
OVEN = "RZKY0000000000000"
REST_HOOD = "R9700abcdef01234"

LOCAL = {const.CONF_MQTT_HOST: "192.168.1.10"}


def _device(guid: str, dc: str = "RYYJ", source: int = 0) -> dict[str, Any]:
    return {
        "guid": guid,
        "name": f"device {guid[:5]}",
        "dc": dc,
        "dt": "R8229",
        "deviceSource": source,
    }


class _Hass:
    """Records the background tasks the coordinator asks for."""

    def __init__(self) -> None:
        self.background: list[str] = []
        self.tasks: list[Any] = []

    def async_create_task(self, coro):
        coro.close()
        return types.SimpleNamespace(done=lambda: False)

    def async_create_background_task(self, coro, name, eager_start=True):
        coro.close()
        task = types.SimpleNamespace(name=name, cancelled=False)
        task.cancel = lambda: setattr(task, "cancelled", True)
        self.background.append(name)
        self.tasks.append(task)
        return task


class _Client:
    user_id = "user-1"
    access_token = "token"

    async def async_get_devices(self):
        return []

    async def async_get_app_guid(self):
        return APP_GUID


def _make(devices, options: dict[str, Any] | None = None):
    instance = object.__new__(coordinator_module.RokiCoordinator)
    instance.entry = types.SimpleNamespace(
        options=dict(options or {}), data={}, entry_id="test"
    )
    instance.client = _Client()
    instance.devices = devices
    instance.update_interval = datetime.timedelta(seconds=30)
    instance.hass = _Hass()
    instance.enable_sse = True
    instance._sse_task = None
    instance._stopping = False
    instance._last_seen = {}
    instance._local_devices = set()
    instance._local_seen = {}
    instance._mqtt_links = {}
    instance._mqtt_tasks = {}
    instance._mqtt_connected = False
    instance._no_poll_categories = set()
    return instance


class _RecordingMqtt:
    """A link that records what was published through it."""

    def __init__(self, app_guid: str = APP_GUID, on_publish=None) -> None:
        self.app_guid = app_guid
        self.connected = True
        self.published: list[tuple[str, bytes]] = []
        self._on_publish = on_publish

    async def async_publish(self, topic: str, payload: bytes) -> None:
        self.published.append((topic, payload))
        if self._on_publish is not None:
            self._on_publish(topic, payload)

    async def async_stop(self) -> None:
        self.connected = False


# -- the option surface --------------------------------------------------


def test_a_blank_option_means_no_cloud_pin():
    assert const.cloud_only_devices({}) == frozenset()
    assert const.cloud_only_devices(None) == frozenset()
    assert const.cloud_only_devices({const.CONF_CLOUD_DEVICES: []}) == frozenset()


def test_the_pin_list_tolerates_the_shapes_a_stored_option_takes():
    assert const.cloud_only_devices({const.CONF_CLOUD_DEVICES: [HOOD]}) == {HOOD}
    assert const.cloud_only_devices({const.CONF_CLOUD_DEVICES: HOOD}) == {HOOD}
    assert const.cloud_only_devices(
        {const.CONF_CLOUD_DEVICES: ["", "  ", HOOD]}
    ) == {HOOD}
    assert const.cloud_only_devices({const.CONF_CLOUD_DEVICES: 5}) == frozenset()


def test_only_a_broker_other_than_the_vendor_one_counts_as_local():
    assert const.local_broker_configured({}) is False
    assert const.local_broker_configured({const.CONF_MQTT_HOST: ""}) is False
    assert const.local_broker_configured({const.CONF_MQTT_HOST: "192.168.1.10"}) is True
    # A port override alone is still a different endpoint.
    assert const.local_broker_configured({const.CONF_MQTT_PORT: 1884}) is True


def test_a_pinned_device_is_not_allowed_on_the_lan_broker():
    options = {**LOCAL, const.CONF_CLOUD_DEVICES: [HOOD_TWO]}
    assert const.may_use_local_broker(options, HOOD) is True
    assert const.may_use_local_broker(options, HOOD_TWO) is False
    # Without a LAN broker nobody may use one.
    assert const.may_use_local_broker({}, HOOD) is False


# -- which broker a device is on -----------------------------------------


def test_configuring_a_lan_broker_does_not_move_a_device_by_itself():
    """The option says where a broker is, not that a hood answers there."""
    instance = _make([_device(HOOD)], options=LOCAL)
    assert instance._mqtt_transport(HOOD) == MQTT_CLOUD
    assert instance.mqtt_device_ids_for(MQTT_CLOUD) == [HOOD]
    assert instance.mqtt_device_ids_for(MQTT_LOCAL) == []


def test_a_device_that_answered_on_the_lan_broker_moves_over():
    instance = _make([_device(HOOD)], options=LOCAL)
    instance._local_devices = {HOOD}
    assert instance._mqtt_transport(HOOD) == MQTT_LOCAL
    assert instance.mqtt_device_ids_for(MQTT_LOCAL) == [HOOD]
    assert instance.mqtt_device_ids_for(MQTT_CLOUD) == []


def test_a_pinned_device_stays_on_the_vendor_broker():
    instance = _make(
        [_device(HOOD), _device(HOOD_TWO)],
        options={**LOCAL, const.CONF_CLOUD_DEVICES: [HOOD_TWO]},
    )
    instance._local_devices = {HOOD, HOOD_TWO}
    assert instance._mqtt_transport(HOOD) == MQTT_LOCAL
    assert instance._mqtt_transport(HOOD_TWO) == MQTT_CLOUD


def test_a_rest_device_is_never_on_an_mqtt_link():
    instance = _make([_device(REST_HOOD, source=1)], options=LOCAL)
    instance._local_devices = {REST_HOOD}
    assert instance._mqtt_transport(REST_HOOD) == MQTT_CLOUD
    assert instance.mqtt_device_ids_for(MQTT_LOCAL) == []


# -- which links are started ---------------------------------------------


def test_no_lan_broker_means_one_link():
    instance = _make([_device(HOOD)])
    assert instance._wanted_transports() == [MQTT_CLOUD]


def test_a_lan_broker_plus_an_unproven_device_wants_both_links():
    instance = _make([_device(HOOD), _device(HOOD_TWO)], options=LOCAL)
    assert instance._wanted_transports() == [MQTT_LOCAL, MQTT_CLOUD]


def test_a_fully_pinned_fleet_never_opens_the_lan_link():
    instance = _make(
        [_device(HOOD)],
        options={**LOCAL, const.CONF_CLOUD_DEVICES: [HOOD]},
    )
    assert instance._wanted_transports() == [MQTT_CLOUD]


def test_a_rest_only_entry_wants_no_mqtt_link():
    instance = _make([_device(REST_HOOD, source=1)], options=LOCAL)
    assert instance._wanted_transports() == []


def test_start_push_opens_the_vendor_link_first():
    instance = _make([_device(HOOD)], options=LOCAL)
    instance.async_start_push()
    assert instance.hass.background == [
        "robam_roki mqtt cloud",
        "robam_roki mqtt local",
    ]


def test_the_vendor_link_is_started_on_demand():
    instance = _make([_device(HOOD)], options=LOCAL)
    instance._local_devices = {HOOD}
    instance._ensure_cloud_link()
    assert instance.hass.background == []
    instance._local_devices = set()
    instance._ensure_cloud_link()
    assert instance.hass.background == ["robam_roki mqtt cloud"]
    instance._ensure_cloud_link()
    assert instance.hass.background == ["robam_roki mqtt cloud"]


def test_the_vendor_link_is_dropped_once_every_device_is_local():
    instance = _make([_device(HOOD)], options=LOCAL)
    instance._local_devices = {HOOD}
    task = types.SimpleNamespace(cancelled=False)
    task.cancel = lambda: setattr(task, "cancelled", True)
    instance._mqtt_tasks = {MQTT_CLOUD: task}
    instance._prune_unused_links()
    assert task.cancelled is True


def test_the_vendor_link_survives_while_a_device_still_needs_it():
    instance = _make(
        [_device(HOOD), _device(HOOD_TWO)],
        options={**LOCAL, const.CONF_CLOUD_DEVICES: [HOOD_TWO]},
    )
    instance._local_devices = {HOOD}
    task = types.SimpleNamespace(cancelled=False)
    task.cancel = lambda: setattr(task, "cancelled", True)
    instance._mqtt_tasks = {MQTT_CLOUD: task}
    instance._prune_unused_links()
    assert task.cancelled is False


class _LinkTask:
    """Just enough of asyncio.Task for the table to be read."""

    def __init__(self, *, done: bool = False, cancelling: int = 0) -> None:
        self._done = done
        self._cancelling = cancelling
        self.cancelled = False

    def done(self) -> bool:
        return self._done

    def cancelling(self) -> int:
        return self._cancelling

    def cancel(self) -> None:
        self.cancelled = True
        self._cancelling = 1


def test_a_cancelled_entry_does_not_block_the_vendor_link_restart():
    """The table keeps the entry while the cancelled loop unwinds.

    That leftover says nothing about whether a loop is running, and reading it
    as "already started" would make the restart a no-op.
    """
    instance = _make([_device(HOOD)], options=LOCAL)
    instance._mqtt_tasks = {MQTT_CLOUD: _LinkTask(done=False, cancelling=1)}
    instance._ensure_cloud_link()
    assert instance.hass.background == ["robam_roki mqtt cloud"]


def test_a_finished_entry_does_not_block_the_vendor_link_restart():
    instance = _make([_device(HOOD)], options=LOCAL)
    instance._mqtt_tasks = {MQTT_CLOUD: _LinkTask(done=True)}
    instance._ensure_cloud_link()
    assert instance.hass.background == ["robam_roki mqtt cloud"]


def test_a_live_entry_is_not_replaced():
    instance = _make([_device(HOOD)], options=LOCAL)
    live = _LinkTask(done=False, cancelling=0)
    instance._mqtt_tasks = {MQTT_CLOUD: live}
    instance._ensure_cloud_link()
    instance._ensure_cloud_link()
    assert instance.hass.background == []
    assert instance._mqtt_tasks[MQTT_CLOUD] is live


def test_start_push_does_not_skip_a_transport_whose_entry_finished():
    instance = _make([_device(HOOD), _device(HOOD_TWO)], options=LOCAL)
    instance._mqtt_tasks = {
        MQTT_CLOUD: _LinkTask(done=True),
        MQTT_LOCAL: _LinkTask(done=False, cancelling=1),
    }
    instance.async_start_push()
    # Both entries are dead, so both loops are started again -- but the vendor
    # link still goes first.
    assert instance.hass.background == [
        "robam_roki mqtt cloud",
        "robam_roki mqtt local",
    ]


def test_a_lan_broker_that_dies_hands_its_devices_back_to_the_vendor_broker():
    """The whole path, with a real cancelled task in the table.

    Every device was local, so the vendor link was pruned.  The LAN broker then
    goes down, which clears what the probe confirmed and asks for the vendor
    link again: without the restart the hood would have no link at all, and no
    log line would say so.
    """
    instance = _make([_device(HOOD)], options=LOCAL)
    instance._local_devices = {HOOD}

    async def scenario() -> None:
        started = asyncio.Event()

        async def loop() -> None:
            started.set()
            await asyncio.sleep(3600)

        task = asyncio.get_running_loop().create_task(loop())
        instance._mqtt_tasks = {MQTT_CLOUD: task}
        await started.wait()

        instance._prune_unused_links()
        assert task.cancelling()

        instance._local_devices = set()
        instance._ensure_cloud_link()
        assert instance.hass.background == ["robam_roki mqtt cloud"]

        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(scenario())


# -- subscriptions -------------------------------------------------------


def test_the_lan_link_subscribes_the_candidates_it_has_to_prove():
    instance = _make([_device(HOOD), _device(HOOD_TWO)], options=LOCAL)
    instance._local_devices = {HOOD}
    local_topics = instance._topics_for(MQTT_LOCAL, APP_GUID)
    # The proven device and the unproven one both belong on the LAN link: the
    # unproven one has to be heard before it can be moved.
    assert topic_for(HOOD) in local_topics
    assert topic_for(HOOD_TWO) in local_topics
    assert topic_for(APP_GUID) in local_topics
    assert topic_for(HOOD, broadcast=True) in local_topics


def test_a_pinned_device_is_not_subscribed_on_the_lan_link():
    instance = _make(
        [_device(HOOD), _device(HOOD_TWO)],
        options={**LOCAL, const.CONF_CLOUD_DEVICES: [HOOD_TWO]},
    )
    local_topics = instance._topics_for(MQTT_LOCAL, APP_GUID)
    assert topic_for(HOOD) in local_topics
    assert topic_for(HOOD_TWO) not in local_topics


def test_the_vendor_link_keeps_the_devices_that_are_not_proven_local():
    instance = _make([_device(HOOD), _device(HOOD_TWO)], options=LOCAL)
    instance._local_devices = {HOOD}
    cloud_topics = instance._topics_for(MQTT_CLOUD, APP_GUID)
    assert topic_for(HOOD_TWO) in cloud_topics
    assert topic_for(HOOD) not in cloud_topics


class _SubscribingMqtt(_RecordingMqtt):
    """A link that can be told about a new device while it is connected."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.subscribed: set[str] = set()
        self.calls: list[list[str]] = []

    async def async_subscribe(self, topics) -> None:
        self.calls.append(sorted(topics))
        self.subscribed.update(topics)


def test_a_fallback_with_nothing_to_hand_back_leaves_the_vendor_link_alone():
    """The failure branch runs on every retry, usually with nothing confirmed.

    An empty SUBSCRIBE is not a harmless no-op: the packet carries no topic
    filter, brokers drop the connection over it, and the vendor link would be
    torn down and redialled on every backoff step of a LAN outage.
    """
    instance = _make([_device(HOOD)], options=LOCAL)
    cloud = _SubscribingMqtt()
    instance._mqtt_links = {MQTT_CLOUD: cloud}
    asyncio.run(instance._async_resubscribe_cloud([]))
    assert cloud.calls == []


def test_no_link_starts_while_the_entry_is_unloading():
    """A stop mid-outage must not spawn a link into a torn-down hass."""
    instance = _make([_device(HOOD)], options=LOCAL)
    instance._stopping = True
    instance._ensure_cloud_link()
    assert instance.hass.background == []


def test_a_device_handed_back_is_subscribed_on_the_live_vendor_link(
    monkeypatch: pytest.MonkeyPatch,
):
    """A topic set fixed at dial time goes stale the first time a device moves.

    Every hood was local, so the vendor link had already dropped their topics
    (or dialled before they were confirmed).  When the LAN broker dies they are
    routed back to it -- and a link that is already up does not resubscribe on
    its own, so their reports land on a topic nobody listens to: commands are
    delivered, the state stays frozen, and nothing says why.
    """
    instance = _make([_device(HOOD)], options=LOCAL)
    instance._local_devices = {HOOD}
    cloud = _SubscribingMqtt()
    instance._mqtt_links = {MQTT_CLOUD: cloud}

    def _dead_client(app_guid: str, *, host: str, port: int, on_message=None):
        raise RokiMqttError("nothing is listening on the LAN broker")

    real_sleep = asyncio.sleep

    async def _no_wait(_delay: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr(coordinator_module, "RokiMqttClient", _dead_client)
    monkeypatch.setattr(coordinator_module.asyncio, "sleep", _no_wait)

    async def scenario() -> None:
        task = asyncio.create_task(instance._mqtt_loop(MQTT_LOCAL))
        for _ in range(100):
            await real_sleep(0.01)
            if cloud.subscribed:
                break
        instance._stopping = True
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(scenario())

    assert cloud.subscribed == {topic_for(HOOD), topic_for(HOOD, broadcast=True)}
    assert instance._local_devices == set()


def test_a_vendor_link_that_cannot_subscribe_is_left_alone():
    """A coordinator built by a test -- or by any older double -- has no such
    method, and the fallback must not fall over on it."""
    instance = _make([_device(HOOD)], options=LOCAL)
    instance._mqtt_links = {MQTT_CLOUD: _RecordingMqtt()}
    asyncio.run(instance._async_resubscribe_cloud([HOOD]))


# -- the probe -----------------------------------------------------------


def test_the_probe_promotes_only_the_device_that_answered(monkeypatch):
    # One device never answers, so the probe waits out its window: keep it
    # short instead of spending the real eight seconds.
    monkeypatch.setattr(coordinator_module, "LOCAL_PROBE_SECONDS", 0.05)
    instance = _make([_device(HOOD), _device(HOOD_TWO)], options=LOCAL)

    def _answer(topic: str, payload: bytes) -> None:
        if topic == topic_for(HOOD):
            instance._local_seen[HOOD] = time.time() + 1

    mqtt = _RecordingMqtt(on_publish=_answer)
    asyncio.run(instance._async_probe_local(mqtt))

    assert instance._local_devices == {HOOD}
    assert instance._mqtt_transport(HOOD) == MQTT_LOCAL
    assert instance._mqtt_transport(HOOD_TWO) == MQTT_CLOUD
    # And the probe really asked: one poll frame per candidate, nothing else.
    assert [topic for topic, _payload in mqtt.published] == [
        topic_for(HOOD),
        topic_for(HOOD_TWO),
    ]
    assert all(
        payload[17] == CMD_FAN_POLL for _topic, payload in mqtt.published
    )


def test_a_pinned_device_is_not_probed(monkeypatch):
    monkeypatch.setattr(coordinator_module, "LOCAL_PROBE_SECONDS", 0.05)
    instance = _make(
        [_device(HOOD), _device(HOOD_TWO)],
        options={**LOCAL, const.CONF_CLOUD_DEVICES: [HOOD_TWO]},
    )
    mqtt = _RecordingMqtt()
    asyncio.run(instance._async_probe_local(mqtt))
    assert [topic for topic, _payload in mqtt.published] == [topic_for(HOOD)]


def test_a_device_without_a_fan_frame_is_not_probed(monkeypatch, caplog):
    """An oven on MQTT has no poll frame; sending it a hood poll is noise."""
    monkeypatch.setattr(coordinator_module, "LOCAL_PROBE_SECONDS", 0.05)
    instance = _make([_device(OVEN, dc="RZKY")], options=LOCAL)
    mqtt = _RecordingMqtt()
    with caplog.at_level("INFO"):
        asyncio.run(instance._async_probe_local(mqtt))
        asyncio.run(instance._async_probe_local(mqtt))
    assert mqtt.published == []
    assert instance._local_devices == set()
    lines = [r.getMessage() for r in caplog.records if "No poll frame" in r.getMessage()]
    assert len(lines) == 1, lines
    assert "RZKY" in lines[0]


def test_the_probe_leaves_a_device_alone_once_it_is_confirmed():
    instance = _make([_device(HOOD)], options=LOCAL)
    instance._local_devices = {HOOD}
    mqtt = _RecordingMqtt()
    asyncio.run(instance._async_probe_local(mqtt))
    assert mqtt.published == []


def test_a_device_that_only_reports_is_confirmed_when_it_is_heard(monkeypatch):
    """An oven has no poll frame; being heard on the LAN link is the answer."""
    monkeypatch.setattr(coordinator_module, "LOCAL_PROBE_SECONDS", 0.5)
    instance = _make([_device(OVEN, dc="RZKY")], options=LOCAL)
    instance.observe_report = lambda *args, **kwargs: None
    mqtt = _RecordingMqtt()
    frame = OVEN.encode("ascii") + bytes([REPORT_FAN_STATUS]) + bytes([1, 2, 1, 0, 0])

    async def scenario() -> None:
        probing = asyncio.create_task(instance._async_probe_local(mqtt))
        await asyncio.sleep(0.05)
        instance._handle_mqtt_message(topic_for(OVEN), frame, transport=MQTT_LOCAL)
        await probing

    asyncio.run(scenario())
    assert instance._local_devices == {OVEN}
    assert mqtt.published == []


class _RefusingMqtt(_RecordingMqtt):
    """A link that took the connection but will not publish.

    A broker can accept the socket and still refuse the frame -- an ACL on the
    topic, a socket that died between the connect and the probe -- and that is
    the LAN broker telling us nothing about the device either way.
    """

    async def async_publish(self, topic: str, payload: bytes) -> None:
        self.published.append((topic, payload))
        raise RokiMqttError("publish refused")


def test_a_probe_survives_a_publish_that_the_broker_refuses(monkeypatch):
    """A refused poll frame must not be read as "nothing is on the LAN".

    Letting the error out of the probe hands it to the link loop, which treats
    it as "the LAN broker is dead": it drops every confirmed device and goes
    back to the vendor broker -- including a device that reported here a second
    earlier.  Listening for a report has to outlive the failed question.
    """
    monkeypatch.setattr(coordinator_module, "LOCAL_PROBE_SECONDS", 0.5)
    instance = _make([_device(HOOD), _device(OVEN, dc="RZKY")], options=LOCAL)
    instance.observe_report = lambda *args, **kwargs: None
    mqtt = _RefusingMqtt()
    frame = OVEN.encode("ascii") + bytes([REPORT_FAN_STATUS]) + bytes([1, 2, 1, 0, 0])

    async def scenario() -> None:
        probing = asyncio.create_task(instance._async_probe_local(mqtt))
        await asyncio.sleep(0.05)
        instance._handle_mqtt_message(topic_for(OVEN), frame, transport=MQTT_LOCAL)
        await probing

    asyncio.run(scenario())
    # The question never made it out, so only the oven -- which spoke up on its
    # own -- is confirmed.
    assert instance._local_devices == {OVEN}
    assert [topic for topic, _payload in mqtt.published] == [topic_for(HOOD)]


def test_a_report_on_the_vendor_link_is_not_evidence(monkeypatch):
    monkeypatch.setattr(coordinator_module, "LOCAL_PROBE_SECONDS", 0.5)
    instance = _make([_device(OVEN, dc="RZKY")], options=LOCAL)
    instance.observe_report = lambda *args, **kwargs: None
    mqtt = _RecordingMqtt()
    frame = OVEN.encode("ascii") + bytes([REPORT_FAN_STATUS]) + bytes([1, 2, 1, 0, 0])

    async def scenario() -> None:
        probing = asyncio.create_task(instance._async_probe_local(mqtt))
        await asyncio.sleep(0.05)
        instance._handle_mqtt_message(topic_for(OVEN), frame, transport=MQTT_CLOUD)
        await probing

    asyncio.run(scenario())
    assert instance._local_devices == set()
    # The report still counts as a sign of life on the vendor link.
    assert OVEN in instance._last_seen


# -- polling -------------------------------------------------------------


def test_the_poll_only_asks_the_devices_on_that_link():
    instance = _make([_device(HOOD), _device(HOOD_TWO)], options=LOCAL)
    instance._local_devices = {HOOD}
    local = _RecordingMqtt()
    cloud = _RecordingMqtt()
    asyncio.run(instance._async_mqtt_poll(local, MQTT_LOCAL))
    asyncio.run(instance._async_mqtt_poll(cloud, MQTT_CLOUD))
    assert [topic for topic, _payload in local.published] == [topic_for(HOOD)]
    assert [topic for topic, _payload in cloud.published] == [topic_for(HOOD_TWO)]


def test_the_poll_skips_a_device_that_does_not_speak_the_fan_protocol():
    instance = _make([_device(OVEN, dc="RZKY")], options=LOCAL)
    instance._local_devices = {OVEN}
    local = _RecordingMqtt()
    asyncio.run(instance._async_mqtt_poll(local, MQTT_LOCAL))
    assert local.published == []


# -- commands ------------------------------------------------------------


def test_a_command_goes_to_the_link_that_owns_the_device():
    instance = _make([_device(HOOD), _device(HOOD_TWO)], options=LOCAL)
    instance._local_devices = {HOOD}
    local = _RecordingMqtt()
    cloud = _RecordingMqtt()
    instance._mqtt_links = {MQTT_LOCAL: local, MQTT_CLOUD: cloud}

    assert instance._link_for(HOOD) is local
    assert instance._link_for(HOOD_TWO) is cloud

    asyncio.run(instance._async_mqtt_command(HOOD, CMD_FAN_LIGHT, on=True))
    assert [payload[17] for _topic, payload in local.published] == [
        CMD_FAN_POLL,
        CMD_FAN_LIGHT,
    ]
    assert cloud.published == []


def test_a_local_device_is_not_sent_through_the_vendor_link():
    """A LAN hood sits behind our DNS; the vendor broker cannot reach it.

    While the LAN link is being redialled the vendor link is the only one up,
    and a command quietly published there would return success with nothing
    happening at the hood.  A mixed fleet -- one hood on the LAN broker, one
    still on the vendor -- is one broker restart away from exactly that.
    """
    instance = _make([_device(HOOD), _device(HOOD_TWO)], options=LOCAL)
    instance._local_devices = {HOOD}
    cloud = _RecordingMqtt()
    instance._mqtt_links = {MQTT_CLOUD: cloud}

    assert instance._link_for(HOOD) is None
    with pytest.raises(coordinator_module.RokiApiError):
        asyncio.run(instance._async_mqtt_command(HOOD, CMD_FAN_LIGHT, on=True))
    assert cloud.published == []


def test_an_unproven_device_still_uses_the_link_that_is_up():
    """The other direction is unchanged: a hood the probe has not confirmed may
    still be reachable on the LAN broker, so a command tries it."""
    instance = _make([_device(HOOD)], options=LOCAL)
    local = _RecordingMqtt()
    instance._mqtt_links = {MQTT_LOCAL: local}

    assert instance._link_for(HOOD) is local
    asyncio.run(instance._async_mqtt_command(HOOD, CMD_FAN_LIGHT, on=True))
    assert [payload[17] for _topic, payload in local.published] == [
        CMD_FAN_POLL,
        CMD_FAN_LIGHT,
    ]


def test_a_pinned_device_is_not_tried_on_the_lan_broker():
    """Pinning a device to the vendor broker is a statement about its DNS.

    The mixed fleet in the README is one hood on the LAN broker and one pinned
    to the vendor broker.  If the vendor link drops while a command arrives,
    the LAN link is the only one up -- and the LAN broker accepts a publish for
    a hood whose DNS still points at the vendor, so the command would look
    accepted and do nothing.
    """
    options = dict(LOCAL, **{const.CONF_CLOUD_DEVICES: [HOOD_TWO]})
    instance = _make([_device(HOOD), _device(HOOD_TWO)], options=options)
    instance._local_devices = {HOOD}
    local = _RecordingMqtt()
    instance._mqtt_links = {MQTT_LOCAL: local}

    assert instance._link_for(HOOD_TWO) is None
    with pytest.raises(coordinator_module.RokiApiError):
        asyncio.run(instance._async_mqtt_command(HOOD_TWO, CMD_FAN_LIGHT, on=True))
    assert local.published == []

    # The unproven hood in the same fleet is still worth a try on that link.
    assert instance._link_for(HOOD) is local


def test_a_command_without_a_link_is_refused():
    instance = _make([_device(HOOD)], options=LOCAL)
    with pytest.raises(coordinator_module.RokiApiError):
        asyncio.run(instance._async_mqtt_command(HOOD, CMD_FAN_LIGHT, on=True))


def test_a_command_falls_back_to_a_handed_link():
    """A coordinator built by a test, or before the split, still works."""
    instance = _make([_device(HOOD)])
    recording = _RecordingMqtt()
    instance._mqtt = recording
    asyncio.run(instance._async_mqtt_command(HOOD, CMD_FAN_LIGHT, on=True))
    assert [payload[17] for _topic, payload in recording.published] == [
        CMD_FAN_POLL,
        CMD_FAN_LIGHT,
    ]


# -- raw frames ----------------------------------------------------------


def test_a_raw_frame_goes_to_the_link_the_device_is_routed_to():
    """The raw-frame service must not talk through whichever link is up.

    A LAN hood's DNS points at our broker, so a frame published on the vendor
    link is accepted and dropped: the service reports success and nothing
    happens at the appliance.  The frame also carries the app guid of the link
    it is published on, so sending it on the wrong one is not cosmetic.
    """
    instance = _make([_device(HOOD)], options=LOCAL)
    instance._local_devices = {HOOD}
    local = _RecordingMqtt()
    cloud = _RecordingMqtt()
    instance._mqtt_links = {MQTT_CLOUD: cloud, MQTT_LOCAL: local}
    transport = coordinator_module._DeviceTransport(instance, HOOD)

    asyncio.run(transport.async_send_frame(140, b"\x01\x02"))

    assert [topic for topic, _payload in local.published] == [topic_for(HOOD)]
    assert cloud.published == []
    _topic, payload = local.published[0]
    assert payload[17] == 140
    assert payload[-2:] == b"\x01\x02"


def test_a_raw_frame_for_a_local_device_without_its_link_is_refused():
    instance = _make([_device(HOOD)], options=LOCAL)
    instance._local_devices = {HOOD}
    cloud = _RecordingMqtt()
    instance._mqtt_links = {MQTT_CLOUD: cloud}
    transport = coordinator_module._DeviceTransport(instance, HOOD)

    with pytest.raises(coordinator_module.RokiApiError):
        asyncio.run(transport.async_send_frame(140, b""))
    assert cloud.published == []


# -- diagnostics ---------------------------------------------------------


def test_diagnostics_state_the_split_without_naming_devices():
    instance = _make(
        [_device(HOOD), _device(HOOD_TWO)],
        options={**LOCAL, const.CONF_CLOUD_DEVICES: [HOOD_TWO]},
    )
    instance._local_devices = {HOOD}
    instance._mqtt_links = {MQTT_LOCAL: _RecordingMqtt()}
    summary = diagnostics_module._mqtt_transports(instance)
    assert summary["local"] == {"devices": 1, "connected": True}
    assert summary["cloud"] == {"devices": 1, "connected": False}

    masked = diagnostics_module._masked_cloud_devices(instance.entry.options)
    assert masked and all(HOOD_TWO not in guid for guid in masked)


def test_a_pin_that_cannot_be_masked_still_comes_out_redacted():
    """Whatever ends up in the pin list must not reach the export as-is.

    The list is stored in the config entry, so it can hold a value this
    integration never wrote: a hand-edited .storage, or a device id left over
    from an older version.  Masking keeps the first and last four characters,
    which for a short value is the whole value -- so a value too short to mask
    has to be replaced outright rather than masked into itself.  This also
    pins the masking form itself: an entry that is neither the mask nor
    REDACTED means the dump is echoing configuration.
    """
    instance = _make(
        [_device(HOOD), _device(HOOD_TWO)],
        options={**LOCAL, const.CONF_CLOUD_DEVICES: [HOOD_TWO, "12"]},
    )
    assert diagnostics_module._masked_cloud_devices(instance.entry.options) == [
        "**REDACTED**",
        "R822...0001",
    ]

    instance._sse_connected = True
    instance._mqtt_links = {MQTT_LOCAL: _RecordingMqtt()}
    instance.data = {}
    instance.entry.title = "13800000000"
    instance.entry.runtime_data = types.SimpleNamespace(coordinator=instance)
    dump = asyncio.run(
        diagnostics_module.async_get_config_entry_diagnostics(None, instance.entry)
    )
    pinned = dump["coordinator"]["mqtt_cloud_devices"]
    assert pinned == ["**REDACTED**", "R822...0001"]
    # The pin list also rides along inside the echoed options; the export masks
    # every other guid, so this copy cannot be the raw one.
    echoed = dump["entry"]["options"]
    assert echoed["cloud_devices"] == ["R822...0001", "**REDACTED**"]
    assert echoed["mqtt_host"] == "192.168.1.10"
    text = json.dumps(dump)
    assert HOOD_TWO not in text
    assert '"12"' not in text


def test_diagnostics_survive_a_double_without_the_split():
    assert diagnostics_module._mqtt_transports(object()) == {}


def test_the_dump_carries_the_split_and_survives_a_broken_summary():
    """The export is what a user sends when one hood updates and another not.

    Computing the two fields is not the same as putting them in the dump: the
    README points a reader at mqtt_transports and mqtt_cloud_devices, so those
    keys have to be wired in.  And one summary that raises must cost only that
    summary -- an export that throws returns nothing at all.
    """
    instance = _make(
        [_device(HOOD), _device(HOOD_TWO)],
        options={**LOCAL, const.CONF_CLOUD_DEVICES: [HOOD_TWO]},
    )
    instance._local_devices = {HOOD}
    instance._mqtt_links = {MQTT_LOCAL: _RecordingMqtt()}
    instance._sse_connected = True
    instance.data = {}
    instance.entry.title = "13800000000"
    instance.entry.runtime_data = types.SimpleNamespace(coordinator=instance)

    def _boom() -> dict[str, Any]:
        raise RuntimeError("polling summary broke")

    instance.polling_summary = _boom

    dump = asyncio.run(
        diagnostics_module.async_get_config_entry_diagnostics(None, instance.entry)
    )
    reported = dump["coordinator"]
    assert reported["mqtt_transports"] == {
        "local": {"devices": 1, "connected": True},
        "cloud": {"devices": 1, "connected": False},
    }
    pinned = reported["mqtt_cloud_devices"]
    assert len(pinned) == 1
    assert HOOD_TWO not in pinned[0]
    assert reported["polling"] == {}


def test_the_command_error_names_the_option_that_closed_the_links(caplog):
    """Push off is not a link that is about to come up: it is a knob.

    The option is the only thing that opens the MQTT links, so with it off a
    legacy hood has no command channel at all.  "Retry in a few seconds"
    would send the user round in circles -- the retry fails for as long as
    the option stays off -- so the error has to name the option, and setup
    has to say the fleet is read-only before the first command finds out.
    """
    instance = _make([_device(HOOD)])
    instance.enable_sse = False

    with caplog.at_level("WARNING"):
        instance.async_start_push()
    assert instance.hass.background == []
    assert any(
        "cannot be controlled" in record.getMessage() for record in caplog.records
    )

    with pytest.raises(coordinator_module.RokiApiError) as refused:
        asyncio.run(instance._async_mqtt_command(HOOD, CMD_FAN_LIGHT, on=True))
    assert "push" in str(refused.value)
    assert "retry" not in str(refused.value)

    transport = coordinator_module._DeviceTransport(instance, HOOD)
    with pytest.raises(coordinator_module.RokiApiError) as frame:
        asyncio.run(transport.async_send_frame(CMD_FAN_LIGHT, b"\x01"))
    assert "push" in str(frame.value)


def test_a_link_that_is_merely_down_keeps_the_retry_message():
    instance = _make([_device(HOOD)])

    with pytest.raises(coordinator_module.RokiApiError) as refused:
        asyncio.run(instance._async_mqtt_command(HOOD, CMD_FAN_LIGHT, on=True))
    assert "retry in a few seconds" in str(refused.value)
