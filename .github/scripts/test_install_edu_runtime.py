#!/usr/bin/env python3
"""Tests for pinned NeurodeskEDU browser runtime installation."""

import hashlib
import io
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import install_edu_runtime


def _make_tar_gz(files: dict[str, bytes], *, extra_members: list[tarfile.TarInfo] | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name, content in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
        for member in extra_members or []:
            archive.addfile(member)
    return buf.getvalue()


def _valid_runtime_files() -> dict[str, bytes]:
    return {rel: f"// {rel}\n".encode() for rel in install_edu_runtime.REQUIRED_FILES}


class InstallEduRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_installs_verified_archive_and_skips_when_stamp_matches(self):
        data = _make_tar_gz(_valid_runtime_files())
        digest = hashlib.sha256(data).hexdigest()
        archive = self.root / "runtime.tar.gz"
        archive.write_bytes(data)
        dest = self.root / "out/neurodesk-runtime"

        installed = install_edu_runtime.install(dest, archive_path=archive, expected_sha256=digest)
        self.assertEqual(installed, dest.resolve())
        self.assertEqual((dest / install_edu_runtime.STAMP_FILE).read_text().strip(), digest)
        self.assertTrue((dest / "licenses/THIRD_PARTY_LICENSES.md").is_file())

        # Second call with matching stamp succeeds without re-reading the archive.
        archive.unlink()
        self.assertEqual(
            install_edu_runtime.install(dest, archive_path=archive, expected_sha256=digest),
            dest.resolve(),
        )

    def test_rejects_sha256_mismatch_and_empty_digest(self):
        archive = self.root / "runtime.tar.gz"
        archive.write_bytes(_make_tar_gz(_valid_runtime_files()))
        with self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch"):
            install_edu_runtime.install(self.root / "dest", archive_path=archive, expected_sha256="0" * 64)
        with self.assertRaisesRegex(ValueError, "64-character hex SHA-256"):
            install_edu_runtime.install(self.root / "dest", archive_path=archive, expected_sha256="")

    def test_preserves_leading_dot_in_member_names(self):
        files = {**{f"./{k}": v for k, v in _valid_runtime_files().items()}, "./.well-known/info.txt": b"ok"}
        data = _make_tar_gz(files)
        archive = self.root / "dotfiles.tar.gz"
        archive.write_bytes(data)
        dest = self.root / "dest-dots"
        install_edu_runtime.install(dest, archive_path=archive, expected_sha256=hashlib.sha256(data).hexdigest())
        self.assertEqual((dest / ".well-known/info.txt").read_bytes(), b"ok")

    def test_rejects_path_traversal_and_symlinks(self):
        traversal = _make_tar_gz({**_valid_runtime_files(), "../escape.js": b"bad"})
        archive = self.root / "traversal.tar.gz"
        archive.write_bytes(traversal)
        with self.assertRaisesRegex(ValueError, "unsafe path"):
            install_edu_runtime.install(
                self.root / "dest",
                archive_path=archive,
                expected_sha256=hashlib.sha256(traversal).hexdigest(),
            )

        link = tarfile.TarInfo(name="evil.js")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        symlinked = _make_tar_gz(_valid_runtime_files(), extra_members=[link])
        archive.write_bytes(symlinked)
        with self.assertRaisesRegex(ValueError, "Refusing link member"):
            install_edu_runtime.install(
                self.root / "dest2",
                archive_path=archive,
                expected_sha256=hashlib.sha256(symlinked).hexdigest(),
            )

    def test_rejects_incomplete_runtime_archive(self):
        files = _valid_runtime_files()
        del files["licenses/THIRD_PARTY_LICENSES.md"]
        data = _make_tar_gz(files)
        archive = self.root / "incomplete.tar.gz"
        archive.write_bytes(data)
        with self.assertRaisesRegex(RuntimeError, "Incomplete NeurodeskEDU runtime"):
            install_edu_runtime.install(
                self.root / "dest",
                archive_path=archive,
                expected_sha256=hashlib.sha256(data).hexdigest(),
            )


if __name__ == "__main__":
    unittest.main()
