import contextlib
import io
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, mock_open, patch

from bd_archive.archive import disc
from bd_archive.commands import extract
from bd_archive.tools import lsof, mount, udisks

OTHER = "12 1 11:1 / /media/other ro - udf /dev/other ro\n"
SELECTED = "13 1 11:0 / /media/Disc\\0401 ro - udf /dev/selected ro\n"
MOUNT_ERROR = (
    "[ ERR]  Could not mount disc: it is already mounted at /media/Disc 1 "
    "and could not be unmounted\n"
)


def unmount_failure(name: str):
    detail = f"Error unmounting: GDBus.Error:org.freedesktop.UDisks2.Error.{name}: details"
    return subprocess.CompletedProcess([], 1, stderr=detail + "\n")


class DiscMountTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.device = self.root / "selected"
        alias = self.root / "drive"
        alias.symlink_to(self.device)
        self.dio = disc.DiscIO(str(alias))
        self.preferred = self.root / "mount"
        self.output = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(contextlib.redirect_stderr(self.output))
        self.paths = self.enterContext(patch.object(mount, "Path"))
        self.paths.return_value.stat.return_value = Mock(
            st_mode=stat.S_IFBLK, st_rdev=os.makedev(11, 0)
        )
        self.mounts(OTHER + SELECTED)
        self.tools = Mock()
        self.enterContext(patch.object(mount, "mount", self.tools.mount))
        self.enterContext(patch.object(udisks, "mount", self.tools.fallback))
        self.enterContext(patch.object(udisks, "run", self.tools.udisks))
        self.lsof = self.enterContext(patch.object(lsof.subprocess, "run"))
        self.lsof.return_value = subprocess.CompletedProcess([], 1, stdout="")
        self.available = self.enterContext(patch.object(udisks, "is_available", return_value=True))
        self.tools.mount.return_value = (True, "")
        self.tools.udisks.return_value = subprocess.CompletedProcess([], 0)

    def mounts(self, rows):
        self.paths.return_value.open = mock_open(read_data=rows)

    def test_unmounts_only_the_selected_drive_then_mounts_it_afresh(self):
        self.tools.mount.return_value = (False, "permission denied")
        self.tools.fallback.return_value = ("/media/new", "")
        self.assertEqual(self.dio.mount(self.preferred), (Path("/media/new"), ""))
        self.assertEqual(
            self.paths.call_args_list, [call(str(self.device)), call("/proc/self/mountinfo")]
        )
        self.assertEqual(
            self.tools.mock_calls,
            [
                call.udisks(
                    ["udisksctl", "unmount", "-b", str(self.device), "--no-user-interaction"],
                    capture=True,
                    check=False,
                ),
                call.mount(str(self.device), self.preferred),
                call.fallback(str(self.device)),
            ],
        )
        self.assertEqual(
            self.output.getvalue(),
            "[INFO]  Disc is already mounted at /media/Disc 1, unmounting it\n",
        )

    def test_busy_disc_keeps_the_extract_retry(self):
        busy = unmount_failure("DeviceBusy")
        self.tools.udisks.side_effect = [busy, self.tools.udisks.return_value]
        self.lsof.return_value = subprocess.CompletedProcess(
            [], 0, stdout="p10\nczsh\np11\ncmpv\np12\ncmpv\np13\ncbd-archive\n"
        )
        with (
            patch.object(lsof.os, "getpid", return_value=13),
            patch.object(extract, "prompt_disc"),
            patch.object(extract, "prompt_yn", return_value=True) as retry,
        ):
            result = extract._mount_with_prompt(self.dio, self.preferred, "Insert disc 1")
        self.assertEqual(
            self.lsof.call_args.args[0], ["lsof", "-nP", "-Fpc", "+f", "--", "/media/Disc 1"]
        )
        retry.assert_called_once_with("Retry?")
        self.assertEqual(result, self.preferred)
        self.tools.mount.assert_called_once()
        self.assertEqual(
            self.output.getvalue(),
            MOUNT_ERROR + "[INFO]  It is still in use by: mpv, zsh\n"
            "[INFO]  Close these programs, or take the disc out and insert it again.\n"
            "[INFO]  Disc is already mounted at /media/Disc 1, unmounting it\n",
        )

    def report_failure(self):
        mounted, error = self.dio.mount(self.preferred)
        self.assertIsNone(mounted)
        disc.log_mount_error("Could not mount disc", error)
        self.tools.mount.assert_not_called()
        self.tools.fallback.assert_not_called()

    def test_busy_disc_without_names_or_when_lsof_times_out(self):
        self.tools.udisks.return_value = unmount_failure("DeviceBusy")
        for failure in (None, FileNotFoundError(), subprocess.TimeoutExpired("lsof", 2)):
            with self.subTest(failure=failure):
                self.lsof.side_effect = failure
                self.report_failure()
                self.assertEqual(self.lsof.call_args.kwargs["timeout"], 2)
                self.assertEqual(
                    self.output.getvalue(),
                    MOUNT_ERROR + "[INFO]  It is still in use by a program.\n"
                    "[INFO]  Close it, or take the disc out and insert it again.\n",
                )
                self.output.seek(0)
                self.output.truncate()

    def test_no_udisks_leaves_the_existing_mount_alone(self):
        self.available.return_value = False
        missing = FileNotFoundError(2, "No such file or directory", "udisksctl")
        self.tools.udisks.side_effect = missing
        self.report_failure()
        self.assertEqual(
            self.output.getvalue(), MOUNT_ERROR + f"[INFO]  Unmounting failed: {missing}\n"
        )
        self.lsof.assert_not_called()

    def test_other_unmount_errors_keep_the_original_message(self):
        failure = unmount_failure("Failed")
        failure.stderr = failure.stderr.strip() + " DeviceBusy or NotAuthorized\n"
        self.tools.udisks.return_value = failure
        self.report_failure()
        self.assertEqual(
            self.output.getvalue(), MOUNT_ERROR + f"[INFO]  Unmounting failed: {failure.stderr}"
        )
        self.lsof.assert_not_called()

    def test_permission_failure_returns_to_the_post_burn_retry(self):
        for name in ("NotAuthorized", "NotAuthorizedCanObtain", "NotAuthorizedDismissed"):
            with self.subTest(name=name), patch.object(disc.time, "sleep") as sleep:
                self.tools.udisks.return_value = unmount_failure(name)
                mounted, error = self.dio.mount_with_retry(self.preferred)
                self.assertIsNone(mounted)
                sleep.assert_not_called()
                disc.log_mount_error("Could not mount disc for verification", error)
                self.assertEqual(
                    self.output.getvalue(),
                    MOUNT_ERROR + "[INFO]  You do not have permission to unmount it. "
                    "Take the disc out and insert it again.\n",
                )
                self.output.seek(0)
                self.output.truncate()
        self.lsof.assert_not_called()
        self.tools.mount.assert_not_called()

    def test_waiting_for_the_next_disc_reports_a_busy_mount_once(self):
        busy = unmount_failure("DeviceBusy")
        self.tools.udisks.side_effect = [busy, busy, self.tools.udisks.return_value]
        with (
            patch.object(extract, "cbreak_stdin", contextlib.nullcontext),
            patch.object(extract, "read_keypress", return_value=None),
            patch.object(extract.eject_tool, "drive_status", return_value=None),
        ):
            result = extract._wait_for_next_disc(self.dio, self.preferred, 2)
        self.assertEqual(result, self.preferred)
        self.assertEqual(self.output.getvalue().count("could not be unmounted"), 1)
        self.lsof.assert_called_once()

    def test_unmounted_disc_and_unrelated_mount_need_no_udisks(self):
        for rows in ("", OTHER):
            with self.subTest(rows=rows):
                self.mounts(rows)
                self.assertEqual(self.dio.mount(self.preferred), (self.preferred, ""))
        self.available.assert_not_called()
        self.tools.udisks.assert_not_called()
        self.assertEqual(self.output.getvalue(), "")

    def test_other_errors_keep_both_diagnostics_regardless_of_wording(self):
        self.mounts(OTHER)
        self.tools.mount.return_value = (False, "permission denied")
        self.tools.fallback.return_value = (None, "AlreadyMounted")
        mounted, error = self.dio.mount(self.preferred)
        self.assertIsNone(mounted)
        disc.log_mount_error("Could not mount disc", error)
        self.assertEqual(
            self.output.getvalue(),
            "[ ERR]  Could not mount disc\n"
            "[ ERR]    mount: permission denied | udisksctl: AlreadyMounted\n",
        )
        self.tools.udisks.assert_not_called()

    def test_iso_input_skips_the_drive_mount_check(self):
        with (
            patch.object(udisks, "loop_setup", return_value=(True, str(self.device), "")),
            patch.object(udisks, "loop_delete"),
            patch.object(mount, "umount", return_value=True),
            patch.object(disc.time, "sleep"),
            disc.loop_mounted(self.root / "example.iso"),
        ):
            self.paths.assert_not_called()
            self.tools.udisks.assert_not_called()
