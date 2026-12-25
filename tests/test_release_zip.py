"""Tests for tools/release_zip.py and the HACS metadata beside it.

The archive layout is not cosmetic: HACS unpacks the zip into the config
directory and then looks for ``custom_components/<domain>``.  A rename that
only touches one of the two sides installs a component Home Assistant cannot
load, so the two are pinned to each other here instead of by memory.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "release_zip", ROOT / "tools" / "release_zip.py"
)
assert SPEC and SPEC.loader
release_zip = importlib.util.module_from_spec(SPEC)
sys.modules["release_zip"] = release_zip
SPEC.loader.exec_module(release_zip)


def _manifest() -> dict[str, Any]:
    path = release_zip.COMPONENT_DIR / "manifest.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _hacs() -> dict[str, Any]:
    return json.loads((ROOT / "hacs.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def archive(tmp_path_factory) -> tuple[Path, list[str]]:
    target = tmp_path_factory.mktemp("release") / "robam_roki.zip"
    count, size, _ = release_zip.build(target)
    with zipfile.ZipFile(target) as zf:
        names = zf.namelist()
    assert len(names) == count
    assert target.stat().st_size == size
    return target, names


def test_the_archive_root_is_where_the_component_actually_lives(archive):
    _, names = archive
    expected = release_zip.COMPONENT_DIR.relative_to(release_zip.REPO_ROOT)
    assert release_zip.ARCHIVE_ROOT == expected
    assert all(name.startswith(f"{expected.as_posix()}/") for name in names)


def test_hacs_installs_the_archive_under_the_domain_home_assistant_loads(archive):
    domain = _manifest()["domain"]
    _, names = archive
    assert release_zip.ARCHIVE_ROOT.name == domain
    assert f"{release_zip.ARCHIVE_ROOT.as_posix()}/manifest.json" in names


def test_the_hacs_manifest_ships_the_archive_this_script_builds():
    hacs = _hacs()
    assert hacs["zip_release"] is True
    # HACS matches the asset by name, so the script's default output has to be
    # exactly what the manifest promises.
    assert hacs["filename"] == "robam_roki.zip"


def test_the_archive_carries_no_caches_and_no_tests(archive):
    _, names = archive
    for name in names:
        parts = name.split("/")
        assert "__pycache__" not in parts
        assert not name.endswith((".pyc", ".pyo"))
        assert "tests" not in parts and "tests_ha" not in parts


def test_stale_caches_inside_the_component_are_skipped(tmp_path, monkeypatch):
    """A local build must not ship whatever the last test run left behind."""
    component = tmp_path / "custom_components" / "robam_roki"
    component.mkdir(parents=True)
    (component / "manifest.json").write_text("{}", encoding="utf-8")
    cache = component / "__pycache__"
    cache.mkdir()
    (cache / "coordinator.cpython-314.pyc").write_bytes(b"stale")
    # Tool caches hold plain files too, so dropping the directory matters on
    # its own -- a suffix filter would let these through.
    mypy = component / ".mypy_cache" / "3.14"
    mypy.mkdir(parents=True)
    (mypy / "coordinator.data.json").write_bytes(b"stale")
    (component / "leftover.pyo").write_bytes(b"stale")
    (component / ".DS_Store").write_bytes(b"stale")

    monkeypatch.setattr(release_zip, "COMPONENT_DIR", component)
    names = [path.name for path in release_zip.iter_files()]

    assert names == ["manifest.json"]
