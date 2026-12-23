#!/usr/bin/env python3
"""Install the pinned NeurodeskEDU in-browser runtime into books/_build/neurodesk-runtime."""

from __future__ import annotations

import argparse
import hashlib
import io
from pathlib import Path
import re
import shutil
import tarfile
import tempfile
import time
from urllib.error import URLError
from urllib.request import urlopen


REPO = "neurodesk/neurodesktop.wasm"
RELEASE_TAG = "edu-runtime-v0.1.2"
ARCHIVE_NAME = f"neurodesk-{RELEASE_TAG}.tar.gz"
ARCHIVE_URL = f"https://github.com/{REPO}/releases/download/{RELEASE_TAG}/{ARCHIVE_NAME}"
# Updated when bumping RELEASE_TAG (verified against the pinned release asset).
ARCHIVE_SHA256 = "54b8eea2ac94be6fa300b2b5ca4dd01da9995a38e3c2a09164257e6afecb855a"

DEFAULT_DESTINATION = Path("books/_build/neurodesk-runtime")
STAMP_FILE = ".installed-sha256"
REQUIRED_FILES = (
    "edu.js",
    "thebe-lite.min.js",
    "page.js",
    "neurodesk-sw.js",
    "licenses/LICENSE",
    "licenses/THIRD_PARTY_LICENSES.md",
    "licenses/unkernel/LICENSE",
    "licenses/unkernel/THIRD-PARTY.md",
)


SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")


def _download_with_retries(url: str, *, attempts: int = 3, timeout: int = 120) -> bytes:
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            with urlopen(url, timeout=timeout) as response:
                return response.read()
        except (URLError, TimeoutError, OSError) as exc:
            last_error = exc
            if attempt < attempts:
                time.sleep(2 ** (attempt - 1))
    assert last_error is not None
    raise last_error


def _safe_extract(archive_bytes: bytes, destination: Path) -> None:
    """Extract a .tar.gz archive after rejecting symlinks, special files, and path traversal."""
    root = destination.resolve()
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as archive:
        members = archive.getmembers()
        for member in members:
            name = member.name
            while name.startswith("./"):
                name = name.removeprefix("./")
            if not name or name == ".":
                continue
            if member.islnk() or member.issym():
                raise ValueError(f"Refusing link member in runtime archive: {member.name}")
            if not (member.isfile() or member.isdir()):
                raise ValueError(f"Refusing non-regular member in runtime archive: {member.name}")
            if member.name.startswith("/") or ".." in Path(name).parts:
                raise ValueError(f"Refusing unsafe path in runtime archive: {member.name}")
            target = (root / name).resolve()
            if not target.is_relative_to(root):
                raise ValueError(f"Archive member escapes destination: {member.name}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = archive.extractfile(member)
                if extracted is None:
                    raise ValueError(f"Could not read archive member: {member.name}")
                with extracted, target.open("wb") as output:
                    shutil.copyfileobj(extracted, output)


def verify_installed_tree(destination: Path) -> None:
    missing = [rel for rel in REQUIRED_FILES if not (destination / rel).is_file()]
    if missing:
        raise RuntimeError(f"Incomplete NeurodeskEDU runtime in {destination}; missing: {missing}")


def install(
    destination: Path = DEFAULT_DESTINATION,
    *,
    archive_path: Path | None = None,
    url: str = ARCHIVE_URL,
    expected_sha256: str = ARCHIVE_SHA256,
    force: bool = False,
) -> Path:
    if not isinstance(expected_sha256, str) or not SHA256_PATTERN.fullmatch(expected_sha256.lower()):
        raise ValueError(f"Expected a 64-character hex SHA-256 digest, got: {expected_sha256!r}")
    expected_sha256 = expected_sha256.lower()
    destination = destination.resolve()
    stamp = destination / STAMP_FILE
    if (
        not force
        and stamp.is_file()
        and stamp.read_text().strip() == expected_sha256
    ):
        try:
            verify_installed_tree(destination)
            return destination
        except RuntimeError:
            pass

    if archive_path is not None:
        data = archive_path.read_bytes()
    else:
        data = _download_with_retries(url)

    actual_sha256 = hashlib.sha256(data).hexdigest()
    if actual_sha256 != expected_sha256:
        raise RuntimeError(
            f"SHA-256 mismatch for {ARCHIVE_NAME}: expected {expected_sha256}, got {actual_sha256}"
        )

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".neurodesk-runtime-", dir=destination.parent) as tmp:
        staged = Path(tmp) / "runtime"
        staged.mkdir()
        _safe_extract(data, staged)
        verify_installed_tree(staged)
        (staged / STAMP_FILE).write_text(actual_sha256 + "\n")
        backup: Path | None = None
        if destination.exists():
            backup = Path(tmp) / "previous"
            destination.rename(backup)
        try:
            staged.rename(destination)
        except Exception:
            if backup is not None and backup.exists() and not destination.exists():
                backup.rename(destination)
            raise
    return destination


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--destination",
        type=Path,
        default=DEFAULT_DESTINATION,
        help="Target directory for the extracted runtime (default: books/_build/neurodesk-runtime)",
    )
    parser.add_argument("--archive", type=Path, help="Local .tar.gz runtime archive to install instead of downloading")
    parser.add_argument("--sha256", default=ARCHIVE_SHA256, help="Expected SHA-256 hex digest of the archive")
    parser.add_argument("--force", action="store_true", help="Reinstall even if the pinned SHA-256 is already present")
    args = parser.parse_args()
    installed = install(args.destination, archive_path=args.archive, expected_sha256=args.sha256, force=args.force)
    print(f"Installed NeurodeskEDU runtime ({RELEASE_TAG}) at {installed}")


if __name__ == "__main__":
    main()
