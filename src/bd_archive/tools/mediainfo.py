import re
from dataclasses import dataclass

from bd_archive.shell.runner import run


@dataclass(frozen=True)
class DiscInfo:
    capacity: int | None
    unformatted_bd_re: bool
    returncode: int


def read_disc_info(device: str) -> DiscInfo:
    """Read writable optical capacity from dvd+rw-mediainfo.

    Two relevant fields:
      - `Free Blocks`: writable remainder. For write-once media (BD-R,
        DVD-R) this is the per-burn capacity in the disc's *current*
        format state. On a blank, unformatted BD-R this is the full
        nominal capacity (e.g. 12219392 blocks ≈ 25.03 GB on SL).
      - `Track Size`: full track extent. Used as fallback when Free
        Blocks reads 0 (rewritable formatted media — DVD+RW, BD-RE).

    No format-descriptor walk: we burn with `-use-the-force-luke=spare=none`
    (see `tools.growisofs.burn`), which keeps blank BD-R unformatted —
    no Outer Spare Area reservation, no defect management. The drive
    then accepts writes up to Free Blocks. If `spare=none` were
    removed, the drive would format with default OSA (~256 MiB on a
    25 GB SL BD-R) and Free Blocks would over-report by that amount;
    in that case capacity would have to come from the MMC-6 32h
    format-type descriptor in `READ FORMAT CAPACITIES` instead.

    Never infer the medium from the drive model: a blank BD-R in a
    BD-RE drive can also have an "unformatted" capacity descriptor.
    """
    r = run(["dvd+rw-mediainfo", device], capture=True, check=False)
    if r.returncode != 0:
        return DiscInfo(None, False, r.returncode)

    if (
        re.search(r"^[ \t]*Mounted Media:[ \t]+43h,[ \t]+BD-RE[ \t]*$", r.stdout, re.MULTILINE)
        and re.search(r"^[ \t]*Disc status:[ \t]+blank[ \t]*$", r.stdout, re.MULTILINE)
        and re.search(r"^[ \t]*unformatted:", r.stdout, re.MULTILINE)
    ):
        return DiscInfo(None, True, 0)

    free_match = re.search(r"Free Blocks:\s+(\d+)\*2KB", r.stdout)
    track_match = re.search(r"Track Size:\s+(\d+)\*2KB", r.stdout)
    free_bytes = int(free_match.group(1)) * 2048 if free_match else 0
    track_bytes = int(track_match.group(1)) * 2048 if track_match else 0

    return DiscInfo(free_bytes or track_bytes or None, False, 0)


def detect_disc_capacity(device: str) -> int | None:
    """Read capacity without prompting or writing. Return None if unknown."""
    try:
        return read_disc_info(device).capacity
    except FileNotFoundError:
        return None


def format_bd_re(device: str) -> int:
    """Let dvd+rw-format display its live progress on the terminal."""
    return run(["dvd+rw-format", device], passthrough=True, check=False).returncode
