"""Disc folders must fit exactly, remain portable and never need an intermediate ISO."""

import argparse
import contextlib
import errno
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from bd_archive.archive.disc_folder import (
    MANIFEST,
    load_disc_set,
    prepare_folder,
    project_dir,
    save_disc_set,
)
from bd_archive.cli import build_parser
from bd_archive.commands.burn import _burn_one_disc, cmd_burn
from bd_archive.tools import dar, growisofs, mkisofs
from bd_archive.tools.burn_timeout import DEFAULT_WRITE_TIMEOUT
from bd_archive.tools.growisofs import DEFAULT_RING_BUFFER


class DiscFolderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bd-folder-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.payload = self.root / "payload"
        self.payload.write_bytes(b"archive data")
        self.discs = self.root / "output/discs_2026-12-24_1530"

    def prepare(self, **kwargs):
        with patch("bd_archive.tools.mkisofs.estimate_size", return_value=100):
            return prepare_folder(
                self.discs / "disc_0001",
                [("Archive/file.dar", self.payload)],
                "Test_G01_0001",
                "bd-archive test",
                32768,
                **kwargs,
            )

    def test_output_default_and_iso_opt_in(self):
        args = ["create", "-s", ".", "-n", "Test", "-o", "out"]
        self.assertFalse(build_parser().parse_args(args).iso)
        self.assertTrue(build_parser().parse_args([*args, "--iso"]).iso)

    def test_blank_output_is_a_usage_error_like_a_missing_one(self):
        for command in (["create", "-s", ".", "-n", "Test"], ["extract", "-i", "disc"]):
            for output in ([], ["-o", ""], ["-o", "  "]):
                with (
                    self.subTest(command=command[0], output=output),
                    contextlib.redirect_stderr(io.StringIO()) as errors,
                    self.assertRaises(SystemExit) as exit_,
                ):
                    build_parser().parse_args([*command, *output])
                self.assertEqual(exit_.exception.code, 2)
                self.assertIn("-o/--output", errors.getvalue())
            self.assertEqual(build_parser().parse_args([*command, "-o", "."]).output, ".")

    def test_runs_get_dated_project_folders_that_never_mix(self):
        output = self.root / "output"
        project = project_dir(output)
        self.assertRegex(project.name, r"^discs_\d{4}-\d\d-\d\d_\d{4}$")
        with patch("bd_archive.archive.disc_folder.datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 24, 15, 30)
            self.assertEqual(project_dir(output), self.discs)
            self.discs.mkdir(parents=True)
            with self.assertRaisesRegex(ValueError, "already exists"):
                project_dir(output)

    def test_sets_are_numbered_from_one_and_can_grow(self):
        first = self.prepare()
        save_disc_set(self.discs, [first], 32768)
        with patch("bd_archive.tools.mkisofs.estimate_size", return_value=100):
            second = prepare_folder(
                self.discs / "disc_0002", [("A/file", self.payload)], "A", "test", 32768
            )
        with self.assertRaisesRegex(ValueError, "unexpected"):
            load_disc_set(self.discs)
        save_disc_set(self.discs, [first, second], 32768, saved=1)
        loaded = load_disc_set(self.discs)
        self.assertEqual([f.root.name for f in loaded.discs], ["disc_0001", "disc_0002"])
        self.assertEqual((loaded.capacity, loaded.iso), (32768, False))
        self.assertEqual(list(self.discs.glob("*.tmp")), [])
        with self.assertRaisesRegex(ValueError, "numbered"):
            save_disc_set(self.discs, [second], 32768)

    def test_iso_sets_load_with_and_without_manifest(self):
        self.discs.mkdir(parents=True)
        images = [self.discs / f"disc_{i:04d}.iso" for i in (1, 2)]
        for image in images:
            image.write_bytes(b"image")
        loaded = load_disc_set(self.discs)
        self.assertEqual((loaded.discs, loaded.capacity, loaded.iso), (images, None, True))
        save_disc_set(self.discs, images, 32768)
        self.assertEqual(load_disc_set(self.discs).capacity, 32768)
        (self.discs / "disc_0003").mkdir()
        with self.assertRaisesRegex(ValueError, "Both disc folders and ISO images"):
            load_disc_set(self.discs)
        (self.discs / "disc_0003").rmdir()
        images[0].unlink()
        with self.assertRaisesRegex(ValueError, "missing disc_0001.iso"):
            load_disc_set(self.discs)

    def burn(self, *options):
        """Run burn up to each disc; return the (label, disc number, planned size) calls."""
        args = build_parser().parse_args(
            ["burn", "-i", str(self.discs), "-D", "/dev/test", *options]
        )
        output = io.StringIO()
        with (
            patch("bd_archive.commands.burn.check_deps"),
            patch("bd_archive.commands.burn.resolve_device", return_value="/dev/test"),
            patch("bd_archive.commands.burn.udev.is_available", return_value=True),
            patch("bd_archive.commands.burn._burn_one_disc") as burn_one,
            patch("bd_archive.tools.mkisofs.estimate_size", return_value=100),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(output),
        ):
            try:
                cmd_burn(args)
            except SystemExit as exc:
                self.assertEqual(exc.code, 1)
        calls = [(c.args[3], c.args[4], c.args[7]) for c in burn_one.call_args_list]
        return calls, output.getvalue()

    def test_burn_label_applies_to_one_run_and_counts_from_disc_one(self):
        discs = [self.prepare()]
        with patch("bd_archive.tools.mkisofs.estimate_size", return_value=100):
            for number in (2, 3):
                discs.append(
                    prepare_folder(
                        self.discs / f"disc_{number:04d}",
                        [("A/file", self.payload)],
                        f"BD_{number}",
                        "test",
                        32768,
                    )
                )
        save_disc_set(self.discs, discs, 2_000_000)
        manifest = (self.discs / MANIFEST).read_bytes()
        calls, messages = self.burn("--start", "2")
        self.assertEqual(calls, [("BD_2", 2, 2_000_000), ("BD_3", 3, 2_000_000)])
        self.assertIn(f"Resume: bd-archive burn -i {self.discs} --start 3\n", messages)
        calls, messages = self.burn("--start", "2", "--label", "Copy_{07}")
        self.assertEqual([call[0] for call in calls], ["Copy_08", "Copy_09"])
        self.assertIn("Copy_07 to Copy_09", messages)
        self.assertIn(f"-i {self.discs} --start 3 --label 'Copy_{{07}}'", messages)
        self.assertEqual((self.discs / MANIFEST).read_bytes(), manifest)

    def test_burn_label_is_rejected_for_images(self):
        self.discs.mkdir(parents=True)
        (self.discs / "disc_0001.iso").write_bytes(b"image")
        calls, messages = self.burn("--label", "Copy")
        self.assertEqual(calls, [])
        self.assertIn("--label cannot change ISO images", messages)
        self.assertEqual(self.burn()[0], [("disc_0001.iso", 1, 32768)])

    def test_burn_needs_the_folder_of_one_run(self):
        save_disc_set(self.discs, [self.prepare()], 32768)
        self.discs = self.discs.parent
        calls, messages = self.burn()
        self.assertEqual(calls, [])
        self.assertIn("use the discs_... folder", messages)

    def test_generated_dar_files_are_moved_without_rewriting(self):
        inode = self.payload.stat().st_ino
        folder = self.prepare(move_sources={self.payload})
        self.assertEqual((folder.root / "Archive/file.dar").stat().st_ino, inode)
        self.assertFalse(self.payload.exists())

    def test_source_payload_is_copied_and_independent(self):
        folder = self.prepare()
        self.assertNotEqual(
            (folder.root / "Archive/file.dar").stat().st_ino, self.payload.stat().st_ino
        )
        self.payload.write_bytes(b"changed source")
        folder.check_unchanged()
        self.assertEqual((folder.root / "Archive/file.dar").read_bytes(), b"archive data")

    def test_custom_workdir_cross_filesystem_falls_back_to_copy(self):
        real_rename = Path.rename

        def rename(path, target):
            if path == self.payload:
                raise OSError(errno.EXDEV, "different filesystem")
            return real_rename(path, target)

        with patch.object(Path, "rename", rename):
            folder = self.prepare(move_sources={self.payload})
        self.assertEqual((folder.root / "Archive/file.dar").read_bytes(), self.payload.read_bytes())

    def test_manifest_is_off_disc_and_relocatable(self):
        folder = self.prepare()
        save_disc_set(self.discs, [folder], 32768)
        moved = self.root / "moved"
        self.discs.parent.rename(moved)
        loaded = load_disc_set(moved / self.discs.name).discs[0]
        loaded.check_unchanged()
        self.assertEqual(loaded.entries, [("", moved / self.discs.name / "disc_0001")])
        self.assertFalse((loaded.root / MANIFEST).exists())

    def test_incomplete_sets_are_rejected(self):
        self.prepare()
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            load_disc_set(self.discs)

    def test_changes_missing_files_and_links_are_rejected(self):
        for change in ("modify", "add", "remove", "link"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
                self.discs = Path(tmp) / "discs"
                folder = self.prepare()
                payload = folder.root / "Archive/file.dar"
                if change == "modify":
                    payload.write_bytes(b"changed data")
                elif change == "add":
                    (folder.root / "added").touch()
                elif change == "remove":
                    payload.unlink()
                else:
                    (folder.root / "link").symlink_to(self.payload)
                with self.assertRaises(ValueError):
                    folder.check_unchanged()

    def test_oversize_folder_is_not_published(self):
        with (
            patch("bd_archive.tools.mkisofs.estimate_size", return_value=101),
            self.assertRaisesRegex(ValueError, "exceeding writable capacity"),
        ):
            prepare_folder(
                self.discs / "disc_0001", [("payload", self.payload)], "Test", "test", 100
            )
        self.assertFalse((self.discs / MANIFEST).exists())

    def test_manifest_rejects_paths_and_missing_or_extra_discs(self):
        folder = self.prepare()
        save_disc_set(self.discs, [folder], 32768)
        manifest = self.discs / MANIFEST
        original = manifest.read_text()
        data = json.loads(original)
        data["discs"][0]["directory"] = "../../payload"
        manifest.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "invalid disc sequence"):
            load_disc_set(self.discs)
        manifest.write_text(original)
        (self.discs / "disc_0002").mkdir()
        with self.assertRaisesRegex(ValueError, "unexpected"):
            load_disc_set(self.discs)

    def test_burn_uses_folder_after_remeasurement_and_preserves_fit_gate(self):
        folder = self.prepare()
        args = argparse.Namespace(
            label=None,
            skip_fit_check=False,
            no_verify=True,
            accept_folder_changes=False,
            speed="4",
            write_timeout=DEFAULT_WRITE_TIMEOUT,
            buffer=DEFAULT_RING_BUFFER,
        )
        for capacity, burns in ((32768, True), (32767, False), (None, False)):
            drive = Mock(device="/dev/test")
            with (
                self.subTest(capacity=capacity),
                patch("bd_archive.commands.burn.prompt_disc"),
                patch("bd_archive.commands.burn.prepare_disc_capacity", return_value=capacity),
                patch("bd_archive.tools.mkisofs.estimate_size", return_value=100),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                if burns:
                    _burn_one_disc(args, self.discs, folder, "Test", 1, 1, drive, 100)
                    drive.burn_folder.assert_called_once()
                    drive.burn.assert_not_called()
                else:
                    with self.assertRaises((SystemExit, ValueError)):
                        _burn_one_disc(args, self.discs, folder, "Test", 1, 1, drive, 100)
                    drive.burn_folder.assert_not_called()

    def test_change_during_insertion_prompt_prevents_burn_even_with_skip_fit(self):
        folder = self.prepare()
        args = argparse.Namespace(
            label=None,
            skip_fit_check=True,
            no_verify=True,
            accept_folder_changes=False,
            speed=None,
            write_timeout=DEFAULT_WRITE_TIMEOUT,
            buffer=DEFAULT_RING_BUFFER,
        )
        drive = Mock(device="/dev/test")
        with (
            patch(
                "bd_archive.commands.burn.prompt_disc",
                side_effect=lambda *a: (folder.root / "extra").write_bytes(b"x"),
            ),
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(ValueError, "changed"),
        ):
            _burn_one_disc(args, self.discs, folder, "Test", 1, 1, drive, 100)
        drive.burn_folder.assert_not_called()

    def test_accepted_changes_become_the_reference_for_the_burn(self):
        folder = self.prepare()
        (folder.root / "added").write_bytes(b"deliberate")
        self.assertTrue(folder.accept_current())
        self.assertFalse(folder.accept_current())
        folder.check_unchanged()
        (folder.root / "added").write_bytes(b"changed again")
        with self.assertRaisesRegex(ValueError, "changed during the burn"):
            folder.check_unchanged()

    def burn_args(self):
        return argparse.Namespace(
            skip_fit_check=True,
            no_verify=True,
            accept_folder_changes=True,
            speed=None,
            write_timeout=DEFAULT_WRITE_TIMEOUT,
            buffer=DEFAULT_RING_BUFFER,
        )

    def test_accepted_change_during_insertion_prompt_is_burned(self):
        folder = self.prepare()
        drive = Mock(device="/dev/test")
        output = io.StringIO()
        with (
            patch("bd_archive.commands.burn.prepare_disc_capacity", return_value=None),
            patch(
                "bd_archive.commands.burn.prompt_disc",
                side_effect=lambda *a: (folder.root / "extra").write_bytes(b"x"),
            ),
            patch("bd_archive.tools.mkisofs.estimate_size", return_value=100),
            contextlib.redirect_stdout(output),
        ):
            _burn_one_disc(self.burn_args(), self.discs, folder, "Test", 1, 1, drive, 100)
        drive.burn_folder.assert_called_once()
        self.assertIn("Disc folder changed since the burn started", output.getvalue())
        self.assertIn("burning its current contents", output.getvalue())

    def test_accepted_changes_still_reject_a_change_during_the_burn(self):
        folder = self.prepare()
        drive = Mock(device="/dev/test")
        drive.burn_folder.side_effect = lambda *a, **k: (folder.root / "late").touch()
        with (
            patch("bd_archive.commands.burn.prepare_disc_capacity", return_value=None),
            patch("bd_archive.commands.burn.prompt_disc"),
            patch("bd_archive.tools.mkisofs.estimate_size", return_value=100),
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(ValueError, "changed during the burn"),
        ):
            _burn_one_disc(self.burn_args(), self.discs, folder, "Test", 1, 1, drive, 100)

    def test_burn_accepts_folders_changed_after_creation_only_with_the_option(self):
        save_disc_set(self.discs, [self.prepare()], 32768)
        (self.discs / "disc_0001/added").write_bytes(b"deliberate")
        parser = build_parser()
        self.assertFalse(parser.parse_args(["burn", "-i", "out"]).accept_folder_changes)
        for accept in (False, True):
            args = parser.parse_args(["burn", "-i", str(self.discs), "-D", "/dev/test"])
            args.accept_folder_changes = accept
            output = io.StringIO()
            with (
                self.subTest(accept=accept),
                patch("bd_archive.commands.burn.check_deps"),
                patch("bd_archive.commands.burn.resolve_device", return_value="/dev/test"),
                patch("bd_archive.commands.burn.udev.is_available", return_value=True),
                patch("bd_archive.commands.burn._burn_one_disc") as burn_one,
                patch("bd_archive.tools.mkisofs.estimate_size", return_value=100),
                contextlib.redirect_stdout(output),
                contextlib.redirect_stderr(output),
            ):
                if accept:
                    cmd_burn(args)
                    burn_one.assert_called_once()
                    self.assertIn("Disc folder changed since creation", output.getvalue())
                    self.assertIn("burning its current contents", output.getvalue())
                else:
                    with self.assertRaises(SystemExit):
                        cmd_burn(args)
                    burn_one.assert_not_called()
                    self.assertIn("recreate the set", output.getvalue())

    def test_incomplete_set_does_not_touch_drive(self):
        self.prepare()
        args = argparse.Namespace(input=str(self.discs))
        with (
            patch("bd_archive.commands.burn.check_deps"),
            patch("bd_archive.commands.burn.resolve_device") as resolve,
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaises(SystemExit),
        ):
            cmd_burn(args)
        resolve.assert_not_called()

    def test_growisofs_uses_same_options_and_backend_without_intermediate_file(self):
        args = mkisofs.filesystem_args(
            [("odd=path", self.payload)], "Test", "publisher", rock_ridge=True
        )
        proc = Mock(stdout=iter([]), returncode=0)
        with (
            patch("bd_archive.tools.growisofs.subprocess.Popen", return_value=proc) as popen,
            patch("bd_archive.tools.growisofs.shutil.which", return_value="/usr/bin/mkisofs"),
            patch.dict(os.environ, {"MKISOFS": "/wrong/backend"}),
            patch(
                "bd_archive.tools.growisofs.prepared_burn",
                side_effect=lambda device, seconds, env: contextlib.nullcontext({"env": env}),
            ),
        ):
            growisofs.burn("/dev/test", None, "4", filesystem_args=args)
        command = popen.call_args.args[0]
        self.assertEqual(command[command.index("-Z") + 1], "/dev/test")
        self.assertEqual(command[-len(args) :], args)
        self.assertNotIn("-o", command)
        self.assertEqual(popen.call_args.kwargs["env"]["MKISOFS"], "/usr/bin/mkisofs")
        self.assertTrue(popen.call_args.kwargs["start_new_session"])


@unittest.skipUnless(
    all(shutil.which(tool) for tool in ("dar", "par2", "mkisofs", "dvd+rw-mediainfo")),
    "requires dar, par2, mkisofs and dvd+rw-mediainfo",
)
class DiscFolderIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bd-folder-integration-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "source ä = folder"
        self.source.mkdir()
        (self.source / "payload").write_bytes(os.urandom(7_000_000))
        (self.source / "empty").touch()
        (self.source / "empty folder").mkdir()

    def cli(self, *args, expected=0):
        result = subprocess.run(
            [sys.executable, "-m", "bd_archive", *map(str, args)],
            capture_output=True,
            text=True,
            input="y\n",
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def create(self, mode, output, *options):
        self.cli(
            "create",
            "-m",
            mode,
            "-s",
            self.source,
            "-n",
            "Test",
            "-o",
            output,
            "-b",
            "10000000",
            "-c",
            "none",
            "-y",
            *options,
        )
        self.assertFalse(list(output.rglob("*.iso")))
        self.assertFalse((output / ".bd-archive-work").exists())
        (project,) = output.glob("discs_*")
        return load_disc_set(project).discs

    def test_raw_and_multidisc_dar_sizes_match_actual_iso_and_restore(self):
        for mode in ("raw", "dar"):
            with self.subTest(mode=mode):
                output = self.root / mode
                folders = self.create(mode, output, "-r", "5")
                self.assertEqual(len(folders), 1 if mode == "raw" else 2)
                for folder in folders:
                    self.cli("verify", folder.root)
                    iso = self.root / f"{mode}-{folder.root.name}.iso"
                    with contextlib.redirect_stdout(io.StringIO()):
                        mkisofs.build(
                            iso,
                            folder.entries,
                            folder.volume_label,
                            folder.publisher,
                            rock_ridge=folder.rock_ridge,
                        )
                    self.assertEqual(folder.measure(), iso.stat().st_size)
                    self.assertLessEqual(iso.stat().st_size, 10_000_000)
                if mode == "dar":
                    restored = self.root / "restored"
                    self.cli("extract", "--input", folders[0].root.parent, "-o", restored)
                else:
                    restored = folders[0].root / "Test"
                self.assertEqual(
                    (restored / "payload").read_bytes(), (self.source / "payload").read_bytes()
                )
                self.assertEqual((restored / "empty").read_bytes(), b"")
                self.assertTrue((restored / "empty folder").is_dir())

    def test_raw_automatic_recovery_folder_fits_capacity(self):
        output = self.root / "auto"
        folder = self.create("raw", output, "--fill-recovery")[0]
        self.assertGreater(folder.image_bytes, 8_900_000)
        self.assertLessEqual(folder.image_bytes, 10_000_000)
        self.cli("verify", folder.root)

    def test_dar_fill_recovery_fills_free_space_and_still_fits(self):
        for minimum in ("5", "0"):
            output = self.root / f"dar-fill-{minimum}"
            with self.subTest(minimum=minimum):
                folders = self.create("dar", output, "-r", minimum, "--fill-recovery")
                self.assertEqual(len(folders), 2)
                for folder in folders:
                    readme = (folder.root / "Test-gen1" / "README.txt").read_text()
                    redundancy = float(re.search(r"Redundancy: ([\d.]+)%", readme)[1])
                    self.assertGreater(redundancy, 5)
                    self.assertLessEqual(folder.image_bytes, 10_000_000)
                    self.cli("verify", folder.root)
                restored = self.root / f"restored-fill-{minimum}"
                self.cli("extract", "--input", folders[0].root.parent, "-o", restored)
                self.assertEqual(
                    (restored / "payload").read_bytes(), (self.source / "payload").read_bytes()
                )

    def test_restore_workdir_cannot_change_input_folder(self):
        (self.source / "payload").write_bytes(b"small archive")
        folder = self.create("dar", self.root / "overlap", "-r", "0")[0]
        self.cli(
            "extract",
            "-i",
            folder.root,
            "-o",
            self.root / "restore",
            "-w",
            folder.root / "scratch",
            expected=1,
        )
        folder.check_unchanged()
        self.cli("extract", "-i", folder.root, "-o", folder.root / "restore", expected=1)
        folder.check_unchanged()

    def test_packing_a_folder_keeps_original_and_restores_chain(self):
        # A small full generation leaves enough space for generation 2.
        (self.source / "payload").write_bytes(b"old content")
        first = self.root / "first"
        old = self.create("dar", first, "-r", "0")[0]
        catalog = first / "Test-gen1-catalog.0001.dar"
        (self.source / "new file").write_bytes(b"new content")
        second = self.root / "second"
        packed = self.create("dar", second, "-r", "0", "--base", catalog, "--pack-with", old.root)[
            0
        ]
        old.check_unchanged()
        self.assertTrue((packed.root / "Test-gen1").is_dir())
        self.assertTrue((packed.root / "Test-gen2").is_dir())
        self.cli("verify", packed.root)
        restored = self.root / "restored"
        self.cli("extract", "-i", packed.root, "-o", restored)
        self.assertEqual((restored / "payload").read_bytes(), b"old content")
        self.assertEqual((restored / "new file").read_bytes(), b"new content")

    def check_restored(self, restored, archive, discs):
        """Files stored completely on the discs equal the source; returns them."""
        listing = subprocess.run(
            ["dar", "-l", archive, "-Q", "-Tslice"], capture_output=True, text=True, check=True
        ).stdout
        found = []
        for name in sorted(p.name for p in self.source.glob("part*")):
            line = next(x for x in listing.splitlines() if x.endswith(f" {name}"))
            first, _, last = line.split("\t")[0].partition("-")
            if set(range(int(first), int(last or first) + 1)) <= set(discs):
                self.assertEqual(
                    (restored / name).read_bytes(), (self.source / name).read_bytes(), name
                )
                found.append((name, int(first)))
        return found

    def test_catalog_is_on_the_first_and_the_last_disc(self):
        (self.source / "payload").unlink()
        for i in range(12):
            (self.source / f"part{i:02d}").write_bytes(os.urandom(1_000_000))
        output = self.root / "output"
        folders = self.create("dar", output, "-r", "5", "--fill-recovery")
        count = len(folders)
        self.assertGreaterEqual(count, 3)
        for number, folder in enumerate(folders, 1):
            catalogs = list(folder.root.glob("*/*-catalog.*.dar"))
            self.assertEqual(len(catalogs), number in (1, count), number)
            self.assertLessEqual(folder.image_bytes, 10_000_000)
            self.cli("verify", folder.root)
        readme = next(folders[-1].root.glob("*/README.txt")).read_text()
        self.assertIn("Test-gen1-catalog.0001.dar.sha512", readme)
        # The last disc is enough for disc 2, without any catalog file given.
        restored = self.root / "restored"
        discs = [2, count]
        inputs = [folders[n - 1].root for n in discs]
        self.cli("extract", "-i", *inputs, "-o", restored, expected=1)
        found = self.check_restored(restored, output / "Test-gen1-catalog", discs)
        self.assertIn(2, [number for _, number in found])

    def test_full_last_disc_has_room_for_the_catalog(self):
        # The last slice is as large as the slices before it.
        (self.source / "payload").unlink()
        slice_size = 4 * 1024 * 1024
        (self.source / "payload").write_bytes(os.urandom(2 * slice_size - 30_000))
        folders = self.create("dar", self.root / "output", "-r", "5", "--fill-recovery")
        self.assertEqual(len(folders), 2)
        sizes = [next(f.root.glob("*/Test-gen1.*.dar")).stat().st_size for f in folders]
        self.assertGreater(sizes[1], sizes[0] - 100_000)
        for folder in folders:
            self.assertEqual(len(list(folder.root.glob("*/*-catalog.*.dar"))), 1)
            self.assertLessEqual(folder.image_bytes, 10_000_000)

    @unittest.skipUnless(
        shutil.which("dar") and dar.installed_version() >= dar.FORCE_FIRST_SLICE_VERSION,
        "requires dar 2.8.0",
    )
    def test_packed_disc_one_is_enough_for_a_later_disc(self):
        (self.source / "payload").write_bytes(b"old content")
        first = self.root / "first"
        old = self.create("dar", first, "-r", "0")[0]
        for i in range(14):
            (self.source / f"part{i:02d}").write_bytes(os.urandom(1_000_000))
        second = self.root / "second"
        folders = self.create(
            "dar",
            second,
            "-r",
            "0",
            "--base",
            first / "Test-gen1-catalog.0001.dar",
            "--pack-with",
            old.root,
        )
        self.assertGreaterEqual(len(folders), 4)
        self.assertEqual(
            [f.root.name for f in folders if (f.root / "Test-gen1").is_dir()], ["disc_0001"]
        )
        restored = self.root / "restored"
        discs = [1, 3]
        inputs = [folders[n - 1].root for n in discs]
        self.cli("extract", "-i", *inputs, "-o", restored, expected=1)
        self.assertEqual((restored / "payload").read_bytes(), b"old content")
        found = self.check_restored(restored, second / "Test-gen2-catalog", discs)
        self.assertIn(3, [number for _, number in found])
