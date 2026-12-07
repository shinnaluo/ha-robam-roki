"""Small helpers the options flow calls: pickers, files, formatting.

These are the parts of the flow that never touch the flow's own state: they
read a directory, clamp a number, or render a placeholder.  Keeping them out
of :mod:`config_flow` leaves that module to the step logic alone, and they can
be read (and reasoned about) without the Home Assistant flow machinery.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from homeassistant.helpers.selector import DeviceSelector, DeviceSelectorConfig

from .const import (
    DOMAIN,
    LEARN_DEFAULT_SECONDS,
    LEARN_MAX_SECONDS,
)

_LOGGER = logging.getLogger(__name__)

#: Draft profiles live next to the hand-written ones; the same layout the
#: draft_profile service writes with its CONFIG_SUBDIR/PROFILES_SUBDIR.
DRAFT_GLOB = "draft-*.yaml"


def _device_selector() -> Any:
    """The limited device picker shared by the draft and export steps."""
    return DeviceSelector(DeviceSelectorConfig(integration=DOMAIN))


def _services() -> Any:
    """Import the service helpers lazily.

    The draft and export steps reuse services.py (the driver, the fixture
    expectations, the file writer, the export composition) instead of growing a
    second implementation.  The import stays inside the call so importing this
    module never drags the whole service layer in.
    """
    from . import services

    return services


def _learn_summary(coordinator: Any) -> str:
    """What step 2 will use, shown above the device picker."""
    active = getattr(coordinator, "learn_active", None)
    if callable(active) and active():
        return (
            "学习会话仍在进行：先在 1. 里选「结束」，草稿才会带上刚学到的动作"
        )
    groups = getattr(coordinator, "_learned_groups", None)
    if isinstance(groups, dict) and any(groups.values()):
        return "内存中已有学习结果：选中对应设备后草稿会带上 controls"
    return (
        "当前没有可用的学习结果：生成的是只读草稿"
        "（可先做 1. 学习新设备控制）"
    )


def _async_in_executor(hass: Any, target: Any, *args: Any) -> Any:
    """Run one blocking helper off the event loop (an awaitable is returned).

    A harness double without an executor calls the helper directly: there is
    no event loop there to block.
    """
    add_executor_job = getattr(hass, "async_add_executor_job", None)
    if callable(add_executor_job):
        return add_executor_job(target, *args)
    return _as_awaitable(target(*args))


async def _as_awaitable(value: Any) -> Any:
    """Wrap a direct helper result so the caller can always await it."""
    return value


def _artefact_dirs(directory: str) -> tuple[Path, Path]:
    """The fixtures/ and exports/ siblings of the profiles directory."""
    base = Path(directory)
    return base.parent / "fixtures", base.parent / "exports"


def _list_drafts(directory: str) -> list[str]:
    """The draft profile file names (never any other profile), sorted."""
    return _list_files(Path(directory), DRAFT_GLOB)


def _list_files(directory: Path, pattern: str) -> list[str]:
    if not directory.is_dir():
        return []
    try:
        return [
            path.name
            for path in sorted(directory.glob(pattern))
            if path.is_file()
        ]
    except OSError as err:
        _LOGGER.debug("could not scan %s: %s", directory, err)
        return []


def _remove_drafts(directory: str) -> list[str]:
    """Delete every draft-*.yaml in the directory; return what was removed."""
    drafts = _list_drafts(directory)
    _remove_artefacts(directory, drafts, [], [])
    return [name for name in drafts if not (Path(directory) / name).exists()]


def _list_artefacts(directory: str) -> dict[str, list[str]]:
    """Drafts, fixtures and export bundles, grouped for the cleanup form."""
    fixtures_dir, exports_dir = _artefact_dirs(directory)
    return {
        "drafts": _list_drafts(directory),
        "fixtures": _list_files(fixtures_dir, "*.json"),
        "exports": _list_files(exports_dir, "*.md"),
    }


def _remove_selected(
    directory: str,
    drafts: bool,
    fixtures: bool,
    exports: bool,
) -> dict[str, int]:
    """Delete the ticked groups; listing happens inside the executor."""
    listings = _list_artefacts(directory)
    return _remove_artefacts(
        directory,
        listings["drafts"] if drafts else [],
        listings["fixtures"] if fixtures else [],
        listings["exports"] if exports else [],
    )


def _remove_artefacts(
    directory: str,
    drafts: list[str],
    fixtures: list[str],
    exports: list[str],
) -> dict[str, int]:
    """Delete the listed files; return how many of each group went away."""
    fixtures_dir, exports_dir = _artefact_dirs(directory)
    removed = {"drafts": 0, "fixtures": 0, "exports": 0}
    targets = [
        ("drafts", Path(directory)),
        ("fixtures", fixtures_dir),
        ("exports", exports_dir),
    ]
    names = {"drafts": drafts, "fixtures": fixtures, "exports": exports}
    for group, base in targets:
        for name in names[group]:
            try:
                (base / name).unlink()
            except OSError as err:
                _LOGGER.warning("could not delete %s: %s", name, err)
                continue
            removed[group] += 1
    return removed


def _clamp_duration(value: Any) -> int:
    """A learning duration inside the protocol window, defaulting to 300 s."""
    try:
        duration = int(value)
    except (TypeError, ValueError):
        return LEARN_DEFAULT_SECONDS
    return max(1, min(LEARN_MAX_SECONDS, duration))


def _learn_remaining_seconds(
    state: dict[str, Any], now: datetime | None = None
) -> int | None:
    """Seconds left in a learning session, or None when it has no deadline."""
    deadline = state.get("deadline")
    if not isinstance(deadline, datetime):
        return None
    current = now or datetime.now(UTC)
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=UTC)
    return max(0, int((deadline - current).total_seconds()))


def _learn_status_text(coordinator: Any) -> str:
    """The session line the learn step shows: device name and time left."""
    active = getattr(coordinator, "learn_active", None)
    if not callable(active) or not active():
        return "当前没有学习会话"
    state = getattr(coordinator, "_learn", None)
    if not isinstance(state, dict):
        return "学习进行中"
    guid = str(state.get("guid") or "")
    name = guid
    device_info = getattr(coordinator, "device_info_for", None)
    if callable(device_info) and guid:
        name = str((device_info(guid) or {}).get("name") or guid)
    remaining = _learn_remaining_seconds(state)
    if remaining is None:
        return f"{name}：学习进行中"
    return f"{name}：剩余 {remaining} 秒"


def _parse_levels(text: Any) -> list[int]:
    """Parse a comma separated ladder such as ``1,2,3,6``.

    Empty means "use the model table", so a blank field is accepted.
    """
    if text is None:
        return []
    if isinstance(text, (list, tuple)):
        chunks: list[Any] = list(text)
    else:
        chunks = str(text).replace("，", ",").split(",")
    levels: list[int] = []
    for chunk in chunks:
        chunk = str(chunk).strip()
        if not chunk:
            continue
        try:
            number = int(chunk)
        except ValueError:
            return []
        if number <= 0 or number in levels:
            return []
        levels.append(number)
    return sorted(levels)
