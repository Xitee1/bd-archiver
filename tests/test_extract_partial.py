"""Restoring DAR archives: discs in any order, unpacking next to copying, moving."""

import argparse
import contextlib
import io
import os
import shutil
import tempfile
import time
import unittest
from collections import deque
from pathlib import Path
from unittest import mock

from bd_archive.archive import unpack
from bd_archive.commands import extract, extract_dar
from bd_archive.constants import (
    CORRUPTED_FILES_NAME,
    EXTRACT_MARKER_NAME,
    MISSING_FILES_NAME,
)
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
            return extract_dar._write_report(self.out, MISSING_FILES_NAME, HEADER, list(body))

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
        extract_dar._remove_reports(self.out, MISSING_FILES_NAME, HEADER)
        self.assertTrue(self.primary.exists())
        self.assertFalse(self.fallback.exists())


class _ArchiveCase(unittest.TestCase):
    """Archives a source folder and restores it from discs in a simulated drive."""

    SLICE = 1024 * 1024
    FILE = 300 * 1024
    KEYS = ("e", "c", "q")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.clean)
        self.root = Path(self.tmp.name)
        self.src = self.root / "src"
        self.out = self.root / "out"
        self.archive = self.root / "archive"
        self.archive.mkdir()
        self.slices = {}  # generation → path → slices
        self.last = {}
        self.catalog_on_last = True
        self.damage = {}  # (generation, disc) → offset

    def clean(self):
        for path in self.root.rglob("*"):
            if path.is_dir() and not path.is_symlink():
                path.chmod(0o755)
        self.tmp.cleanup()

    # ── Archive ──

    def add(self, folder, count, size=None):
        path = self.src / folder
        path.mkdir(parents=True, exist_ok=True)
        for i in range(count):
            self.write(f"{folder}/f{i:02d}.bin", os.urandom(size or self.FILE))

    def write(self, rel, data, mtime=1_100_000_000):
        (self.src / rel).write_bytes(data)
        os.utime(self.src / rel, (mtime, mtime))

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
        base = self.archive / f"A-gen{gen}"
        reference = self.archive / f"A-gen{gen - 1}-catalog" if gen > 1 else None
        with _quiet():
            dar.create_sliced(base, self.src, self.SLICE, "none", None, ref_catalog=reference)
            dar.isolate_catalog(base)
        entries, complete = dar.list_entries(Path(f"{base}-catalog"))
        self.assertTrue(complete)
        self.slices[gen] = {p: e.slices for p, e in entries.items() if e.slices}
        self.last[gen] = len(list(self.archive.glob(f"A-gen{gen}.[0-9]*.dar")))
        return self.slices[gen]

    def disc(self, gen, number, folder):
        """Write one disc into a new folder."""
        target = folder / f"A-gen{gen}"
        target.mkdir(parents=True)
        names = [f"A-gen{gen}.{number:04d}.dar"]
        if number == 1 or (number == self.last[gen] and self.catalog_on_last):
            names.append(f"A-gen{gen}-catalog.0001.dar")
        for name in names:
            for suffix in ("", ".sha512"):
                shutil.copy2(self.archive / f"{name}{suffix}", target)
        if offset := self.damage.get((gen, number)):
            with (target / names[0]).open("r+b") as f:
                f.seek(offset)
                f.write(bytes(5000))
        return folder

    # ── Restore ──

    def restore(self, *events, code=0, catalogs=(), gen=1, workdir=None):
        """Run extract with a simulated drive. An event is a disc number, a
        `(generation, disc)` pair, a key, or a function to call while waiting.
        A disc is gone as soon as it is ejected."""
        events = deque(events)
        self.ejected = []
        drive = self.root / "drive"
        inserted = []

        def next_disc():
            if not events or callable(events[0]) or events[0] in self.KEYS:
                return None, ""
            event = events.popleft()
            inserted.append(event if isinstance(event, tuple) else (gen, event))
            return self.disc(*inserted[-1], drive), ""

        def key(_timeout):
            if events and callable(events[0]):
                events.popleft()()
            elif events and events[0] in self.KEYS:
                return events.popleft()
            self.assertTrue(events, f"extract waits for more:\n{self.output.getvalue()}")
            return None

        def eject():
            self.ejected.append(inserted[-1])
            shutil.rmtree(drive)

        args = argparse.Namespace(
            iso=None,
            device="/dev/simulated",
            output=str(self.out),
            workdir=workdir,
            catalog=[str(self.archive / f"A-gen{g}-catalog.0001.dar") for g in catalogs],
        )
        self.copied = []
        copy = extract_dar.copy_with_progress

        def copy_slice(source, target, **options):
            if source.suffix == ".dar" and "-catalog" not in source.name:
                self.copied.append(source.name)
            copy(source, target, **options)

        with (
            mock.patch.object(extract, "resolve_device", side_effect=lambda device: device),
            mock.patch.object(extract, "DiscIO") as dio,
            mock.patch.object(extract, "prompt_disc") as self.prompt,
            mock.patch.object(extract, "prompt_yn", side_effect=AssertionError),
            mock.patch.object(extract, "read_keypress", side_effect=key),
            mock.patch.object(extract, "cbreak_stdin", contextlib.nullcontext),
            mock.patch.object(extract.eject_tool, "drive_status", return_value=None),
            mock.patch.object(extract_dar, "copy_with_progress", side_effect=copy_slice),
            mock.patch.object(dar, "extract", wraps=dar.extract) as self.runs,
        ):
            dio.return_value.device = "/dev/simulated"
            dio.return_value.mount.side_effect = lambda _: next_disc()
            dio.return_value.eject.side_effect = eject
            return self.call(args, code)

    def restore_inputs(self, *discs, code=0, catalogs=()):
        """Run extract with `-i`."""
        folder = Path(tempfile.mkdtemp(dir=self.root))
        inputs = [self.disc(1, n, folder / f"disc_{i}") for i, n in enumerate(discs)]
        args = argparse.Namespace(
            iso=[str(path) for path in inputs],
            device=None,
            output=str(self.out),
            workdir=None,
            catalog=[str(self.archive / f"A-gen{g}-catalog.0001.dar") for g in catalogs],
        )
        with mock.patch.object(dar, "extract", wraps=dar.extract) as self.runs:
            return self.call(args, code)

    def call(self, args, code):
        self.output = output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            try:
                extract.cmd_extract(args)
                stop = 0
            except SystemExit as exc:
                stop = exc.code
        text = output.getvalue()
        self.assertEqual(stop, code, text)
        return text

    @property
    def work(self):
        return self.out / extract_dar.WORK_FOLDER

    def wait_until(self, condition):
        def wait():
            deadline = time.monotonic() + 20
            while not condition():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.01)

        return wait

    def wait_for_runs(self, count):
        """Wait until dar has finished so many runs, also those of earlier calls."""
        return self.wait_until(
            lambda: len([p for p in self.work.glob("unpack/*/*") if not p.suffix]) >= count
        )

    # ── Checks ──

    def report(self, name=MISSING_FILES_NAME):
        files, folders, current = [], [], []
        if not (self.out / name).exists():
            return files, folders
        for line in (self.out / name).read_text().splitlines():
            if line.startswith("## "):
                current = folders if "folder(s)" in line else files
            elif line and not line.startswith("#"):
                current.append(line)
        return files, folders

    def state(self):
        """Inode, content, mode and times of everything restored."""
        found = {}
        own = (MISSING_FILES_NAME, CORRUPTED_FILES_NAME, EXTRACT_MARKER_NAME)
        for path in self.out.rglob("*"):
            if path.name not in own and extract_dar.WORK_FOLDER not in path.parts:
                st = path.lstat()
                data = path.read_bytes() if path.is_file() else None
                found[str(path.relative_to(self.out))] = (st.st_ino, data, st.st_mode, st.st_mtime)
        return found

    def assert_restored(self, *runs):
        """Exactly what the discs of one of the runs hold completely is there
        and equal to the source, the rest is listed. Only for one generation."""
        files, folders = self.report()
        found = self.state()
        for rel, needed in self.slices[1].items():
            source, target = self.src / rel, self.out / rel
            complete = any(needed <= set(run) for run in runs)
            if source.is_dir():
                self.assertEqual(target.stat().st_mode, source.stat().st_mode, rel)
                self.assertEqual(target.stat().st_mtime, source.stat().st_mtime, rel)
                self.assertEqual("user.bd-archive-test" in os.listxattr(target), complete, rel)
                self.assertEqual(rel in folders, not complete, rel)
                continue
            self.assertEqual(rel in found, complete, rel)
            self.assertEqual(rel in files, not complete, rel)
            if complete:
                self.assertEqual(target.read_bytes(), source.read_bytes(), rel)
                self.assertEqual(target.stat().st_mtime_ns, source.stat().st_mtime_ns, rel)
        self.assertFalse(self.work.exists())

    def assert_equals_source(self, except_attributes=()):
        found = self.state()
        self.assertEqual(found.keys(), {str(p.relative_to(self.src)) for p in self.src.rglob("*")})
        for rel in found:
            source, target = self.src / rel, self.out / rel
            self.assertEqual(target.stat().st_mtime, source.stat().st_mtime, rel)
            if rel not in except_attributes:
                self.assertEqual(target.stat().st_mode, source.stat().st_mode, rel)
                names = {n: os.getxattr(source, n) for n in os.listxattr(source)}
                self.assertEqual({n: os.getxattr(target, n) for n in os.listxattr(target)}, names)
            if source.is_file():
                self.assertEqual(target.read_bytes(), source.read_bytes(), rel)
        self.assertFalse(self.work.exists())


@unittest.skipUnless(shutil.which("dar"), "dar is not installed")
class DiscOrderTests(_ArchiveCase):
    """Six discs in any order, with nested and read-only folders."""

    def setUp(self):
        super().setUp()
        for folder, count in (("a", 4), ("a/b", 4), ("a/.hidden", 4), ("z", 3), ("a/b/c", 5)):
            self.add(folder, count)
        self.finish_folders({"a/b": 0o750, "a/b/c": 0o555, "z": 0o555})
        self.create()
        self.assertEqual(self.last[1], 6)

    def split_file(self, first):
        """A file that starts on one disc and ends on the next."""
        return next(p for p, n in self.slices[1].items() if n == {first, first + 1})

    def test_empty_output(self):
        for order in ((5, 6), (6, 5, 3), (1, 4, 2), (3, 1), (2, 6)):
            with self.subTest(order=order):
                self.out = self.root / f"out-{order}"
                self.restore(*order, "e", code=1)
                self.assert_restored(order)
                self.assertEqual(self.ejected, [(1, n) for n in order])

    def test_all_discs(self):
        for order in (range(1, 7), (4, 2, 6, 1, 3, 5)):
            with self.subTest(order=order):
                self.out = self.root / f"out-{list(order)}"
                self.restore(*order, "e")
                self.assert_equals_source()
                self.assertFalse((self.out / MISSING_FILES_NAME).exists())

    def test_later_run_reads_the_header_directly_from_a_known_disc(self):
        for order, runs in (((4, 6), 1), ((4, 3, 6), 1), ((6, 4, 6), 1), ((4, 6, 3, 6), 2)):
            with self.subTest(order=order):
                self.out = self.root / f"out-{order}"
                self.restore(5, 6, "e", code=1)
                before = self.state()
                output = self.restore(*order, "e", code=1)
                new = sorted(set(order) - {6})
                self.assertEqual(sorted(self.copied), [f"A-gen1.{n:04d}.dar" for n in new])
                self.assertEqual(self.runs.call_count, runs)
                self.assertEqual(self.ejected, [(1, n) for n in order])
                self.assert_restored((5, 6), order)
                after = self.state()
                for rel, value in before.items():
                    self.assertEqual(after[rel], value, rel)
                lines = output.splitlines()
                for line in (
                    "[INFO]  Disc 6: already restored, reading header and catalog",
                    "[  OK]  Disc 6: header and catalog read",
                    f"[INFO]  Disc {'3, 4' if order == (4, 3, 6) else 4}: unpacking",
                    "[  OK]  Disc 4: copied",
                ):
                    self.assertIn(line, lines)
                # Disc 5 was inserted in the first run only.
                again = [(4, "2 files"), (5, "1 file")]
                if 3 in order:
                    again = [(3, "1 file"), (4, "1 file"), (5, "1 file")]
                end = [
                    f"[WARN]  Disc 1-{again[0][0] - 1}: missing, files listed in missing-files.txt",
                    *(f"[WARN]  Disc {n}: needed again, {files} incomplete" for n, files in again),
                    f"[INFO]  Moving files to {self.out}",
                ]
                self.assertEqual(lines[lines.index(end[0]) :][: len(end)], end)
                self.assertEqual(output.count("needed again"), len(again))
                self.assertRegex(output, r"\[  OK\]  Disc [34, ]+: unpacked \(\d+ files, .+iB\)")
                first = "[INFO]  Disc 6: already restored, insert missing discs first"
                self.assertEqual(first in lines, order[0] == 6)
                needed = "[INFO]  Disc 1 or the last disc is needed to read it"
                self.assertEqual(lines.count(needed), {(4, 3, 6): 2, (4, 6, 3, 6): 2}.get(order, 1))

    def test_disc_inserted_again_while_dar_still_unpacks_another(self):
        self.restore(5, 6, "e", code=1)
        real = dar._run_extract

        def slow(cmd, running=None, files=True):
            result = real(cmd, running, files)
            time.sleep(1 if files else 0)
            return result

        def has_left(running, _slice):
            return running._files and running._process.poll() is not None

        with (
            mock.patch.object(dar, "_run_extract", slow),
            mock.patch.object(dar.Running, "has_left", has_left),
        ):
            output = self.restore(4, 6, 3, 6, "e", code=1)
        self.assertLess(output.index("Copying disc 3"), output.index("Disc 4: unpacked"))
        self.assertEqual(self.runs.call_count, 2)
        self.assertEqual(self.copied, ["A-gen1.0004.dar", "A-gen1.0003.dar"])
        self.assert_restored((5, 6), (3, 4, 6))

    def test_known_disc_is_not_copied_again(self):
        self.restore(4, 5, 6, "e", code=1)
        before = self.state()
        output = self.restore(5, 6, "e", code=1)
        self.assertEqual(self.copied, [])
        self.assertIn("[INFO]  Disc 5: already restored, skipped\n", output)
        self.assertIn("[INFO]  Disc 6: already restored, insert missing discs first\n", output)
        self.assertEqual(self.state(), before)
        self.assert_restored((4, 5, 6))

    def test_deleted_file_is_restored_from_a_known_disc(self):
        self.restore(1, 2, 3, "e", code=1)
        rel = next(p for p, n in self.slices[1].items() if n == {2} and p.endswith(".bin"))
        folder = (self.out / rel).parent
        before = folder.stat()
        folder.chmod(0o755)
        (self.out / rel).unlink()
        folder.chmod(before.st_mode)
        os.utime(folder, (before.st_atime, before.st_mtime))
        # Only the catalog shows that something of disc 2 is missing.
        output = self.restore(2, 1, 2, 1, "e", code=1)
        self.assertIn("[INFO]  Disc 2: already restored, skipped\n", output)
        self.assertIn("[INFO]  Disc 1: already restored, insert missing discs first\n", output)
        self.assertEqual(self.copied, ["A-gen1.0002.dar"])
        self.assert_restored((1, 2, 3))

    def test_file_on_two_discs(self):
        split = self.split_file(3)
        waiting = self.work / "slices" / "A-gen1.0004.dar"
        seen = []
        output = self.restore(
            6, 4, self.wait_for_runs(2), lambda: seen.append(waiting.exists()), 3, "e", code=1
        )
        self.assertEqual(seen, [True])
        self.assertIn("[INFO]  Disc 4: 2 files incomplete, disc 3, 5 missing\n", output)
        self.assertIn("[INFO]  Disc 6: 1 file incomplete, disc 5 missing\n", output)
        self.assertEqual((self.out / split).read_bytes(), (self.src / split).read_bytes())
        self.assert_restored((3, 4, 6))

    def test_copies_are_deleted_after_unpacking(self):
        left = []
        slices = self.work / "slices"
        self.restore(
            *(6, 1, 2, 3, self.wait_until(lambda: len(list(slices.glob("A-gen1.0*.dar"))) == 2)),
            lambda: left.extend(sorted(p.name for p in slices.glob("A-gen1.0*.dar"))),
            "e",
            code=1,
        )
        # The last disc for its header, disc 3 for the file that ends on disc 4.
        self.assertEqual(left, ["A-gen1.0003.dar", "A-gen1.0006.dar"])

    def test_inputs(self):
        self.restore_inputs(5, 6, code=1)
        self.assert_restored((5, 6))
        output = self.restore_inputs(4, 6, 3, code=1)
        self.assertEqual(self.runs.call_count, 1)
        self.assert_restored((5, 6), (3, 4, 6))
        for hint in ("Insert", "Waiting", "If your disc"):
            self.assertNotIn(hint, output)

    def test_inputs_without_disc_one_and_the_last(self):
        output = self.restore_inputs(3, 4, code=1)
        self.assertIn("[WARN]  Nothing can be unpacked yet", output)
        self.assertNotIn("press", output)
        self.assertEqual(self.state(), {})
        self.restore_inputs(6, code=1)
        self.assert_restored((3, 4, 6))

    def test_agreed_output(self):
        output = self.restore(5, "e", 6, "e", code=1)
        self.prompt.assert_called_once_with(
            "Insert a disc", "/dev/simulated", extract.FIRST_DISC_HINTS
        )
        waiting = (
            "[INFO]  Waiting for the next disc... (press 'e' to extract all collected discs, "
            "'c' to enter the catalog)"
        )
        lines = [x for x in output.splitlines() if "stdin not a TTY" not in x]
        first = lines.index("[INFO]  Archive: A")
        self.assertEqual(lines[first + 1], "[INFO]  Disc 5: Gen 1 (A-gen1)")
        needed = lines.index("[INFO]  Disc 1 or the last disc is needed to read it")
        self.assertEqual(
            lines[needed + 1 : needed + 5],
            [
                waiting,
                "[WARN]  Nothing can be unpacked yet: disc 1, the last disc or the catalog "
                "is needed",
                "[INFO]  Insert one of the discs, press 'c' to enter the catalog or 'q' to quit",
                waiting,
            ],
        )
        self.assertEqual(sum("is needed to read it" in line for line in lines), 1)
        self.assertNotIn("used next time", output)

    def test_hints_before_the_first_disc(self):
        output = io.StringIO()
        with (
            contextlib.redirect_stdout(output),
            mock.patch("builtins.input", side_effect=lambda text: print(text) or "q"),
            self.assertRaises(SystemExit),
        ):
            extract.prompt_disc("Insert a disc", "/dev/sr0", extract.FIRST_DISC_HINTS)
        self.assertEqual(
            output.getvalue().split("╝\n")[1].splitlines()[:5],
            [
                "",
                "[INFO]  If your disc is of archive type dar, insert disc 1 or the last disc "
                "first.",
                "[INFO]  With a catalog created with dar 2.9.0 or later, you can also pass it "
                "with --catalog.",
                "[INFO]  You can also provide the catalog later, but parallel unpacking won't "
                "be possible.",
                "Press Enter when ready (q = cancel): ",
            ],
        )

    # ── Stopping and continuing ──

    def test_quit_and_continue(self):
        output = self.restore(4, 3, "q")
        slices = self.work / "slices"
        self.assertIn(f"[INFO]  The copied discs stay in {slices} and are used next time", output)
        self.assertEqual(self.state(), {})
        output = self.restore(4, 6, "e", code=1)
        self.assertEqual(self.copied, ["A-gen1.0006.dar"])
        self.assertIn("[INFO]  Disc 3, 4: copy found\n", output)
        self.assertIn("[INFO]  Disc 4: already copied, skipped\n", output)
        self.prompt.assert_not_called()
        self.assert_restored((3, 4, 6))

    def test_own_work_folder(self):
        work = self.root / "work"
        output = self.restore(4, 3, "q", workdir=str(work))
        self.assertIn(f"The copied discs stay in {work}/slices", output)
        self.restore(6, "e", code=1, workdir=str(work))
        self.assertEqual(self.copied, ["A-gen1.0006.dar"])
        self.assert_restored((3, 4, 6))
        self.assertEqual(list(work.iterdir()), [])

    def test_cancel_while_copying_and_while_unpacking(self):
        def cancel():
            raise KeyboardInterrupt

        self.restore(5, 6, "e", code=1)
        before = self.state()
        copy = extract_dar.copy_with_progress
        for moment in ("copying", "unpacking"):
            with self.subTest(moment=moment), self.assertRaises(KeyboardInterrupt):
                if moment == "unpacking":
                    started = self.wait_until(lambda: any(self.work.glob("unpack/*/*")))
                    self.restore(1, started, cancel)
                else:
                    with mock.patch.object(extract_dar, "_copy", side_effect=lambda *a: cancel()):
                        self.restore(4)
            self.assertEqual(self.state(), before)
        self.assertIs(extract_dar.copy_with_progress, copy)
        self.restore(4, "e", code=1)
        self.assertEqual(self.copied, ["A-gen1.0004.dar"])
        self.assert_restored((5, 6), (1, 4))

    def test_cancel_while_moving(self):
        self.restore(5, 6, "e", code=1)
        before = self.state()
        move = unpack.Unpacker._move_file
        moved = []

        def cancel(unpacker, gens, path):
            if len(moved) == 2:
                raise KeyboardInterrupt
            if done := move(unpacker, gens, path):
                moved.append(path)
            return done

        with (
            mock.patch.object(unpack.Unpacker, "_move_file", cancel),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.restore(1, 2, "e")
        after = self.state()
        for rel, value in before.items():
            self.assertEqual(after[rel], value, rel)
        for rel in moved:
            self.assertEqual((self.out / rel).read_bytes(), (self.src / rel).read_bytes(), rel)
        self.restore("e", code=1)
        self.assertEqual(self.copied, [])
        self.assert_restored((5, 6), (1, 2))

    # ── Files that are there already ──

    def test_file_changed_by_the_user_stays(self):
        self.restore(1, 2, "e", code=1)
        rel = next(p for p, n in self.slices[1].items() if n == {2} and p.endswith(".bin"))
        os.utime(self.out / EXTRACT_MARKER_NAME, (time.time() - 60,) * 2)
        (self.out / rel).write_bytes(b"changed by the user")
        self.restore(2, 3, 1, "e", code=1)
        self.assertEqual((self.out / rel).read_bytes(), b"changed by the user")
        self.assertNotIn(rel, self.report()[0])

    def test_listed_half_file_is_replaced(self):
        # As older versions left it: cut off at a missing disc, and listed.
        self.restore(1, 2, "e", code=1)
        rel = self.split_file(2)
        self.assertIn(rel, self.report()[0])
        folder = (self.out / rel).parent
        folder.chmod(0o755)
        (self.out / rel).write_bytes((self.src / rel).read_bytes()[:1000])
        self.restore(1, "e", code=1)
        self.assertIn(rel, self.report()[0])
        self.restore(2, 3, 1, "e", code=1)
        self.assertEqual((self.out / rel).read_bytes(), (self.src / rel).read_bytes())
        self.assertNotIn(rel, self.report()[0])

    def test_damaged_file_is_listed_and_replaced_later(self):
        self.damage = {(1, 2): 500_000}
        with mock.patch.object(extract, "prompt_disc"):
            output = self.restore(1, 2, 2, "e", code=1)
        self.assertIn("no par2 files found", output)
        (rel, name), _ = self.report(CORRUPTED_FILES_NAME)
        self.assertEqual(name, "A-gen1.0002.dar")
        self.assertNotEqual((self.out / rel).read_bytes(), (self.src / rel).read_bytes())
        self.assertNotIn(rel, self.report()[0])
        self.damage = {}
        self.restore(2, 1, "e", code=1)
        self.assertEqual((self.out / rel).read_bytes(), (self.src / rel).read_bytes())
        self.assertFalse((self.out / CORRUPTED_FILES_NAME).exists())
        self.assert_restored((1, 2))

    # ── Older dar and older archives ──

    def test_older_dar_restores_up_to_the_first_gap(self):
        with mock.patch.object(dar, "installed_version", return_value=(2, 7, 17)):
            output = self.restore(1, 2, 4, "e", code=1)
            self.assertIn(
                "[WARN]  dar: version 2.7.17 found, 2.8.0 or later is needed to skip missing "
                "discs\n",
                output,
            )
            files, _ = self.report()
            for rel, needed in self.slices[1].items():
                if (self.src / rel).is_file() and needed <= {1, 2}:
                    self.assertEqual((self.out / rel).read_bytes(), (self.src / rel).read_bytes())
                    self.assertNotIn(rel, files)
            self.out = self.root / "out-last"
            self.restore(6, 4, "e", code=1)
            self.assert_restored((4, 6))

    def test_archive_without_the_catalog_on_the_last_disc(self):
        self.catalog_on_last = False
        self.restore(6, 5, 2, "e", code=1)
        self.assert_restored((2, 5, 6))
        self.restore(3, 6, "e", code=1)
        self.assertEqual(self.copied, ["A-gen1.0003.dar"])
        self.assert_restored((2, 5, 6), (3, 6))

    def test_catalog_given_by_the_user(self):
        path = self.archive / "A-gen1-catalog.0001.dar"
        entered = [self.root / "A-gen2-catalog.0001.dar", self.archive / "A-gen1.0001.dar"]
        for name in ("B-gen1-catalog.0001.dar", "A-gen1-catalog.0001.dar"):
            entered.append(self.root / name)
            entered[-1].write_bytes(b"no catalog")
        entered.append(path)
        with mock.patch.object(extract_dar, "styled_input", side_effect=map(str, entered)):
            output = self.restore(4, *"ccccc", "e", "q")
        lines = [line for line in output.splitlines() if "Catalog: " in line]
        self.assertEqual(
            lines,
            [
                "[ ERR]  Catalog: A-gen2-catalog.0001.dar not found, wrong path?",
                "[ ERR]  Catalog: A-gen1.0001.dar is not a catalog",
                "[ ERR]  Catalog: B-gen1-catalog.0001.dar belongs to archive 'B', archive 'A' "
                "expected",
                "[ ERR]  Catalog: A-gen1-catalog.0001.dar not readable",
                "[  OK]  Catalog: A-gen1-catalog.0001.dar found",
                "[INFO]  Catalog: created with dar older than 2.9.0, disc 1 or the last disc is "
                "needed",
            ],
        )
        self.assertIn("Nothing can be unpacked yet", output)
        # As if dar 2.9.0 had written it: dar gets no header slice then.
        with (
            mock.patch.object(dar, "catalog_has_layout", return_value=True),
            self.assertRaisesRegex(ValueError, "Disc 4: unpacking failed, dar exit code 4"),
        ):
            self.restore("e", catalogs=(1,))
        self.assertIsNone(self.runs.call_args.kwargs.get("header"))


@unittest.skipUnless(shutil.which("dar"), "dar is not installed")
class EmbeddedCatalogTests(_ArchiveCase):
    def test_catalog_on_several_discs(self):
        self.SLICE = 64 * 1024
        for folder in range(10):
            self.add(f"d{folder}", 200, size=20)
        self.create()
        self.catalog_on_last = False
        output = self.restore(2, self.last[1], "e", "q")
        self.assertIn("Disc 1 or the catalog is needed to read it", output)
        self.restore(1, "e", code=1)
        files, _ = self.report()
        discs = {1, 2, self.last[1]}
        for rel, needed in self.slices[1].items():
            if (self.src / rel).is_file():
                self.assertEqual(rel in files, not needed <= discs, rel)


@unittest.skipUnless(shutil.which("dar"), "dar is not installed")
class GenerationTests(_ArchiveCase):
    """Two generations, the second with changes of every kind."""

    def setUp(self):
        super().setUp()
        self.add("d", 8)
        self.add("ro", 3)
        self.add("old", 2)
        for name in ("attribute", "mode", "both"):
            self.write(f"d/{name}", name.encode())
        os.setxattr(self.src / "d/attribute", "user.t", b"old")
        self.finish_folders({"ro": 0o555})
        self.create(1)
        time.sleep(1.1)  # dar compares the ctime in seconds
        shutil.copytree(self.src, self.root / "first", symlinks=True)
        names = [f"d/f{i:02d}.bin" for i in range(8)]
        self.gone, self.changed = names[0], names[1:7]
        (self.src / self.gone).unlink()
        shutil.rmtree(self.src / "old")
        (self.src / "ro").chmod(0o755)
        for rel in (*self.changed, "ro/new.bin", "d/both"):
            self.write(rel, os.urandom(self.FILE), 1_200_000_000)
        (self.src / "d/mode").chmod(0o600)
        os.setxattr(self.src / "d/attribute", "user.t", b"new")
        self.finish_folders({"ro": 0o555})
        os.setxattr(self.src / "d", "user.second", b"2")
        self.create(2)
        self.first = [(1, n) for n in range(1, self.last[1] + 1)]
        self.second = [(2, n) for n in range(1, self.last[2] + 1)]

    def test_all_discs_in_any_order(self):
        mixed = [d for pair in zip(self.second, self.first, strict=False) for d in pair]
        rest = [d for d in self.first + self.second if d not in mixed]
        for name, order in (
            ("in order", self.first + self.second),
            ("newest first", self.second + self.first),
            ("mixed", mixed + rest),
        ):
            with self.subTest(name):
                self.out = self.root / f"out-{name}"
                output = self.restore(*order, "e")
                gen, disc = order[-1]
                self.assertIn(f"[  OK]  Gen {gen}, disc {disc}: copied\n", output)
                self.assertRegex(output, rf"Gen {gen}, disc ([\d, ]+, )?{disc}: unpacking\n")
                self.assert_equals_source()

    def test_second_generation_later(self):
        self.restore(*self.first, "e")
        self.assertTrue((self.out / self.gone).exists())
        self.restore(*self.second, "e")
        self.assert_equals_source()

    def test_older_generation_never_overwrites_a_newer_one(self):
        self.restore(*self.first, *self.second, "e")
        before = self.state()
        changed = self.out / self.changed[0]
        changed.unlink()
        gone = self.state()
        # Disc 1 is known, so nothing would be unpacked; take its record away.
        (self.out / EXTRACT_MARKER_NAME).write_text("A\ngen 1: discs\ngen 2: discs\n")
        (self.out / "d" / "f07.bin").unlink()
        output = self.restore(*self.first, "e", code=1)
        self.assertIn(
            "[ ERR]  Gen 2: newer files already restored, its catalog is needed\n"
            "[INFO]  Insert disc 1 of Gen 2 or pass its catalog with --catalog\n"
            f"[INFO]  Unpacked files: kept in {self.work}/unpack for the next start\n",
            output,
        )
        gone.pop("d/f07.bin")
        self.assertEqual(self.state().keys(), gone.keys())
        # With the catalog of generation 2, only what is still current comes back.
        output = self.restore("e", code=1, catalogs=(2,))
        self.assertIn("[INFO]  Gen 1: unpacked files found\n", output)
        self.assertEqual((self.out / "d/f07.bin").read_bytes(), before["d/f07.bin"][1])
        self.assertFalse((self.out / self.gone).exists())
        self.assertEqual(self.report()[0], [self.changed[0]])

    def test_changes_of_the_user_survive_a_newer_generation(self):
        self.restore(*self.first, "e")
        os.utime(self.out / EXTRACT_MARKER_NAME, (time.time() - 60,) * 2)
        (self.out / self.gone).write_bytes(b"mine")
        (self.out / self.changed[0]).write_bytes(b"mine")
        self.restore(*self.second, "e")
        self.assertEqual((self.out / self.gone).read_bytes(), b"mine")
        self.assertEqual((self.out / self.changed[0]).read_bytes(), b"mine")
        self.assertEqual(
            (self.out / self.changed[1]).read_bytes(), (self.src / self.changed[1]).read_bytes()
        )

    def test_lines_for_missing_and_damaged_parts(self):
        name = "A-gen2-catalog.0001.dar"
        with (self.archive / name).open("r+b") as f:
            f.write(b"damaged")
        output = self.restore(*self.second, "e", code=1)
        self.assertIn(f"[WARN]  Catalog: {name} failed sha512, skipped\n", output)
        self.assertIn("[WARN]  Gen 1: missing, its files and deletions are not applied\n", output)
        output = self.restore((2, 2), "e", code=1)
        self.assertIn("[INFO]  Output: nothing to restore\n", output)
        (self.out / EXTRACT_MARKER_NAME).unlink()
        output = self.restore((2, 1), code=1)
        self.assertIn("[INFO]  Output: not empty, choose an empty folder with -o\n", output)

    def test_part_of_the_second_generation(self):
        self.restore(*self.first, "e")
        self.restore(self.second[-1], "e", code=1)
        files, _ = self.report()
        last = {self.last[2]}
        for rel in self.changed:
            self.assertEqual(rel in files, not self.slices[2][rel] <= last, rel)
        self.restore(*self.second, "e")
        self.assert_equals_source()
        self.assertFalse((self.out / MISSING_FILES_NAME).exists())
        self.out = self.root / "out-together"
        self.assertIn(
            "[WARN]  Gen 2, disc 1-2: missing, files listed in missing-files.txt\n"
            "[WARN]  Gen 2, disc 3: needed again, 1 file incomplete\n"
            f"[INFO]  Moving files to {self.out}\n",
            self.restore(*self.first, self.second[-1], "e", code=1),
        )


if __name__ == "__main__":
    unittest.main()
