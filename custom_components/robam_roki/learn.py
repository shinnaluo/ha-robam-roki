"""Learning mode: passively record the frames the official App sends.

The point is to capture commands this integration does not understand yet, so
everything here works on the raw MQTT payload *before* decoding: the first 17
bytes are the sender's guid, byte 17 is the command and the rest is the body.

The state machine is kept free of Home Assistant imports on purpose.  A session
is a plain dict (the coordinator stores it as ``_learn``) so a reload drops it
with no cleanup, and the four transitions -- start, record, close a group,
finish -- are functions that take that dict.  The coordinator owns the timer,
the notification text and the "which device is this" lookup; this module only
decides what counts as one action and what each action observed.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from typing import Any

from .const import (
    LEARN_GAP_SECONDS,
    LEARN_MAX_ACTIONS,
    LEARN_MAX_BODY_BYTES,
    LEARN_MAX_GROUPS,
    LEARN_MAX_SECONDS,
)
from .draft import strip_frame_envelope

#: Frames the official App sends just to read state (130 poll, 128 query).
#: Real-device evidence: 60+ of the 68 recorded "actions" were these read-only
#: frames, and their steady beat kept refreshing the group gap.
IGNORED_LEARN_COMMANDS = frozenset({128, 130})

#: A payload shorter than this cannot carry a guid + command + body.
MIN_FRAME_BYTES = 18


def device_from_topic(topic: str) -> str | None:
    """Recover the device guid from a MQTT topic (/u/R8229/000000000000)."""
    parts = str(topic).split("/")
    if len(parts) < 4:
        return None
    guid = parts[2] + parts[3]
    return guid or None


def snapshot_diff(
    before: dict[str, Any] | None, after: dict[str, Any] | None
) -> dict[str, dict[str, Any]]:
    """The property changes between two snapshots: key -> {from, to}.

    ``None`` means "this device has no properties right now" -- before the
    first successful poll, or after a poll cycle that failed for it.  That is
    not the same as an empty snapshot: diffing against it would report every
    key as removed from a state the appliance never left.
    """
    if before is None or after is None:
        return {}
    observed: dict[str, dict[str, Any]] = {}
    for key in sorted(set(before) | set(after)):
        old = before.get(key)
        new = after.get(key)
        if old != new:
            observed[str(key)] = {"from": old, "to": new}
    return observed


def new_session(
    guid: str,
    properties: dict[str, Any] | None,
    seconds: int,
    *,
    now: datetime | None = None,
    monotonic: float | None = None,
) -> dict[str, Any]:
    """The buffer for one session, plus the deadline its timer is set for."""
    started = now or datetime.now()
    started_monotonic = time.monotonic() if monotonic is None else monotonic
    clamped = max(1, min(LEARN_MAX_SECONDS, int(seconds)))
    return {
        "guid": str(guid),
        "started_at": started,
        "started_monotonic": started_monotonic,
        "deadline": started + timedelta(seconds=clamped),
        # ``None`` until the coordinator holds real properties for the device;
        # the first diff is then empty instead of "everything was just set".
        "last_snapshot": dict(properties) if properties is not None else None,
        "actions": [],
        "groups_detail": [],
        "group_start": 0,
        "groups": 0,
        "last_frame_at": None,
        "cancel": None,
        "truncated": False,
        "seconds": clamped,
    }


def record_frame(
    state: dict[str, Any],
    topic: str,
    payload: bytes,
    *,
    snapshot: dict[str, Any] | None = None,
    app_guid: str | None = None,
    monotonic: float | None = None,
) -> bool:
    """Record one inbound frame, returning whether it was kept.

    Rejected frames: anything for another device, read-only polls/queries (they
    would also refresh the gap and collapse the session into one group), the
    appliance reporting its own state, and our own commands.
    """
    if len(payload) < MIN_FRAME_BYTES:
        return False
    device_id = device_from_topic(topic)
    if device_id is None or device_id != str(state["guid"]):
        return False
    if payload[17] in IGNORED_LEARN_COMMANDS:
        return False
    try:
        source = payload[:17].decode("ascii")
    except UnicodeDecodeError:
        return False
    if source == device_id:
        return False
    if app_guid and source == str(app_guid):
        return False

    now = time.monotonic() if monotonic is None else monotonic
    last = state["last_frame_at"]
    if last is None:
        state["groups"] = 1
    elif now - last > LEARN_GAP_SECONDS:
        close_group(state, snapshot)
        if state["groups"] >= LEARN_MAX_GROUPS:
            # Both caps stop the recording rather than the session: the buffer
            # is bounded, the user still gets the frames captured so far, and
            # the flag tells them why it stopped early.
            state["truncated"] = True
            return False
        state["groups"] += 1
    if len(state["actions"]) >= LEARN_MAX_ACTIONS:
        state["truncated"] = True
        return False
    body = payload[MIN_FRAME_BYTES:]
    state["actions"].append(
        {
            "offset_ms": int((now - state["started_monotonic"]) * 1000),
            "command": payload[17],
            "body_hex": strip_frame_envelope(body[:LEARN_MAX_BODY_BYTES].hex()),
            "truncated": len(body) > LEARN_MAX_BODY_BYTES,
            "observed": {},
        }
    )
    state["last_frame_at"] = now
    return True


def close_group(
    state: dict[str, Any], snapshot: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Attach the property diff observed at the end of the current group.

    ``snapshot`` is the coordinator's current properties, or ``None`` when it
    holds none for this device.  A missing snapshot keeps the previous baseline
    and records an empty observation, so a failed poll cycle cannot fabricate
    "the appliance turned everything off".

    Returns the diff that was recorded, or None when the group was empty.
    """
    actions = state["actions"]
    start = state["group_start"]
    if start >= len(actions):
        return None
    observed = snapshot_diff(state["last_snapshot"], snapshot)
    if snapshot is not None:
        state["last_snapshot"] = dict(snapshot)
    group_actions = actions[start:]
    for action in group_actions:
        action["observed"] = observed
    state["groups_detail"].append(
        {
            "frames": [
                {"command": action["command"], "body_hex": action["body_hex"]}
                for action in group_actions
            ],
            "observed": observed,
        }
    )
    state["group_start"] = len(actions)
    return observed


def result_actions(state: dict[str, Any]) -> list[dict[str, Any]]:
    """The session's frames, numbered from 1 for the user-facing summary."""
    return [
        {
            "index": index + 1,
            "command": action["command"],
            "body_hex": action["body_hex"],
            "observed": action["observed"],
            "truncated": action["truncated"],
        }
        for index, action in enumerate(state["actions"])
    ]


def result_text(
    name: str,
    device_id: str,
    actions: list[dict[str, Any]],
    *,
    truncated: bool = False,
) -> str:
    """The notification shown when a session ends."""
    if not actions:
        return (
            f"学习结束：{name} 没有记录到任何动作。\n"
            "请确认官方 App 与 HA 登录的是同一个云端账号，"
            "且操作确实发到了这台设备。\n"
            "失败分支：python tools/roki_cli.py collect "
            f"--device {device_id} --mark <标签>，然后 "
            "python tools/roki_cli.py draft <bundle>。"
        )
    lines = [f"学习结束：{name} 共 {len(actions)} 个动作："]
    for action in actions:
        line = (
            f"  #{action['index']} command={action['command']} "
            f"body={action['body_hex']}"
        )
        if action["truncated"]:
            line += f"（body 已截断到 {LEARN_MAX_BODY_BYTES} 字节）"
        observed = action.get("observed") or {}
        if observed:
            effects = ", ".join(
                f"{key} {change['from']}→{change['to']}"
                for key, change in observed.items()
            )
            line += f"（观察到 {effects}）"
        lines.append(line)
    if truncated:
        lines.append(
            f"（已到记录上限（{LEARN_MAX_GROUPS} 组 / {LEARN_MAX_ACTIONS} 个动作），"
            "后面的动作没有记录；若还需要更多，可以再开一次学习）"
        )
    return "\n".join(lines)


__all__ = [
    "IGNORED_LEARN_COMMANDS",
    "MIN_FRAME_BYTES",
    "close_group",
    "device_from_topic",
    "new_session",
    "record_frame",
    "result_actions",
    "result_text",
    "snapshot_diff",
]
