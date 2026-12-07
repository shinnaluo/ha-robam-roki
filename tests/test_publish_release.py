"""Tests for the hand-run release publisher.

The GitHub calls are replaced by ``_FakeGitHub``: what matters here is that the
script refuses to publish a half-prepared version and that a successful run
verifies what it uploaded rather than trusting the upload call.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "publish_release", ROOT / "tools" / "publish_release.py"
)
assert SPEC and SPEC.loader
publisher = importlib.util.module_from_spec(SPEC)
sys.modules["publish_release"] = publisher
SPEC.loader.exec_module(publisher)


class _FakeGitHub:
    """Records calls and answers like the REST API, minus the network."""

    def __init__(self, *, tags=(), latest="v9.9.9", corrupt=False):
        self.tags = set(tags)
        self.latest = latest
        self.corrupt = corrupt
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []
        self.uploaded: list[str] = []
        self.zip_bytes = b""

    def request(self, method, path, payload=None, *, upload=False):
        self.calls.append((method, path, payload))
        if method == "GET" and path.endswith("/commits/main"):
            return {"sha": "a" * 40}
        if method == "GET" and "/git/ref/tags/" in path:
            tag = path.rsplit("/", 1)[-1]
            if tag in self.tags:
                return {"ref": f"refs/tags/{tag}"}
            raise publisher.PublishError(f"GET {path}: 404")
        if method == "POST" and path.endswith("/git/refs"):
            return {"object": {"sha": payload["sha"]}}
        if method == "POST" and path.endswith("/releases"):
            self.created = payload
            return {
                "upload_url": (
                    "https://uploads.github.com/repos/o/r/releases/1/assets{?name,label}"
                ),
                "html_url": "https://github.com/o/r/releases/tag/v1.2.3",
            }
        if method == "GET" and path.endswith("/releases/latest"):
            return {"tag_name": self.latest}
        raise AssertionError(f"unexpected call {method} {path}")

    def upload_asset(self, upload_url, path, name):
        self.uploaded.append(name)
        self.zip_bytes = Path(path).read_bytes()
        return {
            "name": name,
            "size": len(self.zip_bytes),
            "browser_download_url": "https://example.invalid/asset.zip",
        }

    def download(self, url):
        if self.corrupt:
            return b"not the archive"
        return self.zip_bytes


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A miniature repo: manifest + changelog + one component file."""
    component = tmp_path / "custom_components" / "robam_roki"
    component.mkdir(parents=True)
    (component / "manifest.json").write_text(
        json.dumps({"version": "1.2.3"}), encoding="utf-8"
    )
    (component / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [1.2.3]\n\n- fixed a thing\n\n## [1.2.2]\n\n- older\n",
        encoding="utf-8",
    )
    return tmp_path


def test_the_version_comes_from_the_manifest(repo: Path) -> None:
    assert publisher.read_version(repo) == "1.2.3"


def test_a_missing_manifest_version_is_refused(repo: Path) -> None:
    (repo / "custom_components" / "robam_roki" / "manifest.json").write_text(
        json.dumps({"version": ""}), encoding="utf-8"
    )
    with pytest.raises(publisher.PublishError):
        publisher.read_version(repo)


def test_the_changelog_section_becomes_the_release_body(repo: Path) -> None:
    notes = publisher.release_notes("1.2.3", repo)
    assert notes == "- fixed a thing"


def test_a_version_without_a_changelog_section_is_refused(repo: Path) -> None:
    # The failure this prevents: a release whose page only says "see commits".
    with pytest.raises(publisher.PublishError):
        publisher.release_notes("1.2.4", repo)


def test_an_existing_tag_stops_the_plan() -> None:
    github = _FakeGitHub(tags={"v1.2.3"})
    with pytest.raises(publisher.PublishError, match="already exists"):
        publisher.plan(github, "o/r", "1.2.3", "main")


def test_a_dry_run_creates_nothing(repo: Path, tmp_path: Path) -> None:
    github = _FakeGitHub()
    report = publisher.publish(
        github,
        repo="o/r",
        version="1.2.3",
        ref="main",
        zip_path=tmp_path / "robam_roki.zip",
        root=repo,
        dry_run=True,
        output=lambda *_: None,
    )
    assert report["dry_run"] is True
    assert github.uploaded == []
    assert not any(method == "POST" for method, _, _ in github.calls)


def test_a_release_is_tagged_uploaded_and_verified(repo: Path, tmp_path: Path) -> None:
    github = _FakeGitHub(latest="v1.2.3")
    report = publisher.publish(
        github,
        repo="o/r",
        version="1.2.3",
        ref="main",
        zip_path=tmp_path / "robam_roki.zip",
        root=repo,
        output=lambda *_: None,
    )

    assert github.uploaded == ["robam_roki.zip"]
    created = github.created
    assert created["tag_name"] == "v1.2.3"
    # HACS only offers full releases; a prerelease here would be invisible.
    assert created["prerelease"] is False
    assert created["draft"] is False
    assert created["body"] == "- fixed a thing"
    assert report["sha256"] == hashlib.sha256(github.zip_bytes).hexdigest()


def test_a_corrupted_upload_is_caught(repo: Path, tmp_path: Path) -> None:
    github = _FakeGitHub(latest="v1.2.3", corrupt=True)
    with pytest.raises(publisher.PublishError, match="digest mismatch"):
        publisher.publish(
            github,
            repo="o/r",
            version="1.2.3",
            ref="main",
            zip_path=tmp_path / "robam_roki.zip",
            root=repo,
            output=lambda *_: None,
        )


def test_a_release_that_does_not_become_latest_is_reported(
    repo: Path, tmp_path: Path
) -> None:
    github = _FakeGitHub(latest="v1.2.2")
    with pytest.raises(publisher.PublishError, match="latest"):
        publisher.publish(
            github,
            repo="o/r",
            version="1.2.3",
            ref="main",
            zip_path=tmp_path / "robam_roki.zip",
            root=repo,
            output=lambda *_: None,
        )
