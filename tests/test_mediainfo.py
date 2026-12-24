import subprocess
import unittest
from unittest.mock import patch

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


class DiscCapacityTests(unittest.TestCase):
    def detect(self, output):
        warning = (
            ":-[ READ BD SPARE INFORMATION failed with SK=5h/INVALID FIELD IN CDB]: "
            "Input/output error\n"
        )
        result = subprocess.CompletedProcess([], 0, output, warning)
        with patch("bd_archive.tools.mediainfo.run", return_value=result):
            return detect_disc_capacity("/dev/sr7")

    def test_unformatted_bd_re_names_the_selected_drive(self):
        with self.assertRaises(ValueError) as error:
            self.detect(UNFORMATTED_BD_RE)
        self.assertEqual(
            str(error.exception),
            "This BD-RE is unformatted. Format it once with dvd+rw-format /dev/sr7",
        )

    def test_blank_bd_r_in_bd_re_drive(self):
        output = UNFORMATTED_BD_RE.replace("43h, BD-RE", "41h, BD-R SRM")
        self.assertIsNone(self.detect(output))
        output = output.replace("Free Blocks:           0", "Free Blocks:           12219392")
        self.assertEqual(self.detect(output), 25025314816)

    def test_formatted_bd_re_uses_track_size(self):
        output = UNFORMATTED_BD_RE.replace("unformatted:", "formatted:")
        self.assertIsNone(self.detect(output))
        output = output.replace("Track Size:            0", "Track Size:            11826176")
        self.assertEqual(self.detect(output), 24220008448)
