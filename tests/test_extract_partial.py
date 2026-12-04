"""Partial-set extraction: report files and the read mode per generation."""

import contextlib
import io
import os
import shutil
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


if __name__ == "__main__":
    unittest.main()
