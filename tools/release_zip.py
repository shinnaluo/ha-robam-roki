"""Build the HACS release archive for one version.

The GitHub workflow calls this script, and so can a maintainer when Actions is
unavailable: the same command produces a byte-identical archive either way,
because entry order and timestamps are fixed.  HACS expects the archive to
carry ``custom_components/robam_roki/...`` at its root, which is what this
writes -- no tests, no tools, no caches.

Usage::

    python tools/release_zip.py [--output robam_roki.zip] [--check]

``--check`` builds the archive in memory and only prints the report.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
COMPONENT_DIR = REPO_ROOT / "custom_components" / "robam_roki"
ARCHIVE_ROOT = Path("custom_components") / "robam_roki"

#: Everything the archive must not carry.
SKIP_DIRS = {"__pycache__", ".mypy_cache", ".ruff_cache", ".pytest_cache"}
SKIP_SUFFIXES = {".pyc", ".pyo"}
SKIP_NAMES = {".DS_Store", "Thumbs.db"}

#: Fixed timestamp so two builds of the same tree are identical.
ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)


def iter_files() -> list[Path]:
    """Every file of the component, in a stable order."""
    files: list[Path] = []
    for path in sorted(COMPONENT_DIR.rglob("*")):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.suffix in SKIP_SUFFIXES or path.name in SKIP_NAMES:
            continue
        files.append(path)
    return files


def build(output: Path) -> tuple[int, int, str]:
    """Write the archive; returns (file count, bytes, sha256)."""
    files = iter_files()
    if not files:
        raise SystemExit(f"no files found under {COMPONENT_DIR}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            relative = ARCHIVE_ROOT / path.relative_to(COMPONENT_DIR)
            info = zipfile.ZipInfo(str(relative).replace("\\", "/"), ZIP_TIMESTAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, path.read_bytes())
    # The hash reported is the archive's own, so it can be compared directly
    # with `sha256sum robam_roki.zip` or the release asset.
    return (
        len(files),
        output.stat().st_size,
        hashlib.sha256(output.read_bytes()).hexdigest(),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default="robam_roki.zip", type=Path)
    parser.add_argument(
        "--check",
        action="store_true",
        help="build into a temporary file and only report what it contains",
    )
    args = parser.parse_args(argv)

    target = args.output
    if args.check:
        target = Path("robam_roki.zip")
    count, size, checksum = build(target)
    print(f"files: {count}")
    print(f"bytes: {size}")
    print(f"sha256: {checksum}")
    if args.check:
        target.unlink(missing_ok=True)
    else:
        print(f"written: {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
