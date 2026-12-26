"""The entry hooks in ``__init__.py`` that touch the user's own files.

Three of them have no Home Assistant around them worth speaking of and were
untested: the one-time plaintext-password migration, the unload that stops the
push tasks, and the removal that deletes generated drafts.  Two of those run on
data the user cannot get back -- a wrong glob under ``<config>/robam_roki``
deletes hand-written profiles, and a wrong migration leaves the password in
``.storage`` -- so they are pinned here rather than left to the HA test
harness that this environment cannot run.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path
from typing import Any

import pytest

COMPONENT = (
    Path(__file__).resolve().parents[1] / "custom_components" / "robam_roki"
)
PACKAGE = "roki_entry_lifecycle_test"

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


const = _load("const")
api = _load("api")
init = _load("__init__")


class _Entry:
    def __init__(self, data: dict[str, Any] | None = None) -> None:
        self.data = dict(data or {})
        self.entry_id = "test"
        self.title = "13800000000"
        self.options: dict[str, Any] = {}


class _ConfigEntries:
    def __init__(self) -> None:
        self.writes: list[dict[str, Any]] = []

    def async_update_entry(self, entry: _Entry, *, data: dict[str, Any]) -> None:
        self.writes.append(data)
        entry.data = data


class _Hass:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.config_entries = _ConfigEntries()
        self.config = types.SimpleNamespace(path=self._path)

    def _path(self, *parts: str) -> str:
        return str(self.root.joinpath(*parts))

    async def async_add_executor_job(self, func, *args):
        return func(*args)


# -- the password migration ---------------------------------------------


def test_a_stored_plaintext_password_becomes_its_digest(tmp_path: Path) -> None:
    """The one-time migration is the only thing that removes the plaintext.

    Entries from before 0.7.0 kept the App password verbatim in ``.storage``.
    If this stops running the secret simply stays there, and nothing else in
    the integration ever looks at ``CONF_PASSWORD`` again.
    """
    hass = _Hass(tmp_path)
    entry = _Entry(
        {const.CONF_PHONE: "13800000000", const.CONF_PASSWORD: "s3cret"}
    )

    init._migrate_stored_password(hass, entry)  # type: ignore[arg-type]

    assert const.CONF_PASSWORD not in entry.data
    assert entry.data[const.CONF_PASSWORD_HASH] == api.hash_password("s3cret")
    assert entry.data[const.CONF_PHONE] == "13800000000"
    assert len(hass.config_entries.writes) == 1


def test_a_hashed_entry_is_left_alone(tmp_path: Path) -> None:
    """No plaintext, no write: the migration must not rewrite on every start."""
    hass = _Hass(tmp_path)
    entry = _Entry({"phone": "13800000000", const.CONF_PASSWORD_HASH: "digest"})

    init._migrate_stored_password(hass, entry)  # type: ignore[arg-type]

    assert hass.config_entries.writes == []
    assert entry.data[const.CONF_PASSWORD_HASH] == "digest"


def test_an_existing_digest_survives_a_leftover_plaintext(tmp_path: Path) -> None:
    """Both fields present: drop the plaintext, keep the digest that works."""
    hass = _Hass(tmp_path)
    entry = _Entry(
        {
            const.CONF_PASSWORD: "old-plain",
            const.CONF_PASSWORD_HASH: "already-hashed",
        }
    )

    init._migrate_stored_password(hass, entry)  # type: ignore[arg-type]

    assert const.CONF_PASSWORD not in entry.data
    assert entry.data[const.CONF_PASSWORD_HASH] == "already-hashed"


# -- what removal deletes -----------------------------------------------


def test_removal_deletes_generated_drafts_and_nothing_else(tmp_path: Path) -> None:
    """The glob is the whole safety story: ``mine.yaml`` is the user's file.

    Drafts are loaded as user profiles on the next install, so a stale one
    silently changes behaviour -- they go.  Hand-written profiles, fixtures and
    exports are the user's own work and must survive, only counted.
    """
    root = tmp_path / "robam_roki"
    profiles = root / "profiles"
    profiles.mkdir(parents=True)
    (profiles / "draft-abc.yaml").write_text("x", encoding="utf-8")
    (profiles / "draft-def.yaml").write_text("x", encoding="utf-8")
    (profiles / "mine.yaml").write_text("x", encoding="utf-8")
    (root / "fixtures").mkdir()
    (root / "fixtures" / "frame.json").write_text("{}", encoding="utf-8")

    removed, leftover = init._remove_drafts(root)

    assert removed == 2
    assert not (profiles / "draft-abc.yaml").exists()
    assert not (profiles / "draft-def.yaml").exists()
    assert (profiles / "mine.yaml").exists()
    assert (root / "fixtures" / "frame.json").exists()
    assert leftover == 2


def test_removal_leaves_a_draft_outside_the_profiles_directory(tmp_path: Path) -> None:
    """Only ``profiles/draft-*.yaml`` is generated output.

    A ``draft-`` name somewhere else under the artifact root is not something
    this integration writes, so the glob must stay non-recursive -- widening it
    would start deleting files the integration never created.
    """
    root = tmp_path / "robam_roki"
    (root / "fixtures").mkdir(parents=True)
    stray = root / "fixtures" / "draft-old.yaml"
    stray.write_text("x", encoding="utf-8")
    (root / "profiles" / "nested").mkdir(parents=True)
    nested = root / "profiles" / "nested" / "draft-inner.yaml"
    nested.write_text("x", encoding="utf-8")

    removed, leftover = init._remove_drafts(root)

    assert removed == 0
    assert stray.exists()
    assert nested.exists()
    assert leftover == 2


def test_removal_on_a_fresh_install_reports_nothing(tmp_path: Path) -> None:
    removed, leftover = init._remove_drafts(tmp_path / "never-created")

    assert (removed, leftover) == (0, 0)


def test_removal_tells_the_user_where_the_leftovers_are(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """A silent removal would leave orphaned drafts nobody knows about."""
    root = tmp_path / "robam_roki"
    (root / "profiles").mkdir(parents=True)
    (root / "profiles" / "draft-a.yaml").write_text("x", encoding="utf-8")
    (root / "profiles" / "mine.yaml").write_text("x", encoding="utf-8")

    hass = _Hass(tmp_path)
    calls: list[tuple[str, str]] = []

    fake = types.SimpleNamespace(
        async_create=lambda _hass, message, title=None: calls.append(
            (message, title or "")
        )
    )
    import homeassistant.components as ha_components

    monkeypatch.setattr(
        ha_components, "persistent_notification", fake, raising=False
    )
    monkeypatch.setitem(
        sys.modules, "homeassistant.components.persistent_notification", fake
    )

    asyncio.run(init.async_remove_entry(hass, _Entry()))  # type: ignore[arg-type]

    assert len(calls) == 1
    message, title = calls[0]
    assert "1 个自动生成的草稿" in message
    assert "ROBAM ROKI" in title
    assert not (root / "profiles" / "draft-a.yaml").exists()
    assert (root / "profiles" / "mine.yaml").exists()


def test_removal_is_quiet_when_nothing_is_left(tmp_path: Path, monkeypatch: Any) -> None:
    root = tmp_path / "robam_roki"
    (root / "profiles").mkdir(parents=True)
    (root / "profiles" / "draft-a.yaml").write_text("x", encoding="utf-8")

    hass = _Hass(tmp_path)
    calls: list[str] = []
    fake = types.SimpleNamespace(
        async_create=lambda _hass, message, title=None: calls.append(message)
    )
    import homeassistant.components as ha_components

    monkeypatch.setattr(
        ha_components, "persistent_notification", fake, raising=False
    )
    monkeypatch.setitem(
        sys.modules, "homeassistant.components.persistent_notification", fake
    )

    asyncio.run(init.async_remove_entry(hass, _Entry()))  # type: ignore[arg-type]

    assert calls == []
    assert (root / "profiles").is_dir()


# -- unloading ----------------------------------------------------------


class _Coordinator:
    def __init__(self) -> None:
        self.stopped = 0

    async def async_stop_push(self) -> None:
        self.stopped += 1


def _unload_harness(unload_ok: bool) -> tuple[_Hass, _Entry, _Coordinator]:
    hass = _Hass(Path("/tmp"))
    entry = _Entry()
    coordinator = _Coordinator()
    entry.runtime_data = types.SimpleNamespace(coordinator=coordinator)

    async def _unload_platforms(_entry, _platforms) -> bool:
        return unload_ok

    hass.config_entries.async_unload_platforms = _unload_platforms  # type: ignore[attr-defined]
    return hass, entry, coordinator


def test_unload_stops_the_push_tasks() -> None:
    """A leftover task would keep polling a client nobody owns any more."""
    hass, entry, coordinator = _unload_harness(True)

    assert asyncio.run(init.async_unload_entry(hass, entry)) is True  # type: ignore[arg-type]
    assert coordinator.stopped == 1


def test_a_failed_unload_keeps_the_push_tasks_running() -> None:
    """Half-unloaded platforms still need their data; tearing it down is worse."""
    hass, entry, coordinator = _unload_harness(False)

    assert asyncio.run(init.async_unload_entry(hass, entry)) is False  # type: ignore[arg-type]
    assert coordinator.stopped == 0


# -- opening the account ------------------------------------------------
#
# The mapping in async_setup_entry is the difference between "ask the user"
# and "try again later": a refused login must raise ConfigEntryAuthFailed
# (Home Assistant then starts reauth and keeps retrying on its own), while an
# unreachable cloud must raise ConfigEntryNotReady.  Swapping them either
# leaves a user with a changed password staring at a silent retry loop, or
# turns a router reboot into a demand for credentials.


def _open_harness(monkeypatch: Any, error: Exception) -> tuple[_Hass, _Entry]:
    hass = _Hass(Path("/tmp"))
    entry = _Entry()

    async def _fail(_client: Any, _data: Any) -> Any:
        raise error

    monkeypatch.setattr(init, "async_open_account", _fail)
    return hass, entry


def test_a_refused_login_asks_the_user_to_sign_in_again(
    monkeypatch: Any,
) -> None:
    hass, entry = _open_harness(monkeypatch, api.RokiAuthError("bad password"))

    with pytest.raises(init.ConfigEntryAuthFailed):
        asyncio.run(init.async_setup_entry(hass, entry))  # type: ignore[arg-type]


def test_an_unreachable_cloud_is_a_retry_not_a_reauth(
    monkeypatch: Any,
) -> None:
    """With no cache there is nothing to publish, so let HA back off."""
    hass, entry = _open_harness(monkeypatch, api.RokiError("dns"))

    with pytest.raises(init.ConfigEntryNotReady):
        asyncio.run(init.async_setup_entry(hass, entry))  # type: ignore[arg-type]
