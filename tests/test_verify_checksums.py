"""SHA-512 fallback and mixed PAR2/SHA-512 verification."""

import argparse
import contextlib
import errno
import hashlib
import io
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from bd_archive.archive.par2_check import Par2Report
from bd_archive.archive.raw import scan_raw_source, write_raw_checksums
from bd_archive.archive.verify import verify_disc
from bd_archive.commands.burn import _burn_one_disc
from bd_archive.constants import (
    RAW_MARKER,
    RAW_METADATA_DIR,
    RAW_README,
    RAW_ROOT_MARKER,
    RAW_V3_MARKER,
)
from bd_archive.tools.burn_timeout import DEFAULT_WRITE_TIMEOUT
from bd_archive.tools.growisofs import DEFAULT_RING_BUFFER
from bd_archive.tools.par2 import VerifyResult

CHECK_PAR2 = "bd_archive.archive.verify.check_par2"
REPORTS = {
    VerifyResult.OK: Par2Report(),
    VerifyResult.REPAIRABLE: Par2Report(
        needed=1, available=2, recovery_blocks=2, spots=1, damaged={"file": 1}
    ),
    VerifyResult.BROKEN: Par2Report(
        needed=3, available=2, recovery_blocks=2, spots=1, damaged={"file": 1}
    ),
}


class ChecksumVerificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.disc = self.root / "disc"
        self.disc.mkdir()

    def slice(self, name="Test-gen1.0001.dar", directory=None):
        target = (directory or self.disc) / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"archive data")
        manifest = Path(str(target) + ".sha512")
        manifest.write_text(f"{hashlib.sha512(target.read_bytes()).hexdigest()}  {target.name}\n")
        return target, manifest

    def verify(self, expected, *, post_burn=False):
        messages = io.StringIO()
        with contextlib.redirect_stdout(messages), contextlib.redirect_stderr(messages):
            self.assertEqual(verify_disc(self.disc, "sample", post_burn=post_burn).result, expected)
        return messages.getvalue()

    def raw(self):
        for name in (".hidden", "Grüße [2024]", "back\\slash", "empty", "data.par2"):
            (self.disc / name).write_bytes(b"" if name == "empty" else name.encode())
        inventory = scan_raw_source(self.disc)
        metadata = self.disc / RAW_METADATA_DIR
        metadata.mkdir()
        (metadata / RAW_MARKER).touch()
        manifest = metadata / "checksums.sha512"
        write_raw_checksums(self.disc, inventory, manifest)
        return manifest

    def test_raw_manifest_checks_all_files_and_escaped_names_without_par2(self):
        manifest = self.raw()
        with patch(CHECK_PAR2) as check:
            self.verify(VerifyResult.OK)
        check.assert_not_called()
        lines = manifest.read_text().splitlines(keepends=True)
        manifest.write_text("".join(lines[:-1]))
        self.verify(VerifyResult.BROKEN)

    def test_raw_missing_file_and_missing_manifest_fail(self):
        manifest = self.raw()
        (self.disc / "empty").unlink()
        self.verify(VerifyResult.BROKEN)
        manifest.unlink()
        self.verify(VerifyResult.BROKEN)

    def raw_v2(self):
        # A source named .bd-archive containing raw-v1 must not be mistaken
        # for the legacy metadata directory; no marker is needed.
        source = self.disc / RAW_METADATA_DIR
        source.mkdir()
        for name in (RAW_MARKER, "README.txt", "checksums.sha512", "recovery.par2", "empty"):
            (source / name).write_bytes(b"" if name == "empty" else name.encode())
        inventory = [replace(e, path=f"{source.name}/{e.path}") for e in scan_raw_source(source)]
        (self.disc / "README.txt").write_text("Instructions")
        manifest = self.disc / "checksums.sha512"
        write_raw_checksums(self.disc, inventory, manifest)
        return source, manifest

    def raw_v3(self):
        # Payload folder and attachment at the root, metadata in the hidden folder.
        payload = self.disc / "Media"
        payload.mkdir()
        for name in ("README.txt", "checksums.sha512", "recovery.par2", "empty"):
            (payload / name).write_bytes(b"" if name == "empty" else name.encode())
        (self.disc / "Info.txt").write_text("Attachment")
        inventory = scan_raw_source(self.disc)
        (self.disc / RAW_README).write_text("Instructions, written after the checksums")
        metadata = self.disc / RAW_METADATA_DIR
        metadata.mkdir()
        (metadata / RAW_V3_MARKER).write_text("bd-archive raw disc format 3\n")
        manifest = metadata / "checksums.sha512"
        write_raw_checksums(self.disc, inventory, manifest)
        return manifest

    def test_v3_checksums_cover_payload_and_attachments_but_not_root_readme(self):
        manifest = self.raw_v3()
        self.verify(VerifyResult.OK)
        (self.disc / RAW_README).write_text("Changed README")
        self.verify(VerifyResult.OK)
        (self.disc / "Info.txt").write_text("Changed attachment")
        self.verify(VerifyResult.BROKEN)
        (self.disc / "Info.txt").write_text("Attachment")
        (self.disc / "Unlisted.txt").write_text("Not in the manifest")
        self.verify(VerifyResult.BROKEN)
        (self.disc / "Unlisted.txt").unlink()
        self.verify(VerifyResult.OK)
        manifest.unlink()
        self.verify(VerifyResult.BROKEN)

    def test_root_readme_is_payload_without_v3_marker(self):
        self.raw_v3()
        (self.disc / RAW_METADATA_DIR / RAW_V3_MARKER).unlink()
        # Legacy v1 discs keep every root file, including a README, as payload.
        self.verify(VerifyResult.BROKEN)

    def test_v3_marker_takes_precedence_over_payload_like_root_names(self):
        self.raw_v3()
        index = self.disc / RAW_METADATA_DIR / "recovery.par2"
        index.touch()
        (self.disc / "recovery.par2").touch()
        with patch(CHECK_PAR2, return_value=REPORTS[VerifyResult.OK]) as check:
            self.verify(VerifyResult.OK)
        check.assert_called_once_with(index, self.disc)

    def test_v2_checksums_cover_payload_but_not_root_metadata(self):
        source, manifest = self.raw_v2()
        self.verify(VerifyResult.OK)
        # Missing recovery index may leave volumes; they are metadata.
        (self.disc / "recovery.vol000+001.par2").touch()
        self.verify(VerifyResult.OK)
        original = manifest.read_text()
        manifest.write_text("".join(original.splitlines(keepends=True)[:-1]))
        self.verify(VerifyResult.BROKEN)
        manifest.write_text(original)
        (source / "empty").unlink()
        self.verify(VerifyResult.BROKEN)
        manifest.unlink()
        self.verify(VerifyResult.BROKEN)

    def test_old_root_marker_is_optional_metadata(self):
        self.raw_v2()
        (self.disc / RAW_ROOT_MARKER).write_text("bd-archive raw disc format 2\n")
        self.verify(VerifyResult.OK)

    def test_root_par2_without_manifest_or_marker_takes_precedence(self):
        _, manifest = self.raw_v2()
        manifest.unlink()
        index = self.disc / "recovery.par2"
        index.touch()
        for result in VerifyResult:
            with patch(CHECK_PAR2, return_value=REPORTS[result]) as check:
                self.verify(result)
            check.assert_called_once_with(index, self.disc)

    def test_legacy_sha512_without_marker(self):
        self.raw()
        (self.disc / RAW_METADATA_DIR / RAW_MARKER).unlink()
        self.verify(VerifyResult.OK)

    def test_both_raw_layouts_verify_only_the_disc_recovery_index(self):
        for v2 in (False, True):
            with self.subTest(v2=v2), tempfile.TemporaryDirectory(dir=self.root) as tmp:
                self.disc = Path(tmp)
                if v2:
                    self.raw_v2()
                    index = self.disc / "recovery.par2"
                else:
                    self.raw()
                    index = self.disc / RAW_METADATA_DIR / "recovery.par2"
                index.touch()
                with patch(CHECK_PAR2, return_value=REPORTS[VerifyResult.OK]) as check:
                    self.verify(VerifyResult.OK)
                check.assert_called_once_with(index, self.disc)

    def test_missing_checksums_or_payload_fail(self):
        self.verify(VerifyResult.BROKEN)
        target, manifest = self.slice()
        self.verify(VerifyResult.OK)
        target.unlink()
        self.verify(VerifyResult.BROKEN)
        target.write_bytes(b"archive data")
        manifest.unlink()
        self.verify(VerifyResult.BROKEN)

    def test_invalid_records_fail(self):
        target, manifest = self.slice()
        valid = manifest.read_text()
        for content in (
            "",
            "\n",
            "not a checksum\n",
            valid + valid,
            valid + "invalid\n",
            "g" * 128 + "  " + target.name + "\n",
        ):
            with self.subTest(content=content):
                manifest.write_text(content)
                self.verify(VerifyResult.BROKEN)

    def test_paths_outside_disc_and_wrong_targets_fail(self):
        target, manifest = self.slice()
        outside = self.root / "outside"
        outside.write_bytes(target.read_bytes())
        (self.disc / "link").symlink_to(outside)
        digest = hashlib.sha512(target.read_bytes()).hexdigest()
        for name in (str(outside), "../outside", "link", "wrong-file"):
            with self.subTest(name=name):
                manifest.write_text(f"{digest}  {name}\n")
                self.verify(VerifyResult.BROKEN)

    def test_par2_takes_precedence_even_when_it_fails(self):
        target, manifest = self.slice()
        index = Path(str(target) + ".par2")
        index.touch()
        manifest.write_text("invalid SHA-512, unused when PAR2 is available\n")
        for result in VerifyResult:
            with patch(CHECK_PAR2, return_value=REPORTS[result]) as check:
                self.verify(result)
            check.assert_called_once_with(index, index.parent)

    def test_mixed_archives_check_unprotected_slices_and_catalogs(self):
        for foldered in (False, True):
            with self.subTest(foldered=foldered), tempfile.TemporaryDirectory(dir=self.root) as tmp:
                self.disc = Path(tmp)
                target, _ = self.slice(directory=self.disc / "protected" if foldered else None)
                Path(str(target) + ".par2").touch()
                directory = self.disc / "plain" if foldered else self.disc
                self.slice("Other-gen1.0001.dar", directory)
                catalog, _ = self.slice("Other-gen1-catalog.0001.dar", directory)
                with patch(CHECK_PAR2, return_value=REPORTS[VerifyResult.REPAIRABLE]):
                    output = self.verify(VerifyResult.REPAIRABLE)
                    self.assertEqual(output.count("No recovery data\n"), 2)
                    self.assertTrue(
                        output.endswith(
                            "[ ERR]  Verification FAILED with damage above the 0% limit\n"
                        )
                    )
                    catalog.write_bytes(b"damaged")
                    output = self.verify(VerifyResult.BROKEN)
                    self.assertTrue(output.endswith("[ ERR]  Verification FAILED\n"))

    def test_sha512_output_without_recovery_data(self):
        folder = self.disc / "Films/Holiday"
        folder.mkdir(parents=True)
        names = ("arrival", "beach", "lake", "town", "pier", "sunset", "home")
        files = [folder / f"{name}.mkv" for name in names]
        metadata = self.disc / RAW_METADATA_DIR
        metadata.mkdir()
        (metadata / RAW_V3_MARKER).touch()
        digest = hashlib.sha512(b"video").hexdigest()
        with (metadata / "checksums.sha512").open("w") as manifest:
            for path in files:
                path.write_bytes(b"video")
                manifest.write(f"{digest}  {path.relative_to(self.disc)}\n")
        header = (
            "\n── Verifying: sample ──\n"
            "[INFO]  SHA-512 check: .bd-archive/checksums.sha512 (no PAR2 recovery)\n"
        )
        self.assertEqual(
            self.verify(VerifyResult.OK),
            header + "[  OK]  SHA-512: data intact\n"
            "[INFO]  No recovery data\n"
            "[  OK]  Verification passed\n",
        )
        self.assertEqual(self.verify(VerifyResult.OK, post_burn=True), "[INFO]  No recovery data\n")
        (folder / "town.mkv").write_bytes(b"changed")

        def open_file(path, mode):
            if path.name in ("beach.mkv", "sunset.mkv"):
                stream = Mock()
                stream.read.side_effect = [b"vi", OSError(errno.EIO, "Input/output error")]
                return contextlib.nullcontext(stream)
            return open(path, mode)

        failure = (
            "[ ERR]  SHA-512 verification failed: Films/Holiday/beach.mkv"
            " - unreadable (Input/output error)\n"
            "[ ERR]  SHA-512 verification failed: SHA-512 mismatch: Films/Holiday/town.mkv\n"
            "[ ERR]  SHA-512 verification failed: Films/Holiday/sunset.mkv"
            " - unreadable (Input/output error)\n"
            "[INFO]  No recovery data\n"
            "[INFO]  Repair possible: no\n"
            "[ ERR]  Verification FAILED\n"
        )
        for post_burn in (False, True):
            with patch("bd_archive.archive.checksums.open", side_effect=open_file) as opened:
                output = self.verify(VerifyResult.BROKEN, post_burn=post_burn)
            self.assertEqual(output, failure if post_burn else header + failure)
            self.assertEqual([call.args[0] for call in opened.call_args_list], files)

    def test_sha512_errors_name_the_dar_slice_relative_to_the_disc(self):
        target, _ = self.slice(directory=self.disc / "Test-gen1")
        header = (
            "\n── Verifying: sample ──\n"
            "[INFO]  SHA-512 check: Test-gen1/Test-gen1.0001.dar.sha512 (no PAR2 recovery)\n"
        )
        failure = (
            "[ ERR]  SHA-512 verification failed: Test-gen1/Test-gen1.0001.dar"
            " - unreadable (Input/output error)\n"
            "[INFO]  No recovery data\n"
            "[INFO]  Repair possible: no\n"
            "[ ERR]  Verification FAILED\n"
        )
        error = OSError(errno.EIO, "Input/output error", str(target))
        with patch("bd_archive.archive.checksums.open", side_effect=error):
            self.assertEqual(self.verify(VerifyResult.BROKEN), header + failure)
            self.assertEqual(self.verify(VerifyResult.BROKEN, post_burn=True), failure)

        target.write_bytes(b"damaged")
        for post_burn in (False, True):
            self.assertIn(
                "[ ERR]  SHA-512 verification failed: SHA-512 mismatch: "
                "Test-gen1/Test-gen1.0001.dar\n",
                self.verify(VerifyResult.BROKEN, post_burn=post_burn),
            )

    def test_post_burn_uses_sha512_without_hardware(self):
        self.slice()
        iso = self.root / "disc.iso"
        iso.write_bytes(b"fake ISO")
        drive = Mock(device="/dev/mock")
        drive.mount_with_retry.return_value = (self.disc, None)
        args = argparse.Namespace(
            skip_fit_check=True,
            no_verify=False,
            no_close_tray=False,
            max_damage=10,
            speed=None,
            write_timeout=DEFAULT_WRITE_TIMEOUT,
            buffer=DEFAULT_RING_BUFFER,
        )
        with (
            patch("bd_archive.commands.burn.prepare_disc_capacity", return_value=None),
            patch("bd_archive.commands.burn.prompt_disc"),
            patch("bd_archive.commands.burn.time.sleep"),
            patch("bd_archive.commands.burn.styled_input", side_effect=AssertionError("retry")),
            patch("bd_archive.commands.burn.iso_volume_label", return_value="disc"),
            patch("bd_archive.commands.burn._other_drives", return_value=[]),
            patch("bd_archive.commands.burn.wait_for_burned_disc", return_value="/dev/mock"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            _burn_one_disc(args, self.root, iso, "disc", 1, 1, drive, iso.stat().st_size)
        drive.burn.assert_called_once_with(
            iso, None, write_timeout=DEFAULT_WRITE_TIMEOUT, ring_buffer=DEFAULT_RING_BUFFER
        )
        drive.umount.assert_called_once_with(self.disc)
        drive.eject.assert_called_once()
