"""Learning mode: passively record what the official App sends.

Split out of :mod:`coordinator` so the polling/countdown machinery and the
frame-capture state machine can be read separately.  Nothing here owns any
state of its own beyond the session dict kept in ``self._learn``; the mixin
relies on the coordinator for the device table, the current snapshot and the
state bag (``_state``), which is why it is a mixin and not a separate object.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from .api import RokiApiError
from .const import LEARN_DEFAULT_SECONDS, LEARN_MAX_SECONDS
from . import learn

_LOGGER = logging.getLogger(__name__)


class LearnMixin:
    """Methods the coordinator exposes for the learning session.

    The host class provides ``_state``, ``_now``, ``_snapshot_for`` and
    ``device_info_for``; this mixin owns only the capture session itself.
    """

    def learn_active(self) -> bool:
        return self.__dict__.get("_learn") is not None

    def learn_start(
        self, device_id: str, duration: int = LEARN_DEFAULT_SECONDS
    ) -> dict[str, Any]:
        """Start passively recording the frames the official App sends."""
        if self.learn_active():
            raise RokiApiError(
                "learning already running for another device"
            )
        seconds = max(1, min(LEARN_MAX_SECONDS, int(duration)))
        properties = self._snapshot_for(device_id)
        state = learn.new_session(
            device_id,
            properties,
            seconds,
            now=self._now(),
            monotonic=time.monotonic(),
        )
        seconds = state["seconds"]
        self._learn = state
        self._state("_learned_groups").pop(device_id, None)
        state["cancel"] = self._schedule_learn_timeout(seconds)
        name = self.device_info_for(device_id).get("name") or device_id
        self._notify(
            f"已开始学习 {name}（最长 {seconds} 秒，到时间会自动结束，"
            "也可以手动提前结束）。\n"
            "现在用官方 App 操作你要的功能；学习期间不会发送任何命令。",
            title="ROBAM ROKI 学习模式",
        )
        return {
            "device_id": device_id,
            "expires_at": state["deadline"].isoformat(),
        }

    def _schedule_learn_timeout(self, seconds: int) -> Any | None:
        """Schedule the auto-stop with the real Home Assistant helper.

        HomeAssistant has no async_call_later method (the first real-device
        run failed with "Unknown error" because of that); the helper lives in
        homeassistant.helpers.event and is imported lazily so the offline test
        harness can skip it.
        """
        try:
            from homeassistant.helpers.event import async_call_later
        except ImportError:  # offline test harness without the helper
            return None
        return async_call_later(
            self.hass, seconds, self._async_learn_timeout
        )

    async def _async_learn_timeout(self, now: Any = None) -> None:
        """The duration elapsed: stop the session through the shared path."""
        if self.learn_active():
            await self.learn_stop()

    def _clear_learn_session(self) -> None:
        """Drop the buffer and its timer (reload, unload, or stop)."""
        state = self.__dict__.get("_learn")
        self._learn = None
        if state is None:
            return
        cancel = state.get("cancel")
        if cancel is not None:
            try:
                cancel()
            except Exception:
                _LOGGER.debug(
                    "cancelling the learning timer failed", exc_info=True
                )

    async def learn_stop(
        self, device_id: str | None = None
    ) -> dict[str, Any]:
        """Finish the session, group the frames and return the actions."""
        state = self.__dict__.get("_learn")
        if state is None:
            return {"device_id": None, "actions": []}
        if device_id is not None and str(device_id) != str(state["guid"]):
            raise RokiApiError("learning is running for a different device")
        self._clear_learn_session()
        self._close_learn_group(state)
        self._state("_learned_groups")[str(state["guid"])] = list(
            state["groups_detail"]
        )
        actions = learn.result_actions(state)
        self._notify(
            learn.result_text(
                self._device_name(str(state["guid"])),
                str(state["guid"]),
                actions,
                truncated=bool(state.get("truncated")),
            ),
            title="ROBAM ROKI 学习模式",
        )
        return {
            "device_id": state["guid"],
            "actions": actions,
            "truncated": bool(state.get("truncated")),
        }

    def learned_controls(self, device_id: str) -> list[dict[str, Any]]:
        """The last learning session's groups, grouped for the drafter.

        Memory only: a reload clears them, so the draft must be generated in
        the same session that learned the actions.
        """
        groups = self._state("_learned_groups").get(device_id) or []
        return [
            {
                "frames": [dict(frame) for frame in group.get("frames", [])],
                "observed": dict(group.get("observed") or {}),
            }
            for group in groups
        ]

    def _record_learn_frame(self, topic: str, payload: bytes) -> None:
        """Hand one inbound frame to the learn buffer, if a session runs."""
        state = self.__dict__.get("_learn")
        if state is None:
            return
        client = self.__dict__.get("client")
        learn.record_frame(
            state,
            topic,
            payload,
            snapshot=self._snapshot_for(str(state["guid"])),
            app_guid=str(getattr(client, "app_guid", "") or "") or None,
        )

    def _snapshot_for(self, device_id: str) -> dict[str, Any] | None:
        """The properties the coordinator currently holds for a device.

        ``None`` when it holds none at all (no seed data yet, or every poll for
        it just failed): an empty dict would be read as "the appliance reports
        nothing", and the learning diff would then claim every property had
        been cleared.
        """
        data = self.__dict__.get("data") or {}
        if device_id not in data:
            return None
        return dict(data[device_id] or {})

    def _close_learn_group(self, state: dict[str, Any]) -> None:
        """Attach the property diff observed at the end of the current group."""
        learn.close_group(state, self._snapshot_for(str(state["guid"])))

    def _device_name(self, device_id: str) -> str:
        return self.device_info_for(device_id).get("name") or device_id

    def _notify(self, message: str, *, title: str) -> None:
        """Create a persistent notification without depending on HA at import."""
        try:
            from homeassistant.components import persistent_notification
        except ImportError:  # offline test harness without the component
            return
        try:
            persistent_notification.async_create(
                self.hass, message, title=title
            )
        except Exception:
            _LOGGER.debug(
                "could not create a learning notification", exc_info=True
            )

