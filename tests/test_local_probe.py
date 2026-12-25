"""Tests for tools/local_probe.py.

The probe is the instrument the whole local-direct idea rests on: it is what
tells the user whether the hood really came home.  A probe that is wrong in
the quiet direction -- a poll command counted as a status report, a verdict
that says "it works" because *something* talked -- sends the user off to
change DNS and options for a problem that is not there.  Nothing in tests/
imported this file, so every one of those judgements was unpinned.

The module is pure stdlib on purpose (it has to run on a bare box, outside HA),
so it is loaded by path here rather than through the package.
"""

from __future__ import annotations

import asyncio
import importlib.util
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
COMPONENT = ROOT / "custom_components" / "robam_roki"


def _load_tool(name: str):
    spec = importlib.util.spec_from_file_location(
        f"roki_{name}_probe_test", TOOLS / f"{name}.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolve annotations through sys.modules, so the module has to
    # be registered before it runs.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _load_component(name: str):
    spec = importlib.util.spec_from_file_location(
        f"roki_{name}_probe_test", COMPONENT / f"{name}.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolve annotations through sys.modules, so the module has to
    # be registered before it runs.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


probe = _load_tool("local_probe")
mqtt = _load_component("mqtt")

GUID = "1234567890ABCDEFG"
TOPIC = mqtt.topic_for(GUID)
FRAME = GUID.encode() + bytes([131]) + b"\x01\x02"


# -- wire helpers -------------------------------------------------------


def _encode_length(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value % 128
        value //= 128
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def _string(value: str | bytes) -> bytes:
    raw = value.encode() if isinstance(value, str) else value
    return struct.pack(">H", len(raw)) + raw


def _connect_body(
    client_id: str,
    username: str = "",
    will: tuple[str, bytes] | None = None,
) -> bytes:
    flags = 0x02
    if username:
        flags |= 0x80
    if will:
        flags |= 0x04
    payload = _string(client_id)
    if will:
        payload += _string(will[0]) + _string(will[1])
    payload += _string(username)
    return _string("MQTT") + bytes([4, flags]) + struct.pack(">H", 30) + payload


def _connect_packet(client_id: str, username: str = "") -> bytes:
    body = _connect_body(client_id, username)
    return bytes([probe.CONNECT << 4]) + _encode_length(len(body)) + body


def _subscribe_packet(packet_id: int, topic_filter: str) -> bytes:
    body = struct.pack(">H", packet_id) + _string(topic_filter) + b"\x00"
    return bytes([probe.SUBSCRIBE << 4 | 0x02]) + _encode_length(len(body)) + body


def _publish_packet(topic: str, payload: bytes) -> bytes:
    body = _string(topic) + payload
    return bytes([probe.PUBLISH << 4]) + _encode_length(len(body)) + body


class _Writer:
    """Stands in for a StreamWriter where the broker only writes."""

    def __init__(self) -> None:
        self.data = b""

    def write(self, chunk: bytes) -> None:
        self.data += chunk


async def _read_packet(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    header = (await asyncio.wait_for(reader.readexactly(1), 5))[0]
    length = 0
    multiplier = 1
    while True:
        byte = (await asyncio.wait_for(reader.readexactly(1), 5))[0]
        length += (byte & 0x7F) * multiplier
        multiplier *= 128
        if not byte & 0x80:
            break
    body = await asyncio.wait_for(reader.readexactly(length), 5) if length else b""
    return header, body


# -- what counts as a status report -------------------------------------


def test_only_the_status_command_counts_as_a_status_report():
    """A poll command the *integration* sends is 130.  Counting that as a
    report would tell the user local control works when only our own poll
    has been seen."""
    client = probe.Client(peer="1.2.3.4:5")
    client.publishes.append((TOPIC, GUID.encode() + bytes([130])))
    assert client.sent_a_status_report is False

    client.publishes.append((TOPIC, GUID.encode() + bytes([131])))
    assert client.sent_a_status_report is True


def test_a_frame_too_short_to_hold_a_command_is_not_a_report():
    client = probe.Client(peer="1.2.3.4:5")
    client.publishes.append((TOPIC, GUID.encode()))
    assert len(GUID.encode()) == probe.DEVICE_GUID_LENGTH
    assert client.sent_a_status_report is False


def test_the_command_byte_is_read_at_the_offset_the_guid_ends_at():
    """The offset is the whole trick: 17 bytes of guid, then the command."""
    client = probe.Client(peer="1.2.3.4:5")
    for offset in (0, 1, probe.DEVICE_GUID_LENGTH - 1):
        client.publishes.clear()
        frame = bytearray(probe.DEVICE_GUID_LENGTH + 2)
        frame[offset] = 131
        frame[probe.DEVICE_GUID_LENGTH] = 0
        client.publishes.append((TOPIC, bytes(frame)))
        assert client.sent_a_status_report is False, f"byte at {offset}"


# -- recognising a ROKI client ------------------------------------------


def test_the_readable_id_is_the_guid_inside_the_roki_client_id():
    client = probe.Client(
        peer="192.168.1.50:41000",
        client_id=f"{probe.ROKI_CLIENT_PREFIX}{GUID}|securemode=2,signmethod=hmacsha256|",
    )
    assert client.short_id == GUID
    assert client.looks_like_roki is True

    phone = probe.Client(peer="192.168.1.9:1", client_id="roki-android")
    assert phone.short_id == "roki-android"
    assert phone.looks_like_roki is False

    anonymous = probe.Client(peer="192.168.1.9:2")
    assert anonymous.short_id == "192.168.1.9:2"


def test_the_username_half_of_the_roki_id_also_counts():
    """The hood is identified by ``<guid>&RKDRD`` even if the client id is
    empty -- an empty id must not hide it from the verdict."""
    client = probe.Client(
        peer="192.168.1.50:41000", client_id="", username=f"{GUID}&RKDRD"
    )
    assert client.looks_like_roki is True


def test_connect_parses_the_username_after_a_will():
    """Devices almost always register a last will.  If the will topic and
    message are not skipped, the username comes out as the will topic."""
    will = ("/will/" + GUID, b"offline")
    client = probe.Client(peer="192.168.1.50:41000", writer=_Writer())
    probe.Broker()._handle_connect(
        client, _connect_body(f"{probe.ROKI_CLIENT_PREFIX}{GUID}|", f"{GUID}&RKDRD", will)
    )
    assert client.username == f"{GUID}&RKDRD"
    assert client.client_id == f"{probe.ROKI_CLIENT_PREFIX}{GUID}|"
    assert client.looks_like_roki is True


def test_connect_answers_with_a_clean_session_accept():
    client = probe.Client(peer="1.2.3.4:5", writer=_Writer())
    broker = probe.Broker()
    broker._handle_connect(client, _connect_body("x"))
    assert client.writer.data == bytes([probe.CONNACK << 4, 2, 0, 0])
    assert broker.clients == [client]


# -- topic matching -----------------------------------------------------


def test_topic_filters_follow_the_mqtt_wildcards():
    assert probe._topic_matches("/u/12345/67890", "/u/12345/67890") is True
    assert probe._topic_matches("/u/+/67890", "/u/12345/67890") is True
    assert probe._topic_matches("/u/12345/#", "/u/12345/67890") is True
    assert probe._topic_matches("/u/12345/#", "/u/12345/67890/deeper") is True
    assert probe._topic_matches("#", "/anything/at/all") is True
    # "+" is one level only, and a longer filter matches nothing.
    assert probe._topic_matches("/u/+/67890", "/u/12345/67890/deeper") is False
    assert probe._topic_matches("/u/12345", "/u/12345/67890") is False
    assert probe._topic_matches("/b/12345", "/u/12345/67890") is False


# -- the verdict --------------------------------------------------------


def test_the_verdict_announces_success_only_after_a_status_frame():
    quiet = probe.Broker()
    quiet.clients.append(
        probe.Client(
            peer="192.168.1.50:1",
            client_id=f"{probe.ROKI_CLIENT_PREFIX}{GUID}|",
        )
    )
    verdict = probe._verdict(quiet)
    assert "本地化成立" not in verdict
    assert "131" in verdict

    talker = probe.Broker()
    chatty = probe.Client(
        peer="192.168.1.50:1", client_id=f"{probe.ROKI_CLIENT_PREFIX}{GUID}|"
    )
    chatty.publishes.append((TOPIC, GUID.encode() + bytes([130])))
    talker.clients.append(chatty)
    verdict = probe._verdict(talker)
    assert "本地化成立" not in verdict
    assert GUID in verdict

    home = probe.Broker()
    hood = probe.Client(
        peer="192.168.1.50:1", client_id=f"{probe.ROKI_CLIENT_PREFIX}{GUID}|"
    )
    hood.publishes.append((TOPIC, FRAME))
    home.clients.append(hood)
    assert "本地化成立" in probe._verdict(home)


def test_an_empty_run_points_at_dns_and_the_port():
    verdict = probe._verdict(probe.Broker())
    assert "一个连接都没有" in verdict
    assert "mqtt.myroki.com" in verdict
    assert "1883" in verdict


# -- framing ------------------------------------------------------------


def test_the_remaining_length_is_varint_encoded():
    assert probe.Broker._remaining_length(0) == b"\x00"
    assert probe.Broker._remaining_length(127) == b"\x7f"
    assert probe.Broker._remaining_length(128) == b"\x80\x01"
    assert probe.Broker._remaining_length(16383) == b"\xff\x7f"
    assert probe.Broker._remaining_length(16384) == b"\x80\x80\x01"


# -- over a real socket -------------------------------------------------


def test_a_hood_publishing_a_status_frame_reaches_a_subscriber():
    """The end-to-end shape of a successful run: the hood connects and
    publishes, the integration's subscriber gets the frame relayed, the
    ping is answered, and the verdict says it worked."""

    async def scenario() -> None:
        broker = probe.Broker()
        server = await asyncio.start_server(broker.handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        hood_reader, hood_writer = await asyncio.open_connection("127.0.0.1", port)
        sub_reader, sub_writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            hood_writer.write(
                _connect_packet(
                    f"{probe.ROKI_CLIENT_PREFIX}{GUID}|securemode=2",
                    f"{GUID}&RKDRD",
                )
            )
            await hood_writer.drain()
            header, body = await _read_packet(hood_reader)
            assert (header, body) == (probe.CONNACK << 4, bytes([0, 0]))

            # A second client plays the integration: connect, then subscribe.
            sub_writer.write(
                _connect_packet(f"{probe.ROKI_CLIENT_PREFIX}{GUID}|", f"{GUID}&RKDRD")
            )
            await sub_writer.drain()
            header, body = await _read_packet(sub_reader)
            assert (header, body) == (probe.CONNACK << 4, bytes([0, 0]))

            sub_writer.write(_subscribe_packet(1, TOPIC))
            await sub_writer.drain()
            header, body = await _read_packet(sub_reader)
            assert header == probe.SUBACK << 4
            assert body == bytes([0, 1, 0])

            hood_writer.write(_publish_packet(TOPIC, FRAME))
            await hood_writer.drain()
            header, body = await _read_packet(sub_reader)
            assert header == probe.PUBLISH << 4
            topic_length = struct.unpack(">H", body[:2])[0]
            assert body[2 : 2 + topic_length].decode() == TOPIC
            assert body[2 + topic_length :] == FRAME

            hood_writer.write(bytes([probe.PINGREQ << 4, 0]))
            await hood_writer.drain()
            header, body = await _read_packet(hood_reader)
            assert (header, body) == (probe.PINGRESP << 4, b"")
        finally:
            for writer in (hood_writer, sub_writer):
                writer.close()
            server.close()
            await server.wait_closed()

        assert broker.frames_since_start == 1
        assert len(broker.clients) == 2
        publisher = [c for c in broker.clients if c.publishes]
        assert len(publisher) == 1
        assert publisher[0].looks_like_roki is True
        assert publisher[0].sent_a_status_report is True
        assert "本地化成立" in probe._verdict(broker)

    asyncio.run(asyncio.wait_for(scenario(), 10))
