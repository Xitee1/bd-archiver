"""Damaged discs: judging, keeping and copying them, with simulated read errors."""

import argparse
import contextlib
import errno
import hashlib
import io
import os
import random
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from bd_archive.archive.disc_reader import AREA_END, CLUSTER, DiscReader
from bd_archive.archive.par2_check import DamagedFile, Par2Report, check_par2
from bd_archive.archive.raw import find_raw_disc
from bd_archive.archive.verify import verify_disc
from bd_archive.cli import build_parser
from bd_archive.commands import burn, extract, extract_raw, verify
from bd_archive.tools import par2
from bd_archive.tools.par2 import VerifyResult
from bd_archive.ui.par2_progress import Par2RepairProgress

BLOCK = 100_000
KEEP = "Keep this disc? (k = keep, r = retry verification, q = cancel): "
CHECK_PAR2 = "bd_archive.archive.verify.check_par2"


@contextlib.contextmanager
def read_errors(bad: dict[Path, list[tuple[int, int]]]):
    """Make byte ranges of files unreadable; yields the failing reads as (path, offset).

    Like the kernel, a read returns the data before the bad range first.
    """
    files = {(path.stat().st_dev, path.stat().st_ino): (path, bad[path]) for path in bad}
    failed = []
    pread = os.pread

    def faulty(fd, length, offset):
        info = os.fstat(fd)
        path, ranges = files.get((info.st_dev, info.st_ino), (None, []))
        for start, end in ranges:
            if start <= offset < end:
                failed.append((path, offset))
                raise OSError(errno.EIO, os.strerror(errno.EIO))
            if offset < start:
                length = min(length, start - offset)
        return pread(fd, length, offset)

    with patch("bd_archive.archive.disc_reader.os.pread", side_effect=faulty):
        yield failed


def quiet(function, *args, **kwargs):
    output = io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
        result = function(*args, **kwargs)
    return result, output.getvalue()


class TemporaryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="bd-damage-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)


class DiscReaderTests(TemporaryTests):
    def read(self, size, *bad):
        path = self.root / "file"
        data = random.Random(1).randbytes(size)
        path.write_bytes(data)
        with read_errors({path: list(bad)}) as failed, DiscReader().open(path) as file:
            result = b"".join(file.chunks(0, size))
        self.assertEqual(len(result), size)
        position = 0
        for start, end in [*file.unreadable, (size, size)]:
            self.assertEqual(result[position:start], data[position:start])
            self.assertEqual(result[start:end], bytes(end - start))
            position = end
        return file.unreadable, failed

    def test_spots_are_located_exactly_and_everything_else_is_read(self):
        size = 3 * 1024 * 1024
        spot = (5000, 5000 + 8 * CLUSTER)
        self.assertEqual(self.read(size), ([], []))
        self.assertEqual(self.read(size, spot)[0], [spot])
        second = (2_000_000, 2_000_001)
        self.assertEqual(
            self.read(size, (5000, 5001), second)[0],
            [(5000, 5000 + CLUSTER), (2_000_000, 2_000_000 + CLUSTER)],
        )
        self.assertEqual(self.read(size, (size - 10, size))[0], [(size - 10, size)])

    def test_large_damaged_areas_need_few_failing_reads(self):
        size = 64 * 1024 * 1024
        unreadable, failed = self.read(size, (0, size))
        self.assertEqual(unreadable, [(0, size)])
        self.assertLess(len(failed), 40)
        # A scratch damages one cluster per turn of the disc.
        scratch = [(start, start + 1) for start in range(0, size // 2, 4 * CLUSTER)]
        unreadable, failed = self.read(size, *scratch)
        self.assertLess(len(failed), 40)
        self.assertLess(unreadable[-1][1], size * 3 // 4)

    def test_known_bad_areas_are_not_requested_again(self):
        path = self.root / "file"
        path.write_bytes(bytes(1_000_000))
        with read_errors({path: [(1000, 2000)]}) as failed, DiscReader().open(path) as file:
            for _ in range(3):
                b"".join(file.chunks(0, file.size))
        self.assertEqual(len(failed), 1)

    def test_grown_skip_continues_in_the_next_file_until_data_is_readable(self):
        paths = [self.root / str(number) for number in range(300)]
        for path in paths:
            path.write_bytes(bytes(100_000))
        reader = DiscReader()
        with read_errors({path: [(0, 100_000)] for path in paths}) as failed:
            for path in paths:
                with reader.open(path) as file:
                    b"".join(file.chunks(0, file.size))
                    self.assertEqual(file.unreadable, [(0, 100_000)])
        self.assertLess(len(failed), 40)
        healthy = self.root / "healthy"
        healthy.write_bytes(bytes(2 * AREA_END))
        with reader.open(healthy) as file:
            b"".join(file.chunks(0, file.size))
        self.assertFalse(reader.careful)
        self.assertEqual(reader.lost, 0)

    def test_other_errors_are_not_treated_as_damage(self):
        path = self.root / "file"
        path.write_bytes(b"data")
        with (
            DiscReader().open(path) as file,
            patch(
                "bd_archive.archive.disc_reader.os.pread", side_effect=OSError(errno.EBADF, "bad")
            ),
            self.assertRaises(OSError),
        ):
            list(file.chunks(0, 4))


@unittest.skipUnless(shutil.which("par2"), "requires par2")
class DamagedDiscTests(TemporaryTests):
    """A raw disc with 10 + 3 + 1 data blocks of 100000 bytes and 5 recovery blocks."""

    def setUp(self):
        super().setUp()
        self.disc = self.root / "disc"
        self.output = self.root / "output"
        self.output.mkdir()
        self.big = self.disc / "Media/Films/big.bin"
        self.other = self.disc / "Media/other [1].bin"
        self.info = self.disc / "Info.txt"
        self.metadata = self.disc / ".bd-archive"
        self.big.parent.mkdir(parents=True)
        self.metadata.mkdir()
        generator = random.Random(2)
        self.big.write_bytes(generator.randbytes(10 * BLOCK))
        self.other.write_bytes(generator.randbytes(2 * BLOCK + 1234))
        self.info.write_bytes(b"attached")
        (self.disc / "Media/empty").touch()
        os.utime(self.big, (1_000_000_000, 1_000_000_000))
        self.files = {
            path.relative_to(self.disc): path.read_bytes()
            for path in sorted(self.disc.rglob("*"))
            if path.is_file()
        }
        with (self.metadata / "checksums.sha512").open("w") as manifest:
            for name, data in self.files.items():
                manifest.write(f"{hashlib.sha512(data).hexdigest()}  {name}\n")
        self.index = self.metadata / "recovery.par2"
        quiet_run = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "check": True}
        subprocess.run(
            ["par2", "create", f"-B{self.disc}", f"-s{BLOCK}", "-c5", "-n1", "-R"]
            + [str(self.index), str(self.disc / "Media/*"), str(self.info)],
            **quiet_run,
        )
        self.volume = next(self.metadata.glob("recovery.vol*.par2"))
        os.utime(self.big.parent, (1_100_000_000, 1_100_000_000))
        (self.metadata / "raw-v3").touch()
        (self.disc / "README.txt").write_text("Generated")

    def check(self, needed, spots, result, *, available=5, **bad):
        ranges = {getattr(self, name): value for name, value in bad.items()}
        with read_errors(ranges) as self.failed:
            report, _ = quiet(check_par2, self.index, self.disc)
        self.assertEqual((report.needed, report.available), (needed, available))
        self.assertEqual((report.spots, report.result), (spots, result))
        return report

    def test_one_and_several_spots_count_only_the_affected_blocks(self):
        self.check(0, 0, VerifyResult.OK)
        report = self.check(1, 1, VerifyResult.REPAIRABLE, big=[(210_000, 210_001)])
        self.assertEqual(report.unreadable_bytes, CLUSTER)
        self.assertEqual(self.failed, [(self.big, 210_000)])
        # The skipped cluster reaches into the next block.
        self.check(2, 1, VerifyResult.REPAIRABLE, big=[(290_000, 290_001)])
        self.check(1, 1, VerifyResult.REPAIRABLE, big=[(300_000, 300_001)])
        size = 2 * BLOCK + 1234
        self.check(1, 1, VerifyResult.REPAIRABLE, other=[(size - 1, size)])
        self.check(
            4, 3, VerifyResult.REPAIRABLE, big=[(0, 1), (500_000, 600_000)], other=[(1000, 1001)]
        )

    def check_output(self, errors, limit, result, details, verdict, burn_verdict=None):
        for post_burn in (False, True):
            with self.subTest(post_burn=post_burn, limit=limit), read_errors(errors):
                check, output = quiet(
                    verify_disc, self.disc, "sample", max_damage=limit, post_burn=post_burn
                )
                self.assertEqual(check.result, result)
                if post_burn:
                    expected = details + (verdict if burn_verdict is None else burn_verdict)
                else:
                    expected = (
                        "\n── Verifying: sample ──\n"
                        "[INFO]  PAR2 check: .bd-archive/recovery.par2\n" + details + verdict
                    )
                self.assertEqual(self.normalized(output), expected)

    def test_intact_disc_output(self):
        self.check_output(
            {},
            10,
            VerifyResult.OK,
            "Loading: 100.0%  |  <rate>\nScanning: 100.0%  |  <rate>\n",
            "[  OK]  PAR2: data intact\n"
            "[INFO]  Recovery blocks needed: 0 of 5 (0%)\n"
            "[  OK]  Verification passed\n",
            "[INFO]  Recovery blocks needed: 0 of 5 (0%)\n",
        )

    def test_repairable_damage_output_within_and_above_limit(self):
        errors = {self.big: [(210_000, 210_001)]}
        details = (
            "Loading: 100.0%  |  <rate>\n"
            "[WARN]  Media/Films/big.bin - unreadable (Input/output error)\n"
            "Scanning: 100.0%  |  <rate>\n"
            "[WARN]  1 damaged spot (64.0 KiB unreadable)\n"
            "[INFO]  Recovery blocks needed: 1 of 5 (20%)\n"
            "[INFO]  Repair possible: yes\n"
        )
        self.check_output(
            errors,
            20,
            VerifyResult.OK,
            details,
            "[  OK]  Verification passed with damage within the 20% limit\n",
            "[  OK]  Disc kept with damage within the 20% limit\n",
        )
        self.check_output(
            errors,
            0,
            VerifyResult.REPAIRABLE,
            details,
            "[ ERR]  Verification FAILED with damage above the 0% limit\n",
        )

    def test_unrepairable_damage_output(self):
        self.check_output(
            {self.big: [(0, 5 * BLOCK)]},
            10,
            VerifyResult.BROKEN,
            "Loading: 100.0%  |  <rate>\n"
            "[WARN]  Media/Films/big.bin - unreadable (Input/output error)\n"
            "Scanning: 100.0%  |  <rate>\n"
            "[WARN]  1 damaged spot (512.0 KiB unreadable)\n"
            "[INFO]  Recovery blocks needed: 6 of 5 (120%)\n"
            "[INFO]  Repair possible: no\n",
            "[ ERR]  Verification FAILED with damage above the 10% limit\n",
        )

    def test_lost_recovery_blocks_output_with_and_without_damaged_files(self):
        errors = {self.volume: [(1000, 1001)]}
        loading = (
            f"[WARN]  {self.volume.name} - unreadable (Input/output error)\n"
            "Loading: 100.0%  |  <rate>\n"
        )
        self.check_output(
            errors,
            20,
            VerifyResult.OK,
            loading + "Scanning: 100.0%  |  <rate>\n"
            "[WARN]  1 damaged spot (64.0 KiB unreadable) in the recovery data, all files intact\n"
            "[INFO]  Recovery blocks lost: 1 of 5 (20%)\n"
            "[INFO]  Recovery blocks needed: 0 of 4 (0%)\n",
            "[  OK]  Verification passed with damage within the 20% limit\n",
            "[  OK]  Disc kept with damage within the 20% limit\n",
        )
        errors[self.big] = [(0, 1)]
        self.check_output(
            errors,
            10,
            VerifyResult.REPAIRABLE,
            loading + "[WARN]  Media/Films/big.bin - unreadable (Input/output error)\n"
            "Scanning: 100.0%  |  <rate>\n"
            "[WARN]  2 damaged spots (128.0 KiB unreadable)\n"
            "[INFO]  Recovery blocks lost: 1 of 5 (20%)\n"
            "[INFO]  Recovery blocks needed: 1 of 4 (25%)\n"
            "[INFO]  Repair possible: yes\n",
            "[ ERR]  Verification FAILED with damage above the 10% limit\n",
        )

    def test_limit_counts_damaged_recovery_blocks_with_and_without_data_damage(self):
        for data_damage, limit in ((False, 20), (True, 40)):
            errors = {self.volume: [(1000, 1001)]}
            if data_damage:
                errors[self.big] = [(0, 1)]
            with self.subTest(data_damage=data_damage), read_errors(errors):
                passed, output = quiet(verify_disc, self.disc, max_damage=limit)
                failed, _ = quiet(verify_disc, self.disc, max_damage=limit - 1)
            self.assertTrue(passed.accepted_damage)
            self.assertIn(f"Verification passed with damage within the {limit}% limit", output)
            self.assertEqual(failed.result, VerifyResult.REPAIRABLE)

    def test_wrong_data_without_a_read_error(self):
        with self.big.open("r+b") as file:
            file.seek(150_000)
            file.write(bytes(100_000))
        self.check(2, 1, VerifyResult.REPAIRABLE)
        # A separate unreadable spot in the same file is counted on its own.
        self.check(3, 2, VerifyResult.REPAIRABLE, big=[(700_000, 700_001)])

    def test_unreadable_data_is_damage_even_if_it_was_zero(self):
        self.big.write_bytes(bytes(10 * BLOCK))
        for path in self.metadata.glob("*.par2"):
            path.unlink()
        par2.create(self.big, block_size=BLOCK, recovery_blocks=2)
        index = self.big.with_name("big.bin.par2")
        with read_errors({self.big: [(0, 1)]}):
            report, _ = quiet(check_par2, index, index.parent)
        self.assertEqual((report.needed, report.available), (1, 2))

    def test_too_much_damage(self):
        self.check(5, 1, VerifyResult.REPAIRABLE, big=[(0, 5 * BLOCK - CLUSTER)])
        self.check(6, 1, VerifyResult.BROKEN, big=[(0, 5 * BLOCK)])
        self.other.unlink()
        self.check(3, 1, VerifyResult.REPAIRABLE)
        self.big.unlink()
        self.check(13, 2, VerifyResult.BROKEN)

    def test_damage_in_the_recovery_files(self):
        report = self.check(0, 1, VerifyResult.REPAIRABLE, available=4, volume=[(1000, 1001)])
        self.assertTrue(report.recovery_unreadable)
        self.check(1, 2, VerifyResult.REPAIRABLE, available=4, volume=[(1000, 1001)], big=[(0, 1)])
        self.check(
            5, 2, VerifyResult.BROKEN, available=4, volume=[(1000, 1001)], big=[(0, 401_000)]
        )
        with self.volume.open("r+b") as file:
            file.seek(5000)
            file.write(b"wrong")
        report = self.check(0, 1, VerifyResult.REPAIRABLE, available=4)
        self.assertFalse(report.recovery_unreadable)
        # The volume repeats the data of the index.
        self.check(0, 2, VerifyResult.REPAIRABLE, available=4, index=[(0, 1)])

    def test_counts_match_par2_when_the_bad_data_reads_as_zeros(self):
        with self.big.open("r+b") as file:
            file.seek(290_000)
            file.write(bytes(CLUSTER))
        self.check(2, 1, VerifyResult.REPAIRABLE)
        output = subprocess.run(
            ["par2", "verify", f"-B{self.disc}", str(self.index)], capture_output=True, text=True
        )
        self.assertEqual(output.returncode, 1)
        self.assertIn("You have 12 out of 14 data blocks available.", output.stdout)
        self.assertIn("You have 5 recovery blocks available.", output.stdout)

    def extract(self, expected_exit=0, **bad):
        args = argparse.Namespace(
            iso=[str(self.disc)], device=None, output=str(self.output), workdir=None
        )
        ranges = {getattr(self, name): value for name, value in bad.items()}
        with read_errors(ranges):
            try:
                _, output = quiet(extract.cmd_extract, args)
                code = 0
            except SystemExit as exc:
                output, code = "", exc.code
        self.assertEqual(code, expected_exit, output)
        return output

    def assert_copied(self, *except_for):
        copied = {p.relative_to(self.output) for p in self.output.rglob("*") if p.is_file()}
        self.assertEqual(copied, set(self.files))
        for name, data in self.files.items():
            if name not in except_for:
                self.assertEqual((self.output / name).read_bytes(), data, name)

    def test_extract_copies_only_the_payload_without_reading_par2(self):
        with patch.object(extract_raw, "check_par2") as check:
            self.extract()
        check.assert_not_called()
        self.assert_copied()
        self.assertEqual((self.output / "Media/Films/big.bin").stat().st_mtime, 1_000_000_000)
        self.assertEqual((self.output / "Media/Films").stat().st_mtime, 1_100_000_000)

    def test_extract_repairs_unreadable_and_wrong_data(self):
        data = bytearray(self.files[Path("Info.txt")])
        data[0] ^= 1
        self.info.write_bytes(data)
        unrelated = self.output / "Media/Films/big.bin.1"
        unrelated.parent.mkdir(parents=True)
        unrelated.write_text("not from this disc")
        self.extract(big=[(290_000, 290_001)])
        self.assertEqual(unrelated.read_text(), "not from this disc")
        unrelated.unlink()
        self.assert_copied()
        self.assertEqual((self.output / "Media/Films/big.bin").stat().st_mtime, 1_000_000_000)

    def test_extract_restores_a_missing_file(self):
        self.other.unlink()
        self.extract()
        self.assert_copied()

    def test_extract_repairs_with_unreadable_recovery_data(self):
        with patch.object(extract_raw.par2, "repair", wraps=par2.repair) as repair:
            self.extract(big=[(0, 1)], volume=[(1000, 1001)])
        # par2 itself cannot read past the error on the disc.
        self.assertFalse(repair.call_args.args[0].is_relative_to(self.disc))
        self.assert_copied()

    def test_extract_with_damaged_checksum_list_uses_par2(self):
        (self.metadata / "checksums.sha512").write_text("damaged")
        self.extract()
        self.assert_copied()
        shutil.rmtree(self.output)
        self.extract(big=[(0, 1)])
        self.assert_copied()

    def test_extract_keeps_the_gap_if_repair_is_impossible(self):
        for case in ("too much damage", "no recovery data", "no space", "par2 fails"):
            with self.subTest(case), contextlib.ExitStack() as stack:
                shutil.rmtree(self.output)
                bad = (0, 1)
                size = CLUSTER
                if case == "too much damage":
                    bad = (0, 8 * CLUSTER)
                    size = 8 * CLUSTER
                elif case == "no space":
                    usage = shutil.disk_usage(self.root)
                    copied = sum(map(len, self.files.values()))
                    stack.enter_context(
                        patch.object(
                            extract_raw.shutil,
                            "disk_usage",
                            side_effect=[usage, usage._replace(free=10 * BLOCK - 1)],
                        )
                    )
                    self.assertGreater(usage.free, copied)
                elif case == "par2 fails":
                    stack.enter_context(
                        patch.object(extract_raw.par2, "repair", return_value=False)
                    )
                elif case == "no recovery data":
                    for path in [self.index, self.volume]:
                        path.rename(self.root / path.name)
                self.extract(1, big=[bad])
                name = Path("Media/Films/big.bin")
                self.assert_copied(name)
                self.assertEqual(
                    (self.output / name).read_bytes(), bytes(size) + self.files[name][size:]
                )
                if case == "no recovery data":
                    for path in [self.index, self.volume]:
                        (self.root / path.name).rename(path)

    def test_extract_output_of_a_disc_that_cannot_be_repaired(self):
        ranges = {self.big: [(0, 8 * CLUSTER)]}
        disc = find_raw_disc(self.disc)
        with read_errors(ranges):
            intact, output = quiet(extract_raw.extract_raw, disc, self.output)
        self.assertFalse(intact)
        self.assertEqual(
            self.normalized(output),
            """

── Copy raw disc 1 ──

[INFO]  Copying & Checking 4 files (1.1 MiB)
[WARN]  Media/Films/big.bin - unreadable (Input/output error)
Copying & Checking: 100.0%  |  <rate>
[WARN]  4 files checked: 3 ok, 1 damaged


── Checking the recovery data ──

Loading: 100.0%  |  <rate>
Scanning: 100.0%  |  <rate>
[ ERR]  1 damaged spot (found 4 of 10 blocks), repair NOT possible

You have 8 out of 14 data blocks available, 6 are damaged.
You have 5 out of 5 recovery blocks available.
Not enough recovery blocks available, need 6 but only 5 are available.


── Result ──

[ ERR]  Still damaged: Media/Films/big.bin
[ ERR]  Copied with damaged files to <output>
""",
        )

    def normalized(self, output):
        """Replace what depends on the run or on the par2 version."""
        output = output.replace(str(self.output), "<output>")
        output = re.sub(r"  \|  [\d.]+ \w+/s  \|  ETA \d+m\d\ds", "  |  <rate>", output)
        return re.sub(r"Loaded \d+ new packets\n", "Loaded <n> new packets\n", output)

    def test_extract_output_of_an_intact_disc(self):
        intact, output = quiet(extract_raw.extract_raw, find_raw_disc(self.disc), self.output, 2)
        self.assertTrue(intact)
        self.assertEqual(
            self.normalized(output),
            """

── Copy raw disc 2 ──

[INFO]  Copying & Checking 4 files (1.1 MiB)
Copying & Checking: 100.0%  |  <rate>
[  OK]  4 files checked: 4 ok, 0 damaged


── Result ──

[  OK]  4 files copied
[  OK]  Copy complete: <output>
""",
        )

    def test_extract_output_of_a_repaired_disc(self):
        self.other.unlink()
        # One damaged recovery block leaves exactly as many as needed.
        with self.volume.open("r+b") as file:
            file.seek(1000)
            file.write(b"wrong")
        with read_errors({self.big: [(210_000, 210_001)]}):
            intact, output = quiet(extract_raw.extract_raw, find_raw_disc(self.disc), self.output)
        self.assertTrue(intact)
        # The last progress before a file ends depends on the par2 version.
        output = re.sub(r"(Verifying \w+ files.*\n+)Scanning: [\d.]+%", r"\1Scanning: <n>%", output)
        output = re.sub(r"Repairing: [\d.]+%", "Repairing: <n>%", output)
        self.assertEqual(
            self.normalized(output),
            f"""

── Copy raw disc 1 ──

[INFO]  Copying & Checking 3 files (976.6 KiB)
[WARN]  Media/other [1].bin - missing
[WARN]  Media/Films/big.bin - unreadable (Input/output error)
Copying & Checking: 100.0%  |  <rate>
[WARN]  4 files checked: 2 ok, 2 damaged


── Checking the recovery data ──

[WARN]  {self.volume.name} - damaged
Loading: 100.0%  |  <rate>
Scanning: 100.0%  |  <rate>
[WARN]  3 damaged spots (found 9 of 13 blocks), repair possible

Loading "recovery.par2".
Loaded <n> new packets
Loading "{self.volume.name}".
Loaded 4 new packets including 4 recovery blocks

Recovery set: 3 files with recovery data, 0 files without recovery data.
The block size used was 100000 bytes.
The total size of the data files is 1201242 bytes.

Verifying source files:
Scanning: <n>%  |  <rate>
Scanning extra files:

You have 10 out of 14 data blocks available, 4 are damaged.
You have 4 out of 5 recovery blocks available, 1 is damaged.
Need 4 out of 4 recovery blocks to repair the damaged data blocks.


── Repair ──

[INFO]  Repairing 2 files with 4 recovery blocks:
        Media/Films/big.bin (1 of 10 blocks damaged)
        Media/other [1].bin (3 of 3 blocks damaged)
Computing Reed Solomon matrix.
Constructing: done.
Solving: done.
Repairing: <n>%
Wrote 1201234 bytes to disk


── Verifying repaired files ──

Scanning: <n>%
Repair complete.


── Result ──

[  OK]  2 files repaired
[  OK]  3 files copied
[  OK]  Copy complete: <output>
""",
        )

    def test_failed_and_unknown_par2_output_is_shown(self):
        fake = self.root / "bin/par2"
        fake.parent.mkdir()
        fake.write_text(
            "#!/bin/sh\n"
            "printf 'Scanning: 1.0%%\\rScanning: 2.0%%\\r'\n"
            "echo 'Repair is required.'\n"
            "echo 'Something new' >&2\n"
            "echo 'Target: \"other\" - damaged. Found 1 of 2 data blocks.'\n"
            "exit 5\n"
        )
        fake.chmod(0o755)
        progress = Par2RepairProgress(self.output, {"known"}, self.fail)
        with patch.dict(os.environ, {"PATH": f"{fake.parent}:{os.environ['PATH']}"}):
            success, output = quiet(
                lambda: par2.repair(self.index, base_dir=self.output, progress=progress)
            )
        self.assertFalse(success)
        self.assertEqual(
            output,
            "Scanning: 2.0%\n"
            "Something new\n"
            "[WARN]  other - damaged. Found 1 of 2 data blocks\n"
            "[ ERR]  par2 failed (exit 5), its complete output:\n"
            "Scanning: 2.0%\n"
            "Repair is required.\n"
            "Something new\n"
            'Target: "other" - damaged. Found 1 of 2 data blocks.\n',
        )

    def test_extract_never_overwrites_and_copies_several_discs(self):
        existing = self.output / "Info.txt"
        existing.write_text("mine")
        with self.assertRaisesRegex(ValueError, "nothing copied: Info.txt"):
            self.extract()
        self.assertEqual([p.name for p in self.output.iterdir()], ["Info.txt"])
        self.assertEqual(existing.read_text(), "mine")
        existing.unlink()
        # A file missing on the disc would be created by a repair.
        self.other.unlink()
        existing = self.output / "Media/other [1].bin"
        existing.parent.mkdir()
        existing.write_text("mine")
        with self.assertRaisesRegex(ValueError, "nothing copied"):
            self.extract()
        existing.unlink()
        self.extract()
        second = self.root / "second"
        (second / "Media").mkdir(parents=True)
        (second / "Media/new").write_bytes(b"new")
        (second / ".bd-archive").mkdir()
        digest = hashlib.sha512(b"new").hexdigest()
        (second / ".bd-archive/checksums.sha512").write_text(f"{digest}  Media/new\n")
        self.disc = second
        self.extract()
        self.assertEqual((self.output / "Media/new").read_bytes(), b"new")

    def test_extract_checks_free_space_before_copying(self):
        usage = shutil.disk_usage(self.root)._replace(free=100)
        with (
            patch.object(extract_raw.shutil, "disk_usage", return_value=usage),
            self.assertRaisesRegex(ValueError, "Not enough free space"),
        ):
            self.extract()
        self.assertEqual(list(self.output.iterdir()), [])


class LegacyLayoutTests(TemporaryTests):
    def test_extract_recognizes_raw_discs_in_a_drive_and_in_an_iso(self):
        disc = self.root / "disc"
        (disc / ".bd-archive").mkdir(parents=True)
        (disc / "file").write_bytes(b"data")
        digest = hashlib.sha512(b"data").hexdigest()
        (disc / ".bd-archive/checksums.sha512").write_text(f"{digest}  file\n")
        iso = self.root / "disc.iso"
        iso.touch()
        for name, inputs in (("drive", None), ("iso", [str(iso)])):
            with (
                self.subTest(name),
                patch.object(extract, "resolve_device", return_value="/dev/mock"),
                patch.object(extract, "_mount_with_prompt", return_value=disc) as prompt,
                patch.object(extract, "loop_mounted", return_value=contextlib.nullcontext(disc)),
                patch.object(extract, "check_deps"),
                patch.object(extract.DiscIO, "umount") as umount,
                patch.object(extract.DiscIO, "eject") as eject,
            ):
                output = self.root / name
                args = argparse.Namespace(iso=inputs, device=None, output=str(output), workdir=None)
                quiet(extract.cmd_extract, args)
                self.assertEqual([p.name for p in output.iterdir()], ["file"])
                # A drive holds one disc: copy it, release it and stop.
                calls = 1 if inputs is None else 0
                self.assertEqual(
                    [prompt.call_count, umount.call_count, eject.call_count], [calls] * 3
                )

    def test_extract_copies_the_payload_of_every_raw_layout(self):
        digest = hashlib.sha512(b"data").hexdigest()
        for version in (1, 2, 3):
            with self.subTest(version=version):
                disc = self.root / f"disc{version}"
                metadata = disc if version == 2 else disc / ".bd-archive"
                metadata.mkdir(parents=True)
                (disc / "Media").mkdir()
                (disc / "Media/README.txt").write_bytes(b"data")
                (metadata / "checksums.sha512").write_text(f"{digest}  Media/README.txt\n")
                if version > 1:
                    (disc / "README.txt").write_text("Generated")
                if version == 3:
                    (metadata / "raw-v3").touch()
                output = self.root / f"output{version}"
                output.mkdir()
                raw = find_raw_disc(disc)
                self.assertEqual(raw.version, version)
                intact, _ = quiet(extract_raw.extract_raw, raw, output)
                self.assertTrue(intact)
                self.assertEqual(
                    [p.relative_to(output).as_posix() for p in sorted(output.rglob("*"))],
                    ["Media", "Media/README.txt"],
                )


def damaged_set(needed, total):
    return Par2Report(
        needed=needed,
        available=total,
        recovery_blocks=total,
        spots=1,
        damaged={"file": DamagedFile(size=100 * BLOCK, damaged=needed, blocks=100)},
    )


class DamageLimitTests(TemporaryTests):
    def check(self, reports, *options, drive=False, iso=False):
        for number in range(len(reports)):
            (self.root / f"set{number}.par2").touch()
        target = self.root
        if iso:
            target = self.root / "disc.iso"
            target.touch()
        args = build_parser().parse_args(["verify", str(target), *options])
        output = io.StringIO()
        with (
            patch(CHECK_PAR2, side_effect=reports),
            patch.object(Path, "is_block_device", return_value=drive),
            patch.object(verify, "DiscIO") as device,
            patch.object(verify, "check_deps"),
            patch.object(verify, "loop_mounted", return_value=contextlib.nullcontext(self.root)),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(output),
            self.assertRaises(SystemExit) as exit_code,
        ):
            device.return_value.mount.return_value = (self.root, "")
            verify.cmd_verify(args)
        return exit_code.exception.code, output.getvalue()

    def test_drive_default_includes_exactly_ten_percent(self):
        code, output = self.check([damaged_set(1, 10)], drive=True)
        self.assertEqual(code, 0)
        self.assertIn("[WARN]  1 damaged spot\n", output)
        self.assertIn("[INFO]  Recovery blocks needed: 1 of 10 (10%)\n", output)
        self.assertTrue(
            output.endswith("[  OK]  Verification passed with damage within the 10% limit\n")
        )

    def test_each_set_must_pass_without_rounding_or_pooling_blocks(self):
        above = damaged_set(10, 99)
        below = damaged_set(1, 100)
        for reports in ([above, below], [below, above]):
            code, output = self.check(reports, "--max-damage", "10")
            self.assertEqual(code, 1)
            self.assertEqual(output.count("Recovery blocks needed:"), 2)
            self.assertTrue(
                output.endswith("[ ERR]  Verification FAILED with damage above the 10% limit\n")
            )

    def test_no_readable_recovery_blocks(self):
        report = damaged_set(3, 78)
        report.available = 0
        code, output = self.check([report], "--max-damage", "100")
        self.assertEqual(code, 2)
        self.assertTrue(
            output.endswith(
                "[INFO]  Recovery blocks lost: 78 of 78 (100%)\n"
                "[INFO]  Recovery blocks needed: 3 of 0\n"
                "[INFO]  Repair possible: no\n"
                "[ ERR]  Verification FAILED with damage above the 100% limit\n"
            )
        )

    def test_failed_par2_check_takes_precedence_over_the_damage_limit(self):
        code, output = self.check([damaged_set(2, 78), ValueError("invalid index")])
        self.assertEqual(code, 2)
        self.assertTrue(
            output.endswith(
                "[ ERR]  PAR2 verification failed: invalid index\n[ ERR]  Verification FAILED\n"
            )
        )

    def test_folders_and_isos_require_intact_data_unless_overridden(self):
        for iso in (False, True):
            with self.subTest(iso=iso):
                self.assertEqual(self.check([damaged_set(1, 20)], iso=iso)[0], 1)
                self.assertEqual(
                    self.check([damaged_set(1, 20)], "--max-damage", "5", iso=iso)[0], 0
                )

    def test_zero_rejects_even_a_spot_that_costs_no_blocks(self):
        spot = Par2Report(available=10, recovery_blocks=10, spots=1)
        self.assertEqual(self.check([spot], "--max-damage", "0", drive=True)[0], 1)
        self.assertEqual(self.check([spot], drive=True)[0], 0)

    def test_full_limit_still_requires_repairable_damage(self):
        self.assertEqual(self.check([damaged_set(10, 10)], "--max-damage", "100")[0], 0)
        self.assertEqual(self.check([damaged_set(11, 10)], "--max-damage", "100")[0], 2)

    def test_invalid_limits(self):
        parser = build_parser()
        for command in (["burn", "-i", "out"], ["verify"]):
            for value in ("-1", "101", "1.5", "10%", "none"):
                with (
                    self.subTest(command=command, value=value),
                    contextlib.redirect_stderr(io.StringIO()),
                    self.assertRaises(SystemExit) as error,
                ):
                    parser.parse_args([*command, "--max-damage", value])
                self.assertEqual(error.exception.code, 2)


class KeepDamagedDiscTests(TemporaryTests):
    def burn(self, reports, answers, *options, discs=1):
        """Verify sample contents after each simulated burn or retry."""
        for number in range(1, discs + 1):
            (self.root / f"disc_{number:04d}.iso").write_bytes(b"fake ISO")
        (self.root / "recovery.par2").touch()
        drive = Mock(device="/dev/mock")
        drive.mount_with_retry.return_value = (self.root, None)
        args = build_parser().parse_args(["burn", "-i", str(self.root), *options])
        output = io.StringIO()
        replies = iter(answers)

        def answer(question):
            reply = next(replies)
            print(question + reply)
            return reply

        with (
            patch.object(burn, "check_deps"),
            patch.object(burn, "resolve_device", return_value=drive.device),
            patch.object(burn, "DiscIO", return_value=drive),
            patch.object(burn, "prepare_disc_capacity", return_value=32768),
            patch.object(burn.udev, "is_available", return_value=True),
            patch.object(burn, "prompt_disc"),
            patch.object(burn.time, "sleep"),
            patch.object(burn, "styled_input", side_effect=answer) as prompt,
            patch.object(burn, "iso_volume_label", side_effect=lambda path: path.stem),
            patch.object(burn, "_other_drives", return_value=[]),
            patch.object(burn, "wait_for_burned_disc", return_value=drive.device),
            patch(CHECK_PAR2, side_effect=reports) as check,
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(output),
        ):
            try:
                burn.cmd_burn(args)
                code = 0
            except SystemExit as exc:
                code = exc.code
        self.assertEqual(check.call_count, len(reports))
        return code, [call.args[0] for call in prompt.call_args_list], drive, output.getvalue()

    def test_keep_needs_an_explicit_answer(self):
        code, prompts, drive, output = self.burn(
            [damaged_set(1, 10)], ["", "y", " K "], "--max-damage", "0"
        )
        self.assertEqual(code, 0)
        self.assertEqual(prompts, [KEEP] * 3)
        drive.eject.assert_called_once()
        self.assertIn("Kept with repairable damage: disc 1 (disc_0001)", output)

    def test_failed_verdict_immediately_precedes_keep_prompt(self):
        code, _, _, output = self.burn([damaged_set(12, 78)], ["k"])
        self.assertEqual(code, 0)
        self.assertIn(
            "[INFO]  Post-burn verification...\n"
            "[WARN]  1 damaged spot\n"
            "[INFO]  Recovery blocks needed: 12 of 78 (16%)\n"
            "[INFO]  Repair possible: yes\n"
            "[ ERR]  Verification FAILED with damage above the 10% limit\n"
            f"{KEEP}k\n[  OK]  Disc 1/1 done\n",
            output,
        )

    def test_retry_and_cancel(self):
        code, prompts, _, output = self.burn([damaged_set(10, 99), Par2Report()], ["r"])
        self.assertEqual(code, 0)
        self.assertEqual(prompts, [KEEP])
        self.assertNotIn("Kept with repairable damage", output)
        exit_code, _, drive, _ = self.burn([damaged_set(10, 99)], ["q"])
        self.assertEqual(exit_code, 1)
        drive.eject.assert_not_called()

    def test_unrepairable_disc_cannot_be_kept(self):
        exit_code, prompts, _, output = self.burn(
            [damaged_set(11, 10)] * 2, ["k", "q"], "--max-damage", "100"
        )
        self.assertEqual(exit_code, 1)
        self.assertNotIn(KEEP, prompts)
        self.assertIn(
            "[INFO]  Repair possible: no\n"
            "[ ERR]  Verification FAILED with damage above the 100% limit\n"
            "[ ERR]  Post-burn verification failed!\n",
            output,
        )

    def test_default_keeps_disc_without_asking_continues_and_names_it_in_summary(self):
        code, prompts, drive, output = self.burn([damaged_set(1, 10), Par2Report()], [], discs=2)
        self.assertEqual(code, 0)
        self.assertEqual(prompts, [])
        self.assertEqual(drive.burn.call_count, 2)
        self.assertIn("[WARN]  1 damaged spot\n", output)
        self.assertIn("[  OK]  Disc kept with damage within the 10% limit\n", output)
        self.assertTrue(
            output.endswith("[WARN]  Kept with repairable damage: disc 1 (disc_0001)\n")
        )
