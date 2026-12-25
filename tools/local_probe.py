#!/usr/bin/env python3
"""A throwaway MQTT broker that answers one question: does the hood come home?

The hood has no LAN API.  What it does have is an MQTT connection to the
vendor broker, on port 1883, in plain TCP -- no TLS, no certificate check.
That is the whole reason a local setup is possible at all: point the name the
hood dials at this machine and the hood will happily connect here instead.

Run this, redirect the hood's DNS, power-cycle its Wi-Fi and watch the log:

    python tools/local_probe.py --minutes 5

What each outcome means is printed at the end.  Nothing is written to disk and
nothing is sent anywhere; the broker only accepts connections and relays
messages between whoever is connected.

Two names matter:

* ``mqtt.myroki.com`` -- what the hood (and this integration) dial.
* port 1883 -- what it dials.  If something already owns 1883 on this box
  (a Mosquitto add-on, usually), run the probe elsewhere and point the DNS at
  that host instead, or bind another IP with ``--bind``.

The probe is also the broker for a first end-to-end test: with the hood
connected here, put this host into the integration's MQTT options and it will
talk to the hood through this process.  That is enough to prove the idea; a
permanent setup wants a real broker instead.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import struct
import sys
import time
from dataclasses import dataclass, field

_LOGGER = logging.getLogger("local_probe")

# Packet types (MQTT 3.1.1, table 2.2).
CONNECT = 1
CONNACK = 2
PUBLISH = 3
PUBACK = 4
SUBSCRIBE = 8
SUBACK = 9
UNSUBSCRIBE = 10
UNSUBACK = 11
PINGREQ = 12
PINGRESP = 13
DISCONNECT = 14

#: Command byte of the hood's status report.  The frame is a 17-byte source
#: guid, then a command byte, then the body -- so byte 17 tells a report from
#: anything else without parsing the whole thing.
REPORT_FAN_STATUS = 131
DEVICE_GUID_LENGTH = 17

#: ROKI client ids look like ``RKDRD.<guid>|securemode=2,...``.
ROKI_CLIENT_PREFIX = "RKDRD."
ROKI_DEVICE_SUFFIX = "&RKDRD"


async def _read_remaining_length(reader: asyncio.StreamReader) -> int:
    value = 0
    multiplier = 1
    for _ in range(4):
        byte = (await reader.readexactly(1))[0]
        value += (byte & 0x7F) * multiplier
        if not byte & 0x80:
            return value
        multiplier *= 128
    raise ValueError("malformed remaining length")


def _mqtt_string(value: bytes) -> bytes:
    return struct.pack(">H", len(value)) + value


def _topic_matches(topic_filter: str, topic: str) -> bool:
    """MQTT topic filter matching, ``+`` for one level and ``#`` for the rest."""
    if topic_filter == topic:
        return True
    filter_parts = topic_filter.split("/")
    topic_parts = topic.split("/")
    for index, part in enumerate(filter_parts):
        if part == "#":
            return True
        if index >= len(topic_parts):
            return False
        if part != "+" and part != topic_parts[index]:
            return False
    return len(filter_parts) == len(topic_parts)


@dataclass
class Client:
    """One accepted TCP connection and what it has said so far."""

    peer: str
    client_id: str = ""
    username: str = ""
    connected_at: float = field(default_factory=time.time)
    subscriptions: set[str] = field(default_factory=set)
    publishes: list[tuple[str, bytes]] = field(default_factory=list)
    writer: asyncio.StreamWriter | None = None

    @property
    def short_id(self) -> str:
        """The guid part of a ROKI client id, which is the readable half."""
        client_id = self.client_id
        if client_id.startswith(ROKI_CLIENT_PREFIX):
            client_id = client_id[len(ROKI_CLIENT_PREFIX) :].split("|")[0]
        return client_id or self.peer

    @property
    def looks_like_roki(self) -> bool:
        return self.client_id.startswith(ROKI_CLIENT_PREFIX) or self.username.endswith(
            ROKI_DEVICE_SUFFIX
        )

    @property
    def sent_a_status_report(self) -> bool:
        for _topic, payload in self.publishes:
            if (
                len(payload) > DEVICE_GUID_LENGTH
                and payload[DEVICE_GUID_LENGTH] == REPORT_FAN_STATUS
            ):
                return True
        return False


class Broker:
    """A minimal MQTT 3.1.1 broker: accept, subscribe, relay, log."""

    def __init__(self) -> None:
        self.clients: list[Client] = []
        self.frames_since_start = 0

    # -- connection handling ---------------------------------------------

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        host, remote_port = writer.get_extra_info("peername")[:2]
        peer = f"{host}:{remote_port}"
        client = Client(peer=peer, writer=writer)
        _LOGGER.info("connect from %s", peer)
        try:
            while True:
                header = await reader.readexactly(1)
                packet_type = header[0] >> 4
                length = await _read_remaining_length(reader)
                body = await reader.readexactly(length) if length else b""
                if packet_type == CONNECT:
                    self._handle_connect(client, body)
                elif packet_type == SUBSCRIBE:
                    self._handle_subscribe(client, body)
                elif packet_type == UNSUBSCRIBE:
                    self._handle_unsubscribe(client, body)
                elif packet_type == PUBLISH:
                    self._handle_publish(client, header[0], body)
                elif packet_type == PINGREQ:
                    writer.write(bytes([PINGRESP << 4, 0]))
                elif packet_type == DISCONNECT:
                    break
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            if client.client_id or client.publishes:
                _LOGGER.info(
                    "bye %s (%s) after %.0fs, %d publishes",
                    client.short_id,
                    client.peer,
                    time.time() - client.connected_at,
                    len(client.publishes),
                )
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()

    def _handle_connect(self, client: Client, body: bytes) -> None:
        # Variable header: 2-byte name length + name, level, flags, keepalive.
        name_length = struct.unpack(">H", body[:2])[0]
        offset = 2 + name_length
        offset += 2  # level, flags
        offset += 2  # keepalive
        client_id, offset = self._take_string(body, offset)
        client.client_id = client_id
        payload = body[offset:]
        # With the will flag set the will topic/message come first.
        will_flag = body[2 + name_length + 1] & 0x04
        if will_flag:
            _will_topic, payload_offset = self._take_string(payload, 0)
            _will_message, payload_offset = self._take_string(payload, payload_offset)
            payload = payload[payload_offset:]
        username, _ = self._take_string(payload, 0)
        client.username = username
        self.clients.append(client)
        assert client.writer is not None
        client.writer.write(bytes([CONNACK << 4, 2, 0, 0]))
        _LOGGER.info(
            "  client id %s | user %s | %s",
            client.client_id or "(empty)",
            client.username or "(none)",
            "looks like ROKI" if client.looks_like_roki else "not a ROKI client id",
        )

    @staticmethod
    def _take_string(body: bytes, offset: int) -> tuple[str, int]:
        if offset + 2 > len(body):
            return "", offset
        length = struct.unpack(">H", body[offset : offset + 2])[0]
        start = offset + 2
        raw = body[start : start + length]
        return raw.decode("utf-8", "replace"), start + length

    def _handle_subscribe(self, client: Client, body: bytes) -> None:
        assert client.writer is not None
        packet_id = body[:2]
        offset = 2
        granted = bytearray()
        while offset < len(body):
            topic_filter, offset = self._take_string(body, offset)
            if offset >= len(body):
                break
            offset += 1  # requested qos
            client.subscriptions.add(topic_filter)
            granted.append(0)
            _LOGGER.info("  subscribe %s", topic_filter)
        client.writer.write(
            bytes([SUBACK << 4, 2 + len(granted)]) + packet_id + bytes(granted)
        )

    def _handle_unsubscribe(self, client: Client, body: bytes) -> None:
        assert client.writer is not None
        packet_id = body[:2]
        offset = 2
        while offset < len(body):
            topic_filter, offset = self._take_string(body, offset)
            client.subscriptions.discard(topic_filter)
        client.writer.write(bytes([UNSUBACK << 4, 2]) + packet_id)

    def _handle_publish(self, client: Client, header: int, body: bytes) -> None:
        qos = (header >> 1) & 0x03
        topic, offset = self._take_string(body, 0)
        if qos:
            packet_id = body[offset : offset + 2]
            offset += 2
            assert client.writer is not None
            client.writer.write(bytes([PUBACK << 4, 2]) + packet_id)
        payload = body[offset:]
        client.publishes.append((topic, payload))
        self.frames_since_start += 1
        if len(client.publishes) <= 3:
            _LOGGER.info(
                "  publish %s (%d bytes) %s",
                topic,
                len(payload),
                "status report" if client.sent_a_status_report else "",
            )
        self._relay(topic, payload)

    def _relay(self, topic: str, payload: bytes) -> None:
        frame = (
            bytes([PUBLISH << 4])
            + self._remaining_length(len(_mqtt_string(topic.encode())) + len(payload))
            + _mqtt_string(topic.encode())
            + payload
        )
        for other in self.clients:
            if other.writer is None:
                continue
            if not any(_topic_matches(flt, topic) for flt in other.subscriptions):
                continue
            with contextlib.suppress(Exception):
                other.writer.write(frame)

    @staticmethod
    def _remaining_length(length: int) -> bytes:
        out = bytearray()
        while True:
            byte = length % 128
            length //= 128
            out.append(byte | (0x80 if length else 0))
            if not length:
                return bytes(out)


def _verdict(broker: Broker) -> str:
    """Turn what happened into the one sentence the user needs."""
    talkers = [c for c in broker.clients if c.publishes]
    roki = [c for c in broker.clients if c.looks_like_roki]
    reports = [c for c in talkers if c.sent_a_status_report]
    if reports:
        return (
            "油烟机已经连到本地 broker 并上报了状态帧（命令 131）。"
            "本地化成立：下一步把集成里的 MQTT 服务器指向这台机器即可。"
        )
    if roki or talkers:
        names = ", ".join(sorted({c.client_id or c.peer for c in broker.clients}))
        return (
            f"有 ROKI 客户端连上来了（{names}），但没有看到 131 状态帧。"
            "如果是手机 App，请把它关掉再试；如果是油烟机，说明它连上了但"
            "没被轮询——那正是集成该做的事。"
        )
    return (
        "一个连接都没有。按顺序排查：① DNS 覆盖是否真的生效（在油烟机同网段的"
        "机器上 dig mqtt.myroki.com 看返回是不是这台机器）；② 油烟机是否真的"
        "重连过（长按联网键，或断电 10 秒）；③ 1883 端口是否被别的程序占着；"
        "④ 路由器的 DNS 覆盖是否只对手机生效、没覆盖油烟机。"
    )


async def _run(broker: Broker, host: str, port: int, minutes: float) -> None:
    server = await asyncio.start_server(broker.handle, host, port)
    _LOGGER.info("listening on %s:%s", host, port)
    _LOGGER.info(
        "现在把油烟机拨过来的域名指到这台机器（例如 mqtt.myroki.com -> %s），"
        "然后重启油烟机的联网",
        host,
    )
    try:
        await asyncio.sleep(minutes * 60)
    finally:
        server.close()
        with contextlib.suppress(Exception):
            await server.wait_closed()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="观察油烟机是否会连到这台机器上的 MQTT broker。"
    )
    parser.add_argument("--bind", default="0.0.0.0", help="监听地址")
    parser.add_argument("--port", type=int, default=1883, help="监听端口")
    parser.add_argument("--minutes", type=float, default=5.0, help="观察时长（分钟）")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )

    broker = Broker()
    try:
        asyncio.run(_run(broker, args.bind, args.port, args.minutes))
    except KeyboardInterrupt:
        pass
    except OSError as err:
        print(f"无法监听 {args.bind}:{args.port}：{err}", file=sys.stderr)
        print(
            "1883 被占用时，换一台机器跑本脚本，并把 DNS 指到那台机器。",
            file=sys.stderr,
        )
        return 2

    print()
    print("=" * 60)
    print(f"共 {len(broker.clients)} 个连接，{broker.frames_since_start} 条消息")
    for client in broker.clients:
        print(
            f"  {client.short_id} "
            f"@ {client.peer} 订阅={sorted(client.subscriptions) or '-'} "
            f"发布={len(client.publishes)}"
        )
    print(_verdict(broker))
    print("=" * 60)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
