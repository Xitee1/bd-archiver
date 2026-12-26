"""Partial-set extraction: report files and the read mode per generation."""

import argparse
import contextlib
import io
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bd_archive.commands import extract
from bd_archive.constants import MISSING_FILES_NAME
from bd_archive.tools import dar

HEADER = "# bd-archive: missing-files manifest"


def _quiet():
    return contextlib.redirect_stdout(io.StringIO())


class ReportFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name)
        self.primary = self.out / MISSING_FILES_NAME
        self.fallback = self.out / "missing-files.bd-archive.txt"

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, body=("a.txt",)):
        with _quiet():
            return extract._write_report(self.out, MISSING_FILES_NAME, HEADER, list(body))

    def test_free_name_gets_the_report(self):
        self.assertEqual(self.write(), self.primary)
        self.assertEqual(self.primary.read_text().splitlines()[0], HEADER)

    def test_earlier_report_is_replaced(self):
        self.primary.write_text(f"{HEADER}\nold.txt\n")
        self.assertEqual(self.write(["new.txt"]), self.primary)
        self.assertIn("new.txt", self.primary.read_text())
        self.assertNotIn("old.txt", self.primary.read_text())

    def test_restored_file_of_the_same_name_stays(self):
        self.primary.write_text("restored user data\n")
        self.assertEqual(self.write(), self.fallback)
        self.assertEqual(self.primary.read_text(), "restored user data\n")

    def test_restored_symlink_is_not_followed(self):
        target = self.out / "target.txt"
        target.write_text(f"{HEADER}\n")
        self.primary.symlink_to(target)
        self.assertEqual(self.write(), self.fallback)
        self.assertEqual(target.read_text(), f"{HEADER}\n")

    def test_no_report_when_every_name_holds_restored_data(self):
        self.primary.write_text("restored\n")
        self.fallback.mkdir()
        self.assertIsNone(self.write())
        self.assertEqual(self.primary.read_text(), "restored\n")

    def test_remove_deletes_only_own_reports(self):
        self.primary.write_text("restored user data\n")
        self.fallback.write_text(f"{HEADER}\nold.txt\n")
        extract._remove_reports(self.out, MISSING_FILES_NAME, HEADER)
        self.assertTrue(self.primary.exists())
        self.assertFalse(self.fallback.exists())


class PlanGenerationTests(unittest.TestCase):
    def plan(self, slices, catalog=False):
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp)
            for n in slices:
                (staging / f"A-gen1.{n:04d}.dar").touch()
            if catalog:
                (staging / "A-gen1-catalog.0001.dar").touch()
            return extract._plan_generation(1, "A-gen1", staging, {})

    def test_contiguous_set_reads_sequentially(self):
        plan = self.plan([1, 2, 3])
        self.assertTrue(plan.sequential)
        self.assertFalse(plan.fallback_sequential)

    def test_gaps_without_catalog_use_the_archive_catalog_with_fallback(self):
        plan = self.plan([1, 3, 5])
        self.assertFalse(plan.sequential)
        self.assertIsNone(plan.catalog_base)
        self.assertTrue(plan.fallback_sequential)

    def test_missing_first_slice_without_catalog_has_no_fallback(self):
        plan = self.plan([5])
        self.assertFalse(plan.sequential)
        self.assertIsNone(plan.catalog_base)
        self.assertFalse(plan.fallback_sequential)

    def test_gaps_with_isolated_catalog_use_it_with_fallback(self):
        plan = self.plan([1, 3, 5], catalog=True)
        self.assertFalse(plan.sequential)
        self.assertIsNotNone(plan.catalog_base)
        self.assertTrue(plan.fallback_sequential)

    def test_missing_first_slice_with_catalog_has_no_fallback(self):
        plan = self.plan([3, 5], catalog=True)
        self.assertFalse(plan.sequential)
        self.assertFalse(plan.fallback_sequential)


class ExtractGenerationTests(unittest.TestCase):
    def plan(self, slices, catalog=None):
        return extract._GenPlan(1, "A-gen1", catalog, slices, slices == [1, 2, 3])

    def run_with(self, plan, *results):
        with (
            mock.patch.object(extract.dar, "extract", side_effect=list(results)) as m,
            _quiet(),
        ):
            res, sequential = extract._extract_generation(plan, Path("/s"), Path("/o"))
        return res, sequential, [c.kwargs["sequential"] for c in m.call_args_list]

    def test_random_access_success_runs_once(self):
        ok = dar.ExtractResult(0)
        res, sequential, calls = self.run_with(self.plan([1, 3]), ok)
        self.assertIs(res, ok)
        self.assertFalse(sequential)
        self.assertEqual(calls, [False])

    def test_missing_last_slice_falls_back_with_the_catalog(self):
        last = dar.ExtractResult(4, missing_slice=dar.LAST_SLICE)
        seq = dar.ExtractResult(4, missing_slice="A-gen1.0002.dar")
        catalog = Path("/s/A-gen1-catalog")
        with (
            mock.patch.object(extract.dar, "extract", side_effect=[last, seq]) as m,
            _quiet(),
        ):
            res, sequential = extract._extract_generation(
                self.plan([1, 3], catalog), Path("/s"), Path("/o")
            )
        self.assertIs(res, seq)
        self.assertTrue(sequential)
        self.assertEqual([c.kwargs["sequential"] for c in m.call_args_list], [False, True])
        self.assertEqual(m.call_args_list[1].kwargs["catalog_base"], catalog)

    def test_missing_catalog_slice_falls_back(self):
        part = dar.ExtractResult(4, missing_slice="A-gen1.0004.dar")
        seq = dar.ExtractResult(0)
        res, sequential, calls = self.run_with(self.plan([1, 3, 5]), part, seq)
        self.assertIs(res, seq)
        self.assertTrue(sequential)
        self.assertEqual(calls, [False, True])

    def test_no_fallback_without_first_slice(self):
        last = dar.ExtractResult(4, missing_slice=dar.LAST_SLICE)
        res, sequential, calls = self.run_with(self.plan([3]), last)
        self.assertIs(res, last)
        self.assertFalse(sequential)
        self.assertEqual(calls, [False])


@unittest.skipUnless(shutil.which("dar"), "dar is not installed")
class ArchiveCatalogTests(unittest.TestCase):
    """dar behaviour the read-mode choice relies on."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, files, slice_bytes):
        src = self.root / "src"
        for rel, data in files:
            path = src / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        archive = self.root / "archive"
        archive.mkdir()
        base = archive / "A-gen1"
        with _quiet():
            dar.create_sliced(base, src, slice_bytes, "none", None)
            dar.isolate_catalog(base)
        return src, sorted(archive.glob("A-gen1.[0-9]*.dar"))

    def stage(self, slices, keep):
        staging = self.root / "staging"
        staging.mkdir()
        for n in keep:
            shutil.copy2(slices[n - 1], staging / slices[n - 1].name)
        return staging

    def run_extract(self, staging, sequential, catalog=None):
        out = self.root / ("out-seq" if sequential else "out-random")
        out.mkdir()
        with _quiet():
            res = dar.extract(
                staging / "A-gen1",
                out,
                catalog_base=catalog,
                overwrite=True,
                sequential=sequential,
            )
        return res, out

    def test_random_access_without_isolated_catalog_restores_supplied_slices(self):
        src, slices = self.build(
            [(f"f{i:02d}.bin", os.urandom(300 * 1024)) for i in range(8)], 256 * 1024
        )
        staging = self.stage(slices, [3, 4, 5, len(slices)])
        plan = extract._plan_generation(1, "A-gen1", staging, {})
        self.assertFalse(plan.sequential)
        res, out = self.run_extract(staging, plan.sequential)
        self.assertIsNone(res.missing_slice)
        restored = [p for p in out.iterdir() if p.stat().st_size > 0]
        self.assertTrue(restored)
        for path in restored:
            self.assertEqual(path.read_bytes(), (src / path.name).read_bytes())

    def test_incomplete_archive_catalog_aborts_before_writing(self):
        files = [(f"d{i // 300:02d}/file-{i:05d}.txt", b"x" * 10) for i in range(3000)]
        _, slices = self.build(files, 64 * 1024)
        self.assertGreater(len(slices), 4)
        staging = self.stage(slices, [1, 2, len(slices)])
        plan = extract._plan_generation(1, "A-gen1", staging, {})
        self.assertTrue(plan.fallback_sequential)

        res, out = self.run_extract(staging, sequential=False)
        self.assertIsNotNone(res.missing_slice)
        self.assertNotEqual(res.missing_slice, dar.LAST_SLICE)
        self.assertEqual(list(out.iterdir()), [])

        res, out = self.run_extract(staging, sequential=True)
        self.assertTrue(any(p.is_file() for p in out.rglob("*")))

    def test_isolated_catalog_without_last_slice_aborts_before_writing(self):
        _, slices = self.build(
            [(f"f{i:02d}.bin", os.urandom(300 * 1024)) for i in range(8)], 256 * 1024
        )
        staging = self.stage(slices, [1, 2, 4])
        catalog = self.root / "archive" / "A-gen1-catalog"

        res, out = self.run_extract(staging, sequential=False, catalog=catalog)
        self.assertEqual(res.missing_slice, dar.LAST_SLICE)
        self.assertEqual(list(out.iterdir()), [])

        res, out = self.run_extract(staging, sequential=True, catalog=catalog)
        self.assertTrue(any(p.stat().st_size > 0 for p in out.iterdir()))


@unittest.skipUnless(shutil.which("dar"), "dar is not installed")
class PartialFolderTests(unittest.TestCase):
    """Files in folders whose own entry is on a slice that was not supplied."""

    SLICE = 1024 * 1024
    FILE = 300 * 1024

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.src = self.root / "src"
        self.out = self.root / "out"

    def tearDown(self):
        for path in self.root.rglob("*"):
            if path.is_dir() and not path.is_symlink():
                path.chmod(0o755)
        self.tmp.cleanup()

    def add(self, folder, count):
        path = self.src / folder
        path.mkdir(parents=True)
        for i in range(count):
            (path / f"f{i:02d}.bin").write_bytes(os.urandom(self.FILE))

    def finish_folders(self, modes=None):
        """Give every folder an extended attribute, a mode and an old mtime."""
        for path in sorted((p for p in self.src.rglob("*") if p.is_dir()), reverse=True):
            rel = str(path.relative_to(self.src))
            try:
                os.setxattr(path, "user.bd-archive-test", rel.encode())
            except OSError as exc:
                self.skipTest(f"no user extended attributes here: {exc}")
            path.chmod((modes or {}).get(rel, 0o755))
            os.utime(path, (1_000_000_000, 1_000_000_000))

    def create(self):
        """Archive the source; returns the slice number of every entry."""
        archive = self.root / "archive"
        archive.mkdir()
        with _quiet():
            dar.create_sliced(archive / "A-gen1", self.src, self.SLICE, "none", None)
            dar.isolate_catalog(archive / "A-gen1")
        listing = subprocess.run(
            ["dar", "-l", str(archive / "A-gen1-catalog"), "-Q", "-Tslice"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        slices = {}
        for line in listing.splitlines():
            if m := re.match(r"(\d+)(?:-(\d+))?\t.*[a-z-][-rwxsStT]{9} (.+)$", line):
                slices[m[3]] = set(range(int(m[1]), int(m[2] or m[1]) + 1))
        self.last = max(max(s) for s in slices.values())
        self.assertEqual(self.last, len(list(archive.glob("A-gen1.[0-9]*.dar"))))
        return slices

    def disc(self, number):
        folder = self.root / f"disc_{number:04d}" / "A-gen1"
        folder.mkdir(parents=True)
        shutil.copy2(self.root / "archive" / f"A-gen1.{number:04d}.dar", folder)
        shutil.copy2(self.root / "archive" / f"A-gen1.{number:04d}.dar.sha512", folder)
        return str(folder.parent)

    def extract(self, *numbers):
        """Run the extract command with the given discs and the catalog."""
        args = argparse.Namespace(
            iso=[self.disc(n) for n in numbers],
            device=None,
            output=str(self.out),
            workdir=None,
            catalog=[str(self.root / "archive" / "A-gen1-catalog.0001.dar")],
        )
        with (
            mock.patch.object(extract, "prompt_yn", return_value=True),
            self.assertRaises(SystemExit) as stop,
            _quiet(),
        ):
            extract.cmd_extract(args)
        self.assertEqual(stop.exception.code, 1)

    def report(self):
        """The two lists of missing-files.txt."""
        files, folders = [], []
        current = None
        for line in (self.out / MISSING_FILES_NAME).read_text().splitlines():
            if line.startswith("## "):
                current = folders if "folder(s)" in line else files
            elif line and not line.startswith("#"):
                current.append(line)
        return files, folders

    def check(self, slices, supplied):
        """Everything stored on the supplied slices is back, the rest reported."""
        files, folders = self.report()
        for rel, needed in slices.items():
            source, target = self.src / rel, self.out / rel
            complete = needed <= set(supplied)
            if source.is_dir():
                self.assertEqual(target.stat().st_mode, source.stat().st_mode, rel)
                self.assertEqual(target.stat().st_mtime, source.stat().st_mtime, rel)
                self.assertEqual(rel in folders, not complete, rel)
                self.assertEqual("user.bd-archive-test" in os.listxattr(target), complete, rel)
            else:
                self.assertEqual(rel in files, not complete, rel)
                if complete:
                    self.assertEqual(target.read_bytes(), source.read_bytes(), rel)
                elif target.exists():
                    self.assertGreater(target.stat().st_size, 0, rel)
        self.assertEqual(len(files) + len(folders), len(set(files + folders)))

    def test_last_disc_restores_files_of_a_folder_entered_on_disc_one(self):
        self.add("data", 6)
        self.finish_folders()
        slices = self.create()
        self.assertEqual((self.last, slices["data"]), (2, {1}))
        self.extract(2)
        self.check(slices, [2])
        self.assertTrue(any(s == {2} for s in slices.values()))

    def test_first_disc_alone_reports_every_file_below_a_missing_folder(self):
        for folder in ("a", "b", "c"):
            self.add(f"{folder}/sub", 5)
        self.finish_folders()
        slices = self.create()
        self.assertTrue(any(1 not in slices[folder] for folder in ("a", "b", "c")))
        self.extract(1)
        files, folders = self.report()
        missing = [
            rel for rel, needed in slices.items() if needed != {1} and (self.src / rel).is_file()
        ]
        self.assertEqual(sorted(files), sorted(missing))
        self.assertEqual(folders, [])

    def test_middle_and_last_disc_restore_nested_folders(self):
        for folder in ("a", "a/b", "a/.hidden", "z"):
            self.add(folder, 4)
        self.add("a/b/c", 8)
        self.finish_folders({"a/b": 0o750, "a/b/c": 0o555, "z": 0o555})
        slices = self.create()
        deep = [rel for rel in slices if rel.startswith("a/b/c/")]
        below_missing = 0
        for middle in range(2, self.last):
            with self.subTest(middle=middle):
                self.out = self.root / f"out-{middle}"
                for stale in self.root.glob("disc_*"):
                    stale.rename(self.root / f"used-{middle}-{stale.name}")
                self.extract(middle, self.last)
                self.check(slices, [middle, self.last])
                supplied = {middle, self.last}
                if not supplied & (slices["a"] | slices["a/b"] | slices["a/b/c"]):
                    below_missing += sum(slices[rel] <= supplied for rel in deep)
        self.assertGreater(below_missing, 0)

    def test_deletion_of_a_file_that_was_not_restored_is_no_failure(self):
        self.src.mkdir()
        for name in ("keep.txt", "gone.txt"):
            (self.src / name).write_text(name)
        gen1, gen2 = self.root / "A-gen1", self.root / "A-gen2"
        self.out.mkdir()
        with _quiet():
            dar.create_sliced(gen1, self.src, self.SLICE, "none", None)
            (self.src / "gone.txt").unlink()
            (self.src / "new.txt").write_text("new")
            dar.create_sliced(gen2, self.src, self.SLICE, "none", None, ref_catalog=gen1)
            result = dar.extract(gen2, self.out, overwrite=True)
        self.assertEqual(result.returncode, 0)
        self.assertEqual([p.name for p in self.out.iterdir()], ["new.txt"])


if __name__ == "__main__":
    unittest.main()
