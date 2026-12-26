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
from bd_archive.constants import EXTRACT_MARKER_NAME, MISSING_FILES_NAME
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

    def test_first_slice_replaces_the_last_with_a_catalog_and_dar_2_8(self):
        for last, slices, catalog, version, expected in (
            (False, [1, 3], True, (2, 8, 0), True),
            (False, [1, 3], True, (2, 7, 17), False),
            (False, [1, 3], False, (2, 8, 0), False),
            (False, [3, 5], True, (2, 8, 0), False),
            (True, [1, 3], True, (2, 8, 0), False),
        ):
            with (
                self.subTest(last=last, slices=slices, catalog=catalog, version=version),
                mock.patch.object(dar, "has_last_slice", return_value=last),
                mock.patch.object(dar, "installed_version", return_value=version),
            ):
                self.assertEqual(self.plan(slices, catalog).force_first_slice, expected)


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


class _DiscSetCase(unittest.TestCase):
    """Archives a source folder and restores it from chosen discs."""

    CATALOG_ON = ()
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

    def create(self, gen=1):
        """Archive the source; returns the slice number of every entry."""
        archive = self.root / "archive"
        archive.mkdir(exist_ok=True)
        base = archive / f"A-gen{gen}"
        reference = archive / f"A-gen{gen - 1}-catalog" if gen > 1 else None
        with _quiet():
            dar.create_sliced(base, self.src, self.SLICE, "none", None, ref_catalog=reference)
            dar.isolate_catalog(base)
        listing = subprocess.run(
            ["dar", "-l", f"{base}-catalog", "-Q", "-Tslice"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        slices = {}
        for line in listing.splitlines():
            if m := re.match(r"(\d+)(?:-(\d+))?\t.*[a-z-][-rwxsStT]{9} (.+)$", line):
                slices[m[3]] = set(range(int(m[1]), int(m[2] or m[1]) + 1))
        # With many files, the last slices hold nothing but the catalog.
        self.last = len(list(archive.glob(f"A-gen{gen}.[0-9]*.dar")))
        self.assertGreaterEqual(self.last, max(max(s) for s in slices.values()))
        return slices

    def disc(self, number, gen=1):
        folder = self.root / f"gen{gen}" / f"disc_{number:04d}" / f"A-gen{gen}"
        if not folder.exists():
            folder.mkdir(parents=True)
            shutil.copy2(self.root / "archive" / f"A-gen{gen}.{number:04d}.dar", folder)
            shutil.copy2(self.root / "archive" / f"A-gen{gen}.{number:04d}.dar.sha512", folder)
            if number in self.CATALOG_ON:
                for path in (self.root / "archive").glob(f"A-gen{gen}-catalog.*"):
                    shutil.copy2(path, folder)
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


@unittest.skipUnless(shutil.which("dar"), "dar is not installed")
class PartialFolderTests(_DiscSetCase):
    """Files in folders whose own entry is on a slice that was not supplied."""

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


class _FurtherRunCase(_DiscSetCase):
    def age_files(self):
        """Files are told apart by size and mtime in seconds."""
        for path in self.src.rglob("*"):
            if path.is_file():
                os.utime(path, (1_100_000_000, 1_100_000_000))

    def run_extract(self, *discs, code=1, catalogs=(1,), first=False):
        """Restore `(generation, disc)` pairs. Only the first run may ask."""
        args = argparse.Namespace(
            iso=[self.disc(number, gen) for gen, number in discs],
            device=None,
            output=str(self.out),
            workdir=None,
            catalog=[
                str(self.root / "archive" / f"A-gen{gen}-catalog.0001.dar") for gen in catalogs
            ],
        )
        output = io.StringIO()
        with (
            mock.patch.object(
                extract,
                "prompt_yn",
                **({"return_value": True} if first else {"side_effect": AssertionError}),
            ),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(output),
        ):
            try:
                extract.cmd_extract(args)
                stop = 0
            except SystemExit as exc:
                stop = exc.code
        self.assertEqual(stop, code, output.getvalue())
        self.assertFalse((self.out / ".bd-archive-work" / "replace").exists())
        return output.getvalue()

    def state(self):
        """Content, inode, mode and times of everything restored."""
        found = {}
        for path in self.out.rglob("*"):
            if path.name in (MISSING_FILES_NAME, EXTRACT_MARKER_NAME) or (
                ".bd-archive-work" in path.parts
            ):
                continue
            st = path.lstat()
            data = path.read_bytes() if path.is_file() else None
            found[str(path.relative_to(self.out))] = (data, st.st_ino, st.st_mode, st.st_mtime_ns)
        return found


@unittest.skipUnless(shutil.which("dar"), "dar is not installed")
class FurtherRunTests(_FurtherRunCase):
    """A run into the output of earlier runs only adds to it."""

    def build(self):
        """Nested and read-only folders on at least five discs."""
        for folder in ("a", "a/b", "a/.hidden", "z"):
            self.add(folder, 4)
        self.add("a/b/c", 8)
        self.age_files()
        self.finish_folders({"a/b": 0o750, "a/b/c": 0o555, "z": 0o555})
        slices = self.create()
        self.assertGreaterEqual(self.last, 5)
        return slices

    def check_union(self, slices, runs, before):
        """The output holds what the discs of all runs hold, unchanged where
        the last run had no data; the report names exactly the other files,
        and every folder without its attributes."""
        now = self.state()
        files, folders = self.report() if (self.out / MISSING_FILES_NAME).exists() else ([], [])
        for rel, needed in slices.items():
            source, target = self.src / rel, self.out / rel
            complete = any(needed <= set(run) for run in runs)
            if source.is_dir():
                self.assertEqual(target.stat().st_mode, source.stat().st_mode, rel)
                self.assertEqual(target.stat().st_mtime, source.stat().st_mtime, rel)
                if "user.bd-archive-test" not in os.listxattr(target):
                    self.assertIn(rel, folders)
                continue
            self.assertEqual(rel in files, not complete, rel)
            if complete:
                self.assertEqual(target.read_bytes(), source.read_bytes(), rel)
                self.assertEqual(target.stat().st_mtime_ns, source.stat().st_mtime_ns, rel)
            if not needed <= set(runs[-1]) and rel in before:
                self.assertEqual(now[rel], before[rel], rel)
        self.assertEqual(len(files) + len(folders), len(set(files + folders)))

    def check_runs(self, *middles):
        slices = self.build()
        runs = []
        before = {}
        for middle in middles:
            run = [middle, self.last]
            runs.append(run)
            self.run_extract(*((1, n) for n in run), first=len(runs) == 1)
            self.check_union(slices, runs, before)
            before = self.state()
        return slices

    def test_later_disc_first(self):
        slices = self.check_runs(3, 2)
        self.assertTrue(any(needed == {3} for needed in slices.values()))

    def test_earlier_disc_first(self):
        self.check_runs(2, 3)

    def test_three_runs(self):
        self.check_runs(3, 2, 4)

    def test_same_disc_again(self):
        self.check_runs(3, 3)

    def test_file_cut_off_by_an_earlier_run_is_completed(self):
        slices = self.build()
        split = [rel for rel, needed in slices.items() if needed == {2, 3}]
        self.assertTrue(split)
        self.run_extract((1, 2), (1, self.last), first=True)
        cut = self.out / split[0]
        self.assertGreater(cut.stat().st_size, 0)
        self.assertLess(cut.stat().st_size, self.FILE)
        self.run_extract((1, 4), (1, self.last))
        self.assertIn(split[0], self.report()[0])
        self.run_extract((1, 2), (1, 3), (1, self.last))
        self.assertEqual(cut.read_bytes(), (self.src / split[0]).read_bytes())
        self.assertNotIn(split[0], self.report()[0])

    def test_remaining_discs_complete_the_output(self):
        slices = self.build()
        self.run_extract((1, 3), (1, self.last), first=True)
        rest = list(range(1, self.last + 1))
        self.run_extract(*((1, n) for n in rest), code=0, catalogs=())
        self.check_union(slices, [rest], {})
        self.assertFalse((self.out / MISSING_FILES_NAME).exists())
        # Every file is there: a run with one disc keeps and does not list them.
        before = self.state()
        self.run_extract((1, 3), (1, self.last))
        self.check_union(slices, [rest, [3, self.last]], before)

    def test_first_disc_without_the_last_adds_to_a_later_one(self):
        slices = self.build()
        self.run_extract((1, 3), (1, self.last), first=True)
        before = self.state()
        self.run_extract((1, 1), (1, 2))
        kept = [rel for rel, needed in slices.items() if needed == {3} and rel in before]
        self.assertTrue(kept)
        after = self.state()
        for rel in kept:
            self.assertEqual(after[rel][0], before[rel][0], rel)
        files, folders = self.report()
        for rel, needed in slices.items():
            if (self.src / rel).is_file():
                there = needed <= {1, 2} or needed <= {3, self.last}
                self.assertEqual(rel in files, not there, rel)
            elif "user.bd-archive-test" not in os.listxattr(self.out / rel):
                self.assertIn(rel, folders)

    def test_damaged_file_is_replaced(self):
        slices = self.build()
        self.run_extract((1, 3), (1, self.last), first=True)
        rel = next(rel for rel, needed in slices.items() if needed == {3})
        target = self.out / rel
        mtime = target.stat().st_mtime_ns
        target.parent.chmod(0o755)
        target.write_bytes(os.urandom(self.FILE))
        os.utime(target, ns=(mtime, mtime))
        self.run_extract((1, 3), (1, self.last))
        self.assertEqual(target.read_bytes(), (self.src / rel).read_bytes())
        # Visibly damaged, but its disc is not there: kept and listed.
        target.write_bytes(b"short")
        self.run_extract((1, 2), (1, self.last))
        self.assertEqual(target.read_bytes(), b"short")
        self.assertIn(rel, self.report()[0])

    def test_cancelled_run_keeps_earlier_files(self):
        slices = self.build()
        self.run_extract((1, 3), (1, self.last), first=True)
        before = self.state()
        is_complete = extract._is_complete
        calls = []

        def cancel(path, entry):
            """Cancel while dar runs and one file has been replaced."""
            if "replace" in path.parts:
                calls.append(path)
                if len(calls) == 2:
                    raise KeyboardInterrupt
            return is_complete(path, entry)

        with (
            mock.patch.object(extract, "_is_complete", cancel),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.run_extract((1, 3), (1, self.last))
        self.assertEqual(len(calls), 2)
        self.assertFalse((self.out / ".bd-archive-work" / "replace").exists())
        after = self.state()
        self.assertEqual(after.keys(), before.keys())
        for rel in before:
            self.assertEqual(after[rel][0], before[rel][0], rel)
            self.assertEqual(after[rel][2:], before[rel][2:], rel)
        # The slices of the cancelled run are still staged.
        self.run_extract((1, 2), (1, self.last))
        self.check_union(slices, [[2, 3, self.last]], {})


@unittest.skipUnless(shutil.which("dar"), "dar is not installed")
class FurtherRunChainTests(_FurtherRunCase):
    """The same with two generations."""

    def setUp(self):
        super().setUp()
        self.add("d", 12)
        self.add("ro", 3)
        (self.src / "d" / "empty").touch()
        self.age_files()
        self.finish_folders({"ro": 0o555})
        first = self.create()
        self.last1 = self.last
        self.gone, self.mode_only, *self.changed = (r for r in first if r.startswith("d/f"))
        self.old = {rel: (self.src / rel).read_bytes() for rel in self.changed}
        (self.src / self.gone).unlink()
        (self.src / self.mode_only).chmod(0o600)
        os.setxattr(self.src / "d" / "empty", "user.later", b"1")
        for rel in self.changed:
            (self.src / rel).write_bytes(os.urandom(self.FILE))
        self.second = self.create(2)
        self.last2 = self.last
        self.all1 = [(1, n) for n in range(1, self.last1 + 1)]
        self.all2 = [(2, n) for n in range(1, self.last2 + 1)]
        self.assertGreaterEqual(self.last2, 3)

    def assert_final(self, only_in_gen2=()):
        """The output equals the source after the second generation, except
        for permissions and attributes that only generation 2 has."""
        for source in self.src.rglob("*"):
            rel = str(source.relative_to(self.src))
            target = self.out / rel
            self.assertEqual(target.stat().st_mtime_ns, source.stat().st_mtime_ns, rel)
            if rel not in only_in_gen2:
                self.assertEqual(target.stat().st_mode, source.stat().st_mode, rel)
            if source.is_file():
                self.assertEqual(target.read_bytes(), source.read_bytes(), rel)
                if rel not in only_in_gen2:
                    self.assertEqual(os.listxattr(target), os.listxattr(source), rel)
        self.assertEqual(
            self.state().keys(), {str(p.relative_to(self.src)) for p in self.src.rglob("*")}
        )

    def test_newer_generation_stays_when_its_disc_is_missing(self):
        self.run_extract(*self.all1, *self.all2, code=0, catalogs=())
        self.assert_final()
        before = self.state()
        # Generation 1 with all discs, generation 2 only with its catalog.
        self.run_extract(*self.all1, code=0, catalogs=(1, 2))
        self.assert_final([self.mode_only, "d/empty"])
        after = self.state()
        for rel in self.changed:
            self.assertEqual(after[rel], before[rel], rel)
        # Generation 2 only in part: what it could not change is listed.
        self.run_extract(*self.all1, (2, self.last2), catalogs=(1, 2))
        files, _ = self.report()
        self.assertLessEqual(set(files), {self.mode_only, "d/empty"})
        self.assert_final(files)

    def test_older_generation_alone_stops_before_any_change(self):
        self.run_extract(*self.all1, *self.all2, code=0, catalogs=())
        before = self.state()
        output = self.run_extract(*self.all1, catalogs=(1,))
        self.assertIn("Insert disc 1 of Gen 2", output)
        self.assertEqual(self.state(), before)
        self.assertEqual((self.out / EXTRACT_MARKER_NAME).read_text(), "A\ngeneration 2\n")

    def test_second_generation_on_top_of_the_first(self):
        self.run_extract(*self.all1, code=0, catalogs=())
        for rel in self.changed:
            self.assertEqual((self.out / rel).read_bytes(), self.old[rel], rel)
        self.run_extract(*self.all2, code=0, catalogs=())
        self.assert_final()

    def test_marker_without_a_generation(self):
        self.run_extract(*self.all1, code=0, catalogs=())
        (self.out / EXTRACT_MARKER_NAME).write_text("A\n")
        self.run_extract((1, 2), (1, self.last1))
        self.run_extract(*self.all2, catalogs=())
        self.assert_final()
        self.assertEqual(self.report()[0], [])

    def test_parts_of_both_generations_add_up(self):
        self.run_extract(*self.all1, code=0, catalogs=())
        self.run_extract((2, self.last2), catalogs=(1, 2))
        files, _ = self.report()
        for rel, needed in self.second.items():
            if (self.src / rel).is_file():
                self.assertEqual(rel in files, not needed <= {self.last2}, rel)
        # The attribute of a complete file is on a missing disc.
        self.assertEqual(self.second["d/empty"] <= {self.last2}, "d/empty" not in files)
        self.assertFalse((self.out / self.gone).exists())
        # The outdated content does not count as complete, with or without
        # the discs that hold it.
        self.run_extract((1, 2), (1, self.last1), (2, self.last2), catalogs=(1, 2))
        self.assertEqual(sorted(self.report()[0]), sorted(files))
        self.run_extract(*self.all2, catalogs=())
        self.assert_final()
        self.assertEqual(self.report()[0], [])
        self.run_extract(*self.all1, *self.all2, code=0, catalogs=())
        self.assert_final()
        self.assertFalse((self.out / MISSING_FILES_NAME).exists())


@unittest.skipUnless(shutil.which("dar"), "dar is not installed")
class AnyDiscTests(_FurtherRunCase):
    """Any disc can be read together with disc 1 or the last disc."""

    def setUp(self):
        super().setUp()
        if dar.installed_version() < dar.FORCE_FIRST_SLICE_VERSION:
            self.skipTest("needs dar 2.8.0")
        # Archives made before the last disc got the catalog, too.
        self.CATALOG_ON = (1,)

    def build(self):
        self.add("a", 6)
        self.add("a/b", 6)
        self.add("z", 6)
        self.age_files()
        slices = self.create()
        self.assertGreaterEqual(self.last, 6)
        return slices

    def restore(self, *discs, code=1, out="out"):
        self.out = self.root / out
        return self.run_extract(*discs, code=code, catalogs=(), first=True)

    def check_files(self, slices, *runs):
        """Every file stored completely on the discs of a run is back, the
        others are listed."""
        files, _ = self.report()
        for rel, needed in slices.items():
            if (self.src / rel).is_file():
                there = any(needed <= set(run) for run in runs)
                self.assertEqual(rel in files, not there, rel)
                if there:
                    self.assertEqual((self.out / rel).read_bytes(), (self.src / rel).read_bytes())

    def test_every_disc_with_disc_one(self):
        slices = self.build()
        for number in range(3, self.last):
            with self.subTest(number=number):
                output = self.restore((1, 1), (1, number), out=f"out-{number}")
                self.check_files(slices, [1, number])
                self.assertNotIn("falling back", output)
        self.assertTrue(any(needed == {3} for needed in slices.values()))

    def test_every_disc_with_the_last_disc(self):
        slices = self.build()
        self.CATALOG_ON = (1, self.last)
        for number in range(2, self.last - 1):
            with self.subTest(number=number):
                self.restore((1, number), (1, self.last), out=f"out-{number}")
                self.check_files(slices, [number, self.last])

    def test_several_gaps_without_the_last_disc(self):
        slices = self.build()
        self.restore((1, 1), (1, 3), (1, 5))
        self.check_files(slices, [1, 3, 5])
        # A further run adds disc 4.
        self.run_extract((1, 1), (1, 4), catalogs=())
        self.check_files(slices, [1, 3, 5], [1, 4])

    def test_neither_disc_one_nor_the_last(self):
        self.build()
        self.out = self.root / "out"
        output = self.run_extract((1, 3), first=True)
        self.assertIn("Disc 1 or the last disc is needed to read it", output)
        self.assertEqual(self.state(), {})
        self.assertIn("disc 1 or the last disc missing", self.report_text())

    def report_text(self):
        return (self.out / MISSING_FILES_NAME).read_text()

    def test_older_dar_restores_up_to_the_first_gap(self):
        slices = self.build()
        with mock.patch.object(dar, "installed_version", return_value=(2, 7, 17)):
            output = self.restore((1, 1), (1, 2), (1, 4))
        self.assertIn(
            "Skipping discs without the last disc needs dar 2.8.0 (installed: 2.7.17)", output
        )
        self.assertIn("Restoring slices 1-2 by sequential read instead", output)
        for rel, needed in slices.items():
            if (self.src / rel).is_file() and needed <= {1, 2}:
                self.assertEqual((self.out / rel).read_bytes(), (self.src / rel).read_bytes(), rel)

    def test_two_generations_with_disc_one_each(self):
        first = self.build()
        for path in sorted((self.src / "z").iterdir()):
            path.write_bytes(os.urandom(self.FILE))
        self.add("new", 9)
        second = self.create(2)
        self.assertGreaterEqual(self.last, 4)
        self.restore((1, 1), (1, 3), (2, 1), (2, 3))
        for rel, needed in second.items():
            if (self.src / rel).is_file() and needed <= {1, 3}:
                self.assertEqual((self.out / rel).read_bytes(), (self.src / rel).read_bytes(), rel)
        for rel, needed in first.items():
            if (self.src / rel).is_file() and rel not in second and needed <= {1, 3}:
                self.assertEqual((self.out / rel).read_bytes(), (self.src / rel).read_bytes(), rel)

    def test_embedded_catalog_on_several_discs(self):
        self.SLICE = 64 * 1024
        for folder in range(10):
            path = self.src / f"d{folder}"
            path.mkdir(parents=True)
            for i in range(200):
                (path / f"file-{i:03d}.txt").write_text(f"{folder} {i}\n")
        slices = self.create()
        discs = [(1, 2), (1, self.last)]
        # The catalog at the end of the archive starts on an earlier disc.
        self.CATALOG_ON = ()
        self.out = self.root / "out-old"
        self.run_extract(*discs, catalogs=(), first=True)
        self.assertEqual(self.state(), {})
        for stale in self.root.glob("gen1"):
            stale.rename(self.root / "gen1-old")
        self.CATALOG_ON = (1, self.last)
        self.restore(*discs, out="out-new")
        self.check_files(slices, [2, self.last])
        self.assertTrue(any(needed == {2} for needed in slices.values()))

    def test_drive_output(self):
        self.build()
        self.CATALOG_ON = (1, self.last)
        needed = "[INFO]  Disc 1 or the last disc is needed to read it"
        waiting = "[INFO]  Waiting for the next disc... (press 'e' to extract all collected discs)"
        for middle, end in ((4, 1), (3, self.last)):
            with self.subTest(end=end):
                self.out = self.root / f"out-{end}"
                inputs = [(Path(self.disc(number)), None) for number in (middle, end)]
                args = argparse.Namespace(
                    iso=None, device="/dev/sr9", output=str(self.out), workdir=None, catalog=None
                )
                output = io.StringIO()
                with (
                    mock.patch.object(extract, "resolve_device", side_effect=lambda d: d),
                    mock.patch.object(extract, "DiscIO") as dio,
                    mock.patch.object(extract, "prompt_disc") as prompt,
                    mock.patch.object(extract, "prompt_yn", return_value=True),
                    mock.patch.object(extract, "read_keypress", side_effect=[None, "e"]),
                    mock.patch.object(extract, "cbreak_stdin", contextlib.nullcontext),
                    mock.patch.object(extract.eject_tool, "drive_status", return_value=None),
                    contextlib.redirect_stdout(output),
                    self.assertRaises(SystemExit),
                ):
                    dio.return_value.device = "/dev/sr9"
                    dio.return_value.mount.side_effect = inputs
                    extract.cmd_extract(args)
                prompt.assert_called_once_with("Insert a disc", "/dev/sr9")
                lines = [re.sub(r"\x1b\[\d*m", "", x) for x in output.getvalue().splitlines()]
                self.assertIn(f"[INFO]  Disc {middle}: Gen 1 (A-gen1)", lines)
                self.assertIn(f"[INFO]  Disc {end}: Gen 1 (A-gen1)", lines)
                self.assertEqual(lines.count(needed), 1)
                self.assertEqual(lines[lines.index(needed) + 1], waiting)
                self.assertEqual(lines.count(waiting), 2)


if __name__ == "__main__":
    unittest.main()
