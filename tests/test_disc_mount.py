import contextlib
import io
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, mock_open, patch

from bd_archive.archive import disc
from bd_archive.commands import extract
from bd_archive.tools import mount, udisks

OTHER = "12 1 11:1 / /media/other ro - udf /dev/other ro\n"
SELECTED = "13 1 11:0 / /media/Disc\\0401 ro - udf /dev/selected ro\n"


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
        self.enterContext(patch.object(udisks, "unmount", self.tools.unmount))
        self.available = self.enterContext(patch.object(udisks, "is_available", return_value=True))
        self.tools.mount.return_value = (True, "")
        self.tools.unmount.return_value = True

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
                call.unmount(str(self.device)),
                call.mount(str(self.device), self.preferred),
                call.fallback(str(self.device)),
            ],
        )
        self.assertEqual(
            self.output.getvalue(),
            "[INFO]  Disc is already mounted at /media/Disc 1, unmounting it\n",
        )

    def test_busy_disc_keeps_the_extract_retry(self):
        self.tools.unmount.side_effect = [False, True]
        with (
            patch.object(extract, "prompt_disc"),
            patch.object(extract, "prompt_yn", return_value=True) as retry,
        ):
            result = extract._mount_with_prompt(self.dio, self.preferred, "Insert disc 1")
        retry.assert_called_once_with("Retry?")
        self.assertEqual(result, self.preferred)
        self.tools.mount.assert_called_once()
        self.assertEqual(
            self.output.getvalue(),
            "[ ERR]  Could not mount disc: it is already mounted at /media/Disc 1 "
            "and could not be unmounted\n"
            "[INFO]  Close the programs that use it, or take the disc out and insert it again.\n"
            "[INFO]  Disc is already mounted at /media/Disc 1, unmounting it\n",
        )

    def test_no_udisks_leaves_the_existing_mount_alone(self):
        self.available.return_value = False
        self.assertEqual(self.dio.mount(self.preferred), (None, disc.UnmountError("/media/Disc 1")))
        self.assertEqual(self.tools.mock_calls, [])

    def test_permission_failure_returns_to_the_post_burn_retry(self):
        self.tools.unmount.side_effect = PermissionError
        with patch.object(disc.time, "sleep") as sleep:
            result = self.dio.mount_with_retry(self.preferred)
        self.assertEqual(result, (None, disc.UnmountError("/media/Disc 1")))
        sleep.assert_not_called()
        self.tools.mount.assert_not_called()

    def test_waiting_for_the_next_disc_reports_a_busy_mount_once(self):
        self.tools.unmount.side_effect = [False, False, True]
        with (
            patch.object(extract, "cbreak_stdin", contextlib.nullcontext),
            patch.object(extract, "read_keypress", return_value=None),
            patch.object(extract.eject_tool, "drive_status", return_value=None),
        ):
            result = extract._wait_for_next_disc(self.dio, self.preferred, 2)
        self.assertEqual(result, self.preferred)
        self.assertEqual(self.output.getvalue().count("could not be unmounted"), 1)

    def test_unmounted_disc_and_unrelated_mount_need_no_udisks(self):
        for rows in ("", OTHER):
            with self.subTest(rows=rows):
                self.mounts(rows)
                self.assertEqual(self.dio.mount(self.preferred), (self.preferred, ""))
        self.available.assert_not_called()
        self.tools.unmount.assert_not_called()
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
        self.tools.unmount.assert_not_called()

    def test_iso_input_skips_the_drive_mount_check(self):
        with (
            patch.object(udisks, "loop_setup", return_value=(True, str(self.device), "")),
            patch.object(udisks, "loop_delete"),
            patch.object(mount, "umount", return_value=True),
            patch.object(disc.time, "sleep"),
            disc.loop_mounted(self.root / "example.iso"),
        ):
            self.paths.assert_not_called()
            self.tools.unmount.assert_not_called()
