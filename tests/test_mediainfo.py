import contextlib
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch

from bd_archive.archive.disc import prepare_disc_capacity
from bd_archive.cli import build_parser
from bd_archive.commands.burn import cmd_burn
from bd_archive.commands.create import cmd_create
from bd_archive.tools.mediainfo import detect_disc_capacity

UNFORMATTED_BD_RE = """\
INQUIRY:                [HL-DT-ST][BD-RE BU40N     ][1.05]
GET [CURRENT] CONFIGURATION:
 Mounted Media:         43h, BD-RE
 Media ID:              CMCMAG/CN2
 Current Write Speed:   2.0x4495=8992KB/s
 Write Speed #0:        2.0x4495=8992KB/s
 Speed Descriptor#0:    00/12219391 R@6.0x4495=26976KB/s W@2.0x4495=8992KB/s
READ DISC INFORMATION:
 Disc status:           blank
 Number of Sessions:    1
 State of Last Session: empty
 "Next" Track:          1
 Number of Tracks:      1
READ FORMAT CAPACITIES:
 unformatted:\t\t12219392*2048=25025314816
 00h(3000):\t\t11826176*2048=24220008448
 30h(3000):\t\t11826176*2048=24220008448
 30h(5000):\t\t11564032*2048=23683137536
 30h(1000):\t\t12088320*2048=24756879360
 31h(800):\t\t12219392*2048=25025314816
READ TRACK INFORMATION[#1]:
 Track State:           blank
 Track Start Address:   0*2KB
 Free Blocks:           0*2KB
 Track Size:            0*2KB
"""

FORMATTED_BD_RE = UNFORMATTED_BD_RE.replace(
    "unformatted:\t\t12219392*2048=25025314816", "formatted:\t\t11826176*2048=24220008448"
).replace("Track Size:            0", "Track Size:            11826176")
BLANK_BD_R = UNFORMATTED_BD_RE.replace("43h, BD-RE", "41h, BD-R SRM")
DEVICE = "/dev/test-burner"
READ = call(["dvd+rw-mediainfo", DEVICE], capture=True, check=False)
FORMAT = call(["dvd+rw-format", DEVICE], passthrough=True, check=False)
PROMPT = "This BD-RE is unformatted. Format it now? (Y/n): "


def reading(output=UNFORMATTED_BD_RE, status=0):
    warning = (
        ":-[ READ BD SPARE INFORMATION failed with SK=5h/INVALID FIELD IN CDB]: "
        "Input/output error\n"
    )
    return subprocess.CompletedProcess([], status, output, warning)


class DiscCapacityTests(unittest.TestCase):
    def setUp(self):
        self.tool = self.enterContext(patch("bd_archive.tools.mediainfo.run"))
        self.answer = self.enterContext(
            patch("bd_archive.ui.prompts.styled_input", return_value="")
        )
        self.deps = self.enterContext(patch("bd_archive.archive.disc.check_deps"))
        self.output = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.errors = self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def format_results(self, answer="", *, status=0, after=FORMATTED_BD_RE, read_status=0):
        self.tool.reset_mock()
        self.answer.reset_mock()
        self.answer.return_value = answer
        self.tool.side_effect = [
            reading(),
            reading(),
            subprocess.CompletedProcess([], status),
            reading(after, read_status),
        ]

    def test_capacity_detection_is_read_only(self):
        self.tool.return_value = reading()
        self.assertIsNone(detect_disc_capacity(DEVICE))
        self.answer.assert_not_called()
        self.assertEqual(self.tool.call_args_list, [READ])

    def test_yes_rechecks_then_formats_and_reads_the_new_capacity(self):
        self.format_results("yes")
        self.assertEqual(prepare_disc_capacity(DEVICE), 24_220_008_448)
        self.answer.assert_called_once_with(PROMPT)
        self.deps.assert_called_once_with("dvd+rw-format")
        self.assertEqual(self.tool.call_args_list, [READ, READ, FORMAT, READ])

    def test_other_media_never_prompt_or_format(self):
        for output, capacity in (
            (BLANK_BD_R, None),
            (
                BLANK_BD_R.replace("Free Blocks:           0", "Free Blocks:           12219392"),
                25_025_314_816,
            ),
            (FORMATTED_BD_RE, 24_220_008_448),
            (UNFORMATTED_BD_RE.replace("unformatted:", "formatted:"), None),
            (UNFORMATTED_BD_RE.replace("blank", "complete"), None),
        ):
            with self.subTest(capacity=capacity):
                self.tool.reset_mock()
                self.tool.return_value = reading(output)
                self.assertEqual(prepare_disc_capacity(DEVICE), capacity)
                self.assertEqual(self.tool.call_args_list, [READ])
        self.answer.assert_not_called()
        self.deps.assert_not_called()

    def test_disc_replaced_while_answering_is_never_formatted(self):
        for replacement in (BLANK_BD_R, FORMATTED_BD_RE, ""):
            with self.subTest(replacement=replacement):
                self.tool.reset_mock()
                self.tool.side_effect = [reading(), reading(replacement)]
                with self.assertRaisesRegex(ValueError, "Formatting cancelled"):
                    prepare_disc_capacity(DEVICE)
                self.assertEqual(self.tool.call_args_list, [READ, READ])

    def test_format_failure_stops_with_tool_exit_code(self):
        self.format_results(status=7)
        with self.assertRaises(SystemExit) as error:
            prepare_disc_capacity(DEVICE)
        self.assertEqual(error.exception.code, 7)
        self.assertIn("dvd+rw-format failed on /dev/test-burner (exit 7)", self.errors.getvalue())
        self.assertEqual(self.tool.call_args_list, [READ, READ, FORMAT])

    def test_failed_read_after_format_propagates_exit_code(self):
        self.format_results(read_status=9)
        with self.assertRaises(SystemExit) as error:
            prepare_disc_capacity(DEVICE)
        self.assertEqual(error.exception.code, 9)
        self.assertIn(
            "dvd+rw-mediainfo failed on /dev/test-burner (exit 9)", self.errors.getvalue()
        )

    def test_no_capacity_after_format_stops_without_a_second_attempt(self):
        for output in (UNFORMATTED_BD_RE, ""):
            with self.subTest(output=output):
                self.format_results(after=output)
                with self.assertRaisesRegex(ValueError, "No writable capacity"):
                    prepare_disc_capacity(DEVICE)
                self.assertEqual(self.tool.call_args_list, [READ, READ, FORMAT, READ])

    def create(self, mode, root, *options):
        source = root / "source"
        source.mkdir(exist_ok=True)
        (source / "file").write_bytes(b"payload")
        output = root / mode
        args = build_parser().parse_args(
            [
                "create",
                "-m",
                mode,
                "-y",
                "-s",
                str(source),
                "-n",
                "Test",
                "-o",
                str(output),
                "-r",
                "0",
                "-c",
                "none",
                *options,
            ]
        )

        def write_slice(base, *args, **kwargs):
            Path(f"{base}.0001.dar").write_bytes(b"slice")

        def write_catalog(base):
            Path(f"{base}-catalog.0001.dar").write_bytes(b"catalog")

        module = "bd_archive.commands.create_raw" if mode == "raw" else "bd_archive.commands.create"
        with (
            patch(f"{module}.check_deps"),
            patch(f"{module}.software_info", return_value=""),
            patch(f"{module}.resolve_device", return_value=DEVICE),
            patch("bd_archive.tools.mkisofs.estimate_size", return_value=65536),
            patch("bd_archive.tools.dar.create_sliced", side_effect=write_slice),
            patch("bd_archive.tools.dar.isolate_catalog", side_effect=write_catalog),
        ):
            cmd_create(args)
        return next(output.rglob("manifest.json")).parent

    def test_create_yes_still_asks_and_enter_continues_in_both_modes(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for mode in ("raw", "dar"):
            with self.subTest(mode=mode):
                self.format_results("no")
                with self.assertRaises(SystemExit) as cancel:
                    self.create(mode, root)
                self.assertEqual(cancel.exception.code, 0)
                self.assertFalse((root / mode).exists())
                self.assertEqual(self.tool.call_args_list, [READ])
                self.answer.assert_called_once_with(PROMPT)

                self.format_results()
                project = self.create(mode, root)
                self.assertTrue((project / "manifest.json").is_file())
                self.assertEqual(self.tool.call_args_list, [READ, READ, FORMAT, READ])
                self.answer.assert_called_once_with(PROMPT)

    def test_burn_only_continues_after_confirmation_even_with_skip_fit_check(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        project = self.create("raw", root, "-b", "10000000")
        self.tool.assert_not_called()
        self.answer.assert_not_called()
        for options, answer in (([], "y"), (["--skip-fit-check"], ""), (["--skip-fit-check"], "n")):
            args = build_parser().parse_args(["burn", "-i", str(project), "--no-verify", *options])
            self.format_results(answer)
            with (
                self.subTest(options=options, answer=answer),
                patch("bd_archive.commands.burn.check_deps"),
                patch("bd_archive.commands.burn.prompt_disc"),
                patch("bd_archive.commands.burn.resolve_device", return_value=DEVICE),
                patch("bd_archive.tools.mkisofs.estimate_size", return_value=65536),
                patch("bd_archive.commands.burn.DiscIO") as drive,
            ):
                drive.return_value.device = DEVICE
                if answer == "n":
                    with self.assertRaises(SystemExit) as cancel:
                        cmd_burn(args)
                    self.assertEqual(cancel.exception.code, 0)
                    self.assertIn("Cancelled by user", self.output.getvalue())
                    drive.return_value.burn_folder.assert_not_called()
                    self.assertEqual(self.tool.call_args_list, [READ])
                else:
                    cmd_burn(args)
                    drive.return_value.burn_folder.assert_called_once()
                    self.assertEqual(self.tool.call_args_list, [READ, READ, FORMAT, READ])
                self.answer.assert_called_once_with(PROMPT)
