"""Local countdown state for ROBAM / ROKI hoods.

The appliance's own timer (command 144) only beeps at the deadline and keeps
running, so the integration owns the deadline: it shows the minutes left, adopts
a timer that was set on the panel or in the app, refines its deadline when the
hood reports a shorter one, and lets the coordinator send the off command at the
end.

This module is deliberately free of Home Assistant imports -- the clock is
injected and the timer scheduling stays in the coordinator -- so the state
machine can be exercised on its own.  The coordinator keeps the public
``countdown_*`` methods as thin wrappers, and the state stores are passed in by
reference, so ``coordinator._state("_countdowns")`` still sees the live dicts.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, MutableMapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from .api import as_int
from .const import COUNTDOWN_TOLERANCE_MINUTES

#: ``observe`` results: what the coordinator has to do about the timers.
UNCHANGED = "unchanged"
ADOPTED = "adopted"
CANCELLED = "cancelled"
RESCHEDULED = "rescheduled"
#: The countdown ended without us owning it: send the off command now.
SEND_OFF = "send_off"


@dataclass
class Countdown:
    """Local truth for one device's countdown."""

    deadline: datetime
    command_sent_at: float = 0.0
    last_display: int | None = None
    zero_reports: int = 0
    off_sent: bool = False
    handle: Callable[[], None] | None = None


def _utcnow() -> datetime:
    return datetime.now(UTC)


class CountdownBook:
    """Deadline bookkeeping for every device of one account."""

    def __init__(
        self,
        countdowns: MutableMapping[str, Countdown],
        last_positive: MutableMapping[str, int],
        strikes: MutableMapping[str, int],
        *,
        now: Callable[[], datetime] = _utcnow,
    ) -> None:
        self._countdowns = countdowns
        self._last_positive = last_positive
        self._strikes = strikes
        self._now = now

    # -- queries ----------------------------------------------------------

    def active(self, device_id: str) -> bool:
        return device_id in self._countdowns

    def deadline(self, device_id: str) -> datetime | None:
        state = self._countdowns.get(device_id)
        return None if state is None else state.deadline

    def remaining(self, device_id: str) -> int | None:
        """Minutes left on the local deadline, never increasing mid-run."""
        state = self._countdowns.get(device_id)
        if state is None:
            return None
        minutes = self.remaining_of(state)
        if state.last_display is not None:
            minutes = min(minutes, state.last_display)
        state.last_display = minutes
        return minutes

    def remaining_of(self, state: Countdown) -> int:
        seconds = (state.deadline - self._now()).total_seconds()
        if seconds <= 0:
            return 0
        return max(1, math.ceil(seconds / 60.0))

    def known_positive(self, device_id: str, reported_timing: int = 0) -> bool:
        """Whether a countdown is (or was) running, for the short-frame fix."""
        state = self._countdowns.get(device_id)
        if state is not None and self.remaining_of(state) > 0:
            return True
        if self._last_positive.get(device_id, 0) > 0:
            return True
        return reported_timing > 0

    # -- mutations --------------------------------------------------------

    def restore(self, device_id: str, properties: dict[str, Any]) -> bool:
        """Rebuild the timer from a cached snapshot; ``True`` if a timer exists."""
        if device_id in self._countdowns:
            return True
        reported = as_int((properties or {}).get("timing"), 0)
        if reported > 0:
            return self.arm(device_id, reported, sent=False)
        return False

    def cancel(self, device_id: str) -> Countdown | None:
        """Forget the countdown; the caller stops the timer it holds."""
        state = self._countdowns.pop(device_id, None)
        self._last_positive.pop(device_id, None)
        self._strikes.pop(device_id, None)
        return state

    def arm(self, device_id: str, minutes: int, *, sent: bool = True) -> bool:
        """Start (or restart) a countdown; ``False`` when minutes is 0."""
        minutes = max(0, int(minutes))
        if minutes <= 0:
            self._countdowns.pop(device_id, None)
            self._last_positive.pop(device_id, None)
            self._strikes.pop(device_id, None)
            return False
        self._countdowns[device_id] = Countdown(
            deadline=self._now() + timedelta(minutes=minutes),
            command_sent_at=time.monotonic() if sent else 0.0,
            last_display=minutes,
        )
        self._last_positive[device_id] = minutes
        self._strikes.pop(device_id, None)
        return True

    def stop(self, device_id: str) -> Countdown | None:
        """The auto-off ran: drop the state and report what was there."""
        self._last_positive.pop(device_id, None)
        return self._countdowns.pop(device_id, None)

    # -- reconciliation ---------------------------------------------------

    def observe(
        self,
        device_id: str,
        properties: dict[str, Any],
        *,
        auto_off: bool,
        grace_seconds: float,
    ) -> str:
        """Use an appliance report to confirm or refine the local deadline.

        Returns what the coordinator has to do with its timer: nothing, schedule
        one (the countdown was adopted or shortened), or forget it.
        """
        if not isinstance(properties, dict):
            return UNCHANGED
        reported: int | None = None
        if "timing" in properties:
            reported = as_int(properties.get("timing"), -1)
        work_status: int | None = None
        if "workStatus" in properties:
            work_status = as_int(properties.get("workStatus"), -1)

        state = self._countdowns.get(device_id)
        if state is None:
            if reported is not None and reported > 0:
                # Adopt a timer set on the app/panel (or rebuilt at startup).
                if self.arm(device_id, reported, sent=False):
                    return ADOPTED if auto_off else UNCHANGED
                return UNCHANGED
            send_off = self._fallback(
                device_id, reported, work_status, auto_off=auto_off
            )
            return SEND_OFF if send_off else UNCHANGED
        if reported is None:
            return UNCHANGED
        if (
            state.command_sent_at
            and time.monotonic() - state.command_sent_at < grace_seconds
        ):
            # A stale snapshot right after our command: ignore it.
            return UNCHANGED
        remaining = self.remaining_of(state)
        if reported == 0:
            if remaining <= COUNTDOWN_TOLERANCE_MINUTES:
                return UNCHANGED
            state.zero_reports += 1
            if state.zero_reports >= 2:
                # Two confirmations and more than a minute left: the device
                # truth is that the countdown was cancelled on the panel.
                self.cancel(device_id)
                return CANCELLED
            return UNCHANGED
        state.zero_reports = 0
        if reported > remaining + COUNTDOWN_TOLERANCE_MINUTES:
            # Stale snapshot: the display only goes down during one countdown.
            return UNCHANGED
        if reported < remaining:
            state.deadline = self._now() + timedelta(minutes=reported)
            state.last_display = reported
            return RESCHEDULED if auto_off else UNCHANGED
        return UNCHANGED

    def _fallback(
        self,
        device_id: str,
        reported: int | None,
        work_status: int | None,
        *,
        auto_off: bool,
    ) -> bool:
        """Last resort for timers we never owned (app/panel, HA restart).

        Returns ``True`` when the caller should send the off command itself.
        """
        last_positive = self._last_positive.get(device_id, 0)
        if (
            reported == 0
            and work_status == 1
            and last_positive > 0
            and auto_off
        ):
            strikes = self._strikes.get(device_id, 0) + 1
            self._strikes[device_id] = strikes
            if strikes >= 2:
                self._strikes[device_id] = 0
                self._last_positive.pop(device_id, None)
                return True
            return False
        self._strikes.pop(device_id, None)
        return False

    def coerce_short_frame_timing(
        self, device_id: str, properties: dict[str, Any]
    ) -> dict[str, Any]:
        """Reinterpret a short-frame 2 as the countdown while one is running.

        decode_fan_message mirrors FanMsgMar case 131 verbatim: on a short
        frame the value 2 means the wifi signal, so a genuine 2-minute
        countdown would disappear (the display jumps 3 -> 1).  The decoder
        stays stateless exactly like the app; the correction belongs here,
        where the device's previous timing is known.
        """
        if "timing" in properties or properties.get("wifi") != 2:
            return properties
        if not self.known_positive(device_id):
            return properties
        fixed = dict(properties)
        fixed.pop("wifi", None)
        fixed["timing"] = 2
        return fixed
