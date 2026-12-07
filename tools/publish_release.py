"""Cut a GitHub release for this integration without the Actions runner.

Actions has never executed a single job for this repository (``total_count``
stays 0 even with both workflows active and enabled), so a release has to be
publishable from a maintainer's machine.  Doing that by hand is where the
mistakes live: a stale zip, a tag pointing at the wrong commit, a prerelease
HACS will not show, a forgotten changelog entry.  This script performs the
whole sequence and, more usefully, refuses to start when one of those
preconditions is already broken.

Usage::

    set GITHUB_TOKEN=...            # or read from HKCU\\Environment
    python tools/publish_release.py --check
    python tools/publish_release.py --commit main
    python tools/publish_release.py --commit main --dry-run

What it does, in order:

1. reads the version from ``manifest.json`` and the matching ``CHANGELOG.md``
   section (both must exist and agree);
2. resolves ``--commit`` (default ``main``) to a SHA and refuses if the tag
   already exists;
3. builds the archive with :mod:`release_zip` -- the same code the workflow
   would have run;
4. creates an annotated tag, a **non-prerelease** release (HACS hides
   prereleases), uploads ``robam_roki.zip`` and downloads it again to compare
   the digest;
5. prints the release URL.

``--check`` stops before any write, so it is safe to run on every bump.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
ASSET_NAME = "robam_roki.zip"
API = "https://api.github.com"
UPLOAD_API = "https://uploads.github.com"

sys.path.insert(0, str(Path(__file__).resolve().parent))

from release_zip import build  # noqa: E402  (path is set up above)


class PublishError(RuntimeError):
    """A precondition or API answer that makes publishing pointless."""


# -- version and changelog -------------------------------------------------


def read_version(root: Path = REPO_ROOT) -> str:
    manifest = json.loads(
        (root / "custom_components" / "robam_roki" / "manifest.json").read_text(
            "utf-8"
        )
    )
    version = str(manifest.get("version", "")).strip()
    if not version:
        raise PublishError("manifest.json has no version")
    return version


def changelog_section(text: str, version: str) -> str:
    """The body of ``## [version]`` in a Keep-a-Changelog file, or ``""``."""
    headings = ("## [{}]".format(version), "## {}".format(version))
    start = -1
    for heading in headings:
        index = text.find(heading)
        if index >= 0:
            start = index
            break
    if start < 0:
        return ""
    body_start = text.find("\n", start)
    if body_start < 0:
        return ""
    next_heading = text.find("\n## ", body_start)
    end = len(text) if next_heading < 0 else next_heading
    return text[body_start:end].strip()


def release_notes(version: str, root: Path = REPO_ROOT) -> str:
    """The release body: the changelog section, or a refusal to publish."""
    changelog = root / "CHANGELOG.md"
    if not changelog.exists():
        raise PublishError("CHANGELOG.md is missing")
    section = changelog_section(changelog.read_text("utf-8"), version)
    if not section:
        raise PublishError(f"CHANGELOG.md has no section for {version}")
    return section


# -- GitHub REST -----------------------------------------------------------


class GitHub:
    """The few calls publishing needs, with the token kept out of logs."""

    def __init__(self, token: str, *, api: str = API, upload_api: str = UPLOAD_API):
        if not token:
            raise PublishError(
                "no token: set GITHUB_TOKEN or add it to HKCU\\Environment"
            )
        self._token = token
        self._api = api.rstrip("/")
        self._upload_api = upload_api.rstrip("/")

    # -- plumbing --

    def _open(self, request: urllib.request.Request) -> bytes:
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.read()
        except urllib.error.HTTPError as err:
            detail = err.read().decode("utf-8", "replace")[:400]
            raise PublishError(f"{request.get_method()} {request.full_url}: {err.code} {detail}") from err

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        upload: bool = False,
    ) -> Any:
        base = self._upload_api if upload else self._api
        data = None
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "robam-roki-publisher",
        }
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            base + path, data=data, headers=headers, method=method
        )
        raw = self._open(request)
        return json.loads(raw) if raw.strip() else {}

    def upload_asset(self, upload_url: str, path: Path, name: str) -> Any:
        """POST the archive to the release's upload template."""
        template = upload_url.split("{", 1)[0]
        if template.startswith(self._api):
            template = self._upload_api + template[len(self._api) :]
        request = urllib.request.Request(
            f"{template}?name={name}",
            data=path.read_bytes(),
            headers={
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/zip",
                "User-Agent": "robam-roki-publisher",
            },
            method="POST",
        )
        return json.loads(self._open(request))

    def download(self, url: str) -> bytes:
        request = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {self._token}",
                "User-Agent": "robam-roki-publisher",
            },
        )
        return self._open(request)


# -- the release itself ----------------------------------------------------


def resolve_commit(github: GitHub, repo: str, ref: str) -> str:
    answer = github.request("GET", f"/repos/{repo}/commits/{ref}")
    return str(answer["sha"])


def plan(
    github: GitHub, repo: str, version: str, ref: str, *, root: Path = REPO_ROOT
) -> dict[str, Any]:
    """Everything publishing needs, gathered before the first write."""
    tag = f"v{version}"
    commit = resolve_commit(github, repo, ref)
    try:
        github.request("GET", f"/repos/{repo}/git/ref/tags/{tag}")
    except PublishError:
        pass  # absent, which is what we want
    else:
        raise PublishError(f"tag {tag} already exists")
    return {"tag": tag, "commit": commit, "notes": release_notes(version, root)}


def publish(
    github: GitHub,
    *,
    repo: str,
    version: str,
    ref: str,
    zip_path: Path,
    dry_run: bool = False,
    root: Path = REPO_ROOT,
    output=print,
) -> dict[str, Any]:
    """Tag, release, upload and verify.  Returns a small report."""
    details = plan(github, repo, version, ref, root=root)
    files, size, digest = build(zip_path)
    output(f"version {version} @ {details['commit'][:12]}  {files} files / {size} B")
    output(f"sha256 {digest}")
    if dry_run:
        output("dry run: nothing was created")
        return {"tag": details["tag"], "sha256": digest, "dry_run": True}

    tag_ref = github.request(
        "POST",
        f"/repos/{repo}/git/refs",
        {"ref": f"refs/tags/{details['tag']}", "sha": details["commit"]},
    )
    output(f"tag {details['tag']} -> {tag_ref.get('object', {}).get('sha', '')[:12]}")

    release = github.request(
        "POST",
        f"/repos/{repo}/releases",
        {
            "tag_name": details["tag"],
            "target_commitish": details["commit"],
            "name": version,
            "body": details["notes"],
            # HACS does not offer prereleases, so a version bump is always a
            # full release; that is a policy, not an accident.
            "prerelease": False,
            "draft": False,
        },
    )
    asset = github.upload_asset(release["upload_url"], zip_path, ASSET_NAME)
    output(f"asset {asset.get('name')} {asset.get('size')} B")

    downloaded = github.download(str(asset["browser_download_url"]))
    published = hashlib.sha256(downloaded).hexdigest()
    if published != digest:
        raise PublishError(
            f"asset digest mismatch: built {digest}, served {published}"
        )
    latest = github.request("GET", f"/repos/{repo}/releases/latest")
    if latest.get("tag_name") != details["tag"]:
        raise PublishError(
            f"github latest is {latest.get('tag_name')!r}, expected {details['tag']!r}"
        )
    output(f"released {release['html_url']}")
    return {
        "tag": details["tag"],
        "url": release["html_url"],
        "sha256": digest,
        "bytes": size,
    }


def token_from_environment() -> str:
    """``GITHUB_TOKEN`` from the environment, else from the user hive."""
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        return token
    if os.name != "nt":
        return ""
    try:
        import winreg
    except ImportError:  # pragma: no cover - not on Windows
        return ""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            return str(winreg.QueryValueEx(key, "GITHUB_TOKEN")[0]).strip()
    except OSError:
        return ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default="shinnaluo/ha-robam-roki")
    parser.add_argument(
        "--commit",
        default="main",
        help="commit-ish already on the remote (default: main)",
    )
    parser.add_argument(
        "--zip",
        type=Path,
        default=Path(os.environ.get("TEMP", ".")) / ASSET_NAME,
        help="where to build the archive",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify manifest/changelog/tag and build the archive, create nothing",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    version = read_version()
    notes = release_notes(version)
    print(f"version: {version}  changelog: {len(notes.splitlines())} lines")
    github = GitHub(token_from_environment())
    if args.check:
        details = plan(github, args.repo, version, args.commit)
        files, size, digest = build(args.zip)
        print(f"commit: {details['commit']}")
        print(f"files: {files}\nbytes: {size}\nsha256: {digest}")
        return 0
    report = publish(
        github,
        repo=args.repo,
        version=version,
        ref=args.commit,
        zip_path=args.zip,
        dry_run=args.dry_run,
    )
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except PublishError as error:
        print(f"error: {error}", file=sys.stderr)
        sys.exit(2)
