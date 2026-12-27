# PYTHON_ARGCOMPLETE_OK
import argparse
import functools
import re
import subprocess
import sys
import textwrap

import argcomplete

from bd_archive import __version__
from bd_archive.archive.labels import parse_label
from bd_archive.archive.plan import ORDERS, grouping
from bd_archive.archive.share import parse_redundancy, parse_share
from bd_archive.archive.verify import DEFAULT_MAX_DAMAGE
from bd_archive.commands.burn import cmd_burn
from bd_archive.commands.create import cmd_create
from bd_archive.commands.extract import cmd_extract
from bd_archive.commands.verify import cmd_verify
from bd_archive.constants import MiB
from bd_archive.tools.burn_timeout import DEFAULT_WRITE_TIMEOUT, MAX_WRITE_TIMEOUT, write_timeout
from bd_archive.tools.growisofs import DEFAULT_RING_BUFFER, ring_buffer
from bd_archive.ui.logger import Logger, log


def _argtype(parse):
    """Show a type function's ValueError message in argparse's error line.

    argparse replaces a plain ValueError with a generic "invalid ... value"
    message; only ArgumentTypeError text reaches the user.
    """

    @functools.wraps(parse)
    def convert(value):
        try:
            return parse(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"invalid value {value!r}: {exc}") from exc

    return convert


def _output_dir(value: str) -> str:
    """Reject an empty path, e.g. from an unset shell variable: it would mean the current folder."""
    if not value.strip():
        raise ValueError("expected a directory; use . for the current one")
    return value


def _max_damage(value: str) -> int:
    if value.isdecimal() and (percent := int(value)) <= 100:
        return percent
    raise ValueError("expected a whole percentage between 0 and 100")


class _ListHelpFormatter(argparse.HelpFormatter):
    """Keep explicit line breaks in help text; wrap each line with a hanging indent.

    A line that starts with a term followed by two or more spaces wraps its
    continuation lines under the text after the term. Help text without line
    breaks is formatted exactly as by the default formatter.
    """

    def _split_lines(self, text, width):
        if "\n" not in text:
            return super()._split_lines(text, width)
        lines = []
        for line in text.splitlines():
            term = re.match(r"\S+\s{2,}", line)
            indent = " " * term.end() if term else ""
            lines.extend(textwrap.wrap(line, width, subsequent_indent=indent) or [""])
        return lines


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="bd-archive",
        description="Build, burn and verify Blu-ray archives with PAR2 recovery. "
        "Use raw for directly readable files or dar for multi-disc archives.",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="command", required=True, help="Available commands")

    # ── create ──────────────────────────────────────────────────────────
    cr = sub.add_parser(
        "create",
        help="Prepare disc folders or ISO images without burning",
        description="Scan a source directory, preview its size and prepare size-checked discs.",
        add_help=False,
        formatter_class=_ListHelpFormatter,
    )
    common = cr.add_argument_group("General Options")
    common.add_argument("-h", "--help", action="help", help="Show help")
    common.add_argument(
        "-s",
        "--source",
        required=True,
        help="Source directory, including subfolders. Raw mode archives whole units from it "
        "on the discs you select; the rest stays for later runs.",
    )
    common.add_argument(
        "-n",
        "--name",
        required=True,
        help="Archive name: up to 27 characters, using A-Z, a-z, 0-9, ._+-. Names the "
        "folder holding the files on the disc.",
    )
    common.add_argument(
        "--label",
        type=_argtype(parse_label),
        default=None,
        metavar="LABEL",
        help="Volume label, up to 32 characters. A number in braces counts up from disc to "
        "disc: 'BD_{0123}' gives BD_0123, BD_0124, ... (default: raw uses NAME, dar uses "
        "NAME_G<generation>_<disc>)",
    )
    common.add_argument(
        "--description", default="", help="Optional archive description included in the README"
    )
    common.add_argument(
        "-o",
        "--output",
        type=_argtype(_output_dir),
        required=True,
        help="Output directory; each run saves its discs in a new folder discs_<date>_<time>",
    )
    common.add_argument(
        "--iso", action="store_true", help="Write ISO images instead of disc folders"
    )
    common.add_argument(
        "-m",
        "--mode",
        choices=["raw", "dar"],
        default="raw",
        help="Archive format (default: raw; see mode sections below)",
    )
    common.add_argument(
        "-w",
        "--workdir",
        default=None,
        help="Temporary build files (default: <output>/.bd-archive-work/). "
        "Use a tmpfs path for RAM storage.",
    )
    common.add_argument(
        "-r",
        "--redundancy",
        type=_argtype(parse_redundancy),
        default=None,
        metavar="PERCENT|SIZE|none",
        help="PAR2 recovery data per disc: a percentage of the data (5) or a fixed size "
        "(500M, 2G); 0 or none skips PAR2 (default: 5)",
    )
    common.add_argument(
        "--fill-recovery",
        action="store_true",
        help="Also fill each disc's remaining free space with PAR2 recovery data; skipped "
        "on a disc where it would add less than 0.5%% of its data. Combine with -r 0 to "
        "use only the free space; not allowed with -r none.",
    )
    common.add_argument(
        "-D",
        "--device",
        default=None,
        help="Drive for capacity detection, e.g. /dev/sr0 (default: auto-detect)",
    )
    common.add_argument(
        "-b",
        "--bytes",
        type=int,
        default=None,
        help="Override disc capacity in bytes; allows building without a drive",
    )
    common.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Skip the confirmation before creation. Raw mode still asks which plan and discs "
        "to create if there is a choice, and never removes archived units from the source.",
    )

    raw_options = cr.add_argument_group(
        "Mode: raw",
        "Original files and PAR2 on each disc, without compression. Plans whole units across "
        "discs, builds the discs you select (default: the first) from links or verified "
        "copies, and finally offers to remove the archived units from the source "
        "(default: no). The following options require -m raw.",
    )
    raw_options.add_argument(
        "--group-by",
        type=_argtype(grouping),
        default=argparse.SUPPRESS,
        metavar="depth:N|depth:inf",
        help="What stays together on one disc (default: depth:1). A unit is never split "
        "across discs; relative paths are preserved.\n"
        "depth:1    each direct subfolder of the source is one unit; files directly in "
        "the source are one unit each\n"
        "depth:2    each folder two levels below the source is one unit; files above "
        "that level are one unit each\n"
        "depth:inf  unlimited depth: each single file is one unit; folders are not "
        "kept together",
    )
    raw_options.add_argument(
        "--order-by",
        choices=ORDERS,
        default=argparse.SUPPRESS,
        metavar="name|mtime|content-date",
        help="Order in which units fill the discs (default: name). Folders take the "
        "size-weighted median date of their files: a file holding more than half of "
        "the folder's bytes decides alone.\n"
        "name          by relative path, sorted case-sensitively\n"
        "mtime         by file modification time, oldest first\n"
        "content-date  by recording/release date from file metadata, read with "
        "ExifTool; files without one use their modification time",
    )
    raw_options.add_argument(
        "--max-free",
        type=_argtype(parse_share),
        default=None,
        metavar="PERCENT|SIZE",
        help="Allow deferring the last units in fill order: maximum unused data budget on "
        "every disc of a plan, e.g. 5 (percent), 500M (MB), 2G (GB). Omit to include "
        "everything.",
    )
    raw_options.add_argument(
        "--attach",
        action="append",
        default=None,
        metavar="PATH",
        help="Add this file or folder to the disc root, e.g. an info file. It is never "
        "removed from its location and must be outside the source. Repeatable.",
    )
    raw_options.add_argument(
        "--show-all-discs",
        action="store_true",
        help="List every disc of each plan with its units, sizes, dates, free space and "
        "recovery data before asking which plan to use.",
    )
    dar_options = cr.add_argument_group(
        "Mode: dar",
        "Compressed archives across one or more discs, restored with extract. "
        "The following options require -m dar.",
    )
    dar_options.add_argument(
        "-c",
        "--compression",
        default=None,
        choices=["zstd", "lzma", "lz4", "gzip", "bzip2", "none"],
        help="Compression algorithm (default: zstd). Use none for uncompressed archives.",
    )
    dar_options.add_argument(
        "-l",
        "--level",
        help="Integer level: zstd 1-22, other algorithms 1-9 (DAR default: 9). "
        "Higher levels favor size over speed; e.g. -c zstd -l 3. Ignored with -c none.",
    )
    dar_options.add_argument(
        "--base",
        default=None,
        help="Previous *-catalog.0001.dar for an incremental backup of new/changed files. "
        "Keep the same archive name (-n).",
    )
    dar_options.add_argument(
        "--pack-with",
        default=None,
        metavar="ISO_OR_DIR",
        help="Pack a previous unburned ISO or disc folder into disc 1. "
        "Do not burn the original separately afterwards.",
    )
    dar_options.add_argument(
        "--min-last-disc-fill",
        type=int,
        default=0,
        metavar="PERCENT",
        help="Minimum last-disc fill, 0-100%% (default: 0/off). "
        "Defer newest files; with --base, only files absent from that catalog. "
        "Deferred files need a later archive.",
    )
    ratio_group = dar_options.add_mutually_exclusive_group()
    ratio_group.add_argument(
        "--ratio",
        type=float,
        default=None,
        help="Estimated output/input ratio for the disc-count preview only "
        "(default: 1.0; 0.5 = half size). Alternative to --sample.",
    )
    ratio_group.add_argument(
        "--sample",
        default=None,
        help="Compress this sample directory using -c/-l to estimate disc count. "
        "Alternative to --ratio.",
    )

    # ── burn ────────────────────────────────────────────────────────────
    bu = sub.add_parser(
        "burn",
        help="Burn and verify prepared discs (resumable)",
        description="Burn folders or images from create in order and verify each disc afterwards.",
    )
    bu.add_argument(
        "-i",
        "--input",
        required=True,
        help="Folder of one create run: discs_<date>_<time>",
    )
    bu.add_argument(
        "--label",
        type=_argtype(parse_label),
        default=None,
        metavar="LABEL",
        help="Volume label for this run only, e.g. for a copy; the prepared discs keep theirs. "
        "A number in braces, as in 'Copy_{1}', belongs to disc 1 of the set, also with "
        "--start. Not possible for ISO images.",
    )
    bu.add_argument(
        "-D",
        "--device",
        default=None,
        help="Burner device, e.g. /dev/sr0 (default: auto-detect)",
    )
    bu.add_argument(
        "-S",
        "--speed",
        help="BD speed multiplier, e.g. 4 for 4x (default: drive/media maximum)",
    )
    bu.add_argument(
        "--write-timeout",
        type=_argtype(write_timeout),
        metavar="SECONDS",
        default=DEFAULT_WRITE_TIMEOUT,
        help=(
            f"Minimum timeout per drive write command, 1–{MAX_WRITE_TIMEOUT} seconds "
            f"(default: {DEFAULT_WRITE_TIMEOUT})"
        ),
    )
    bu.add_argument(
        "--buffer",
        type=_argtype(ring_buffer),
        metavar="SIZE",
        default=DEFAULT_RING_BUFFER,
        help=(
            "Ring buffer between the source and the drive: MiB, or a size with an M/G "
            "suffix, 1M–64G, rounded up to a power of two "
            f"(default: {DEFAULT_RING_BUFFER // MiB}M). The slower or less reliable the "
            "source storage, such as a NAS with hard disks, the higher it should be, "
            "e.g. 1G: the buffer keeps the drive fed while reading the source pauses, "
            "and a drive that runs dry can ruin the disc."
        ),
    )
    bu.add_argument(
        "--start", type=int, default=1, help="Resume at disc N, counting from 1 (default: 1)"
    )
    bu.add_argument("--no-verify", action="store_true", help="Skip post-burn verification")
    bu.add_argument(
        "--max-damage",
        type=_argtype(_max_damage),
        metavar="PERCENT",
        default=DEFAULT_MAX_DAMAGE,
        help="Keep a disc without asking if repairable damage uses at most this percentage "
        "of each PAR2 set's recovery blocks, including lost blocks "
        "(0-100, default: %(default)s). Use 0 to ask about any repairable damage.",
    )
    bu.add_argument(
        "--no-close-tray",
        action="store_true",
        help=(
            "Do not close the burner's tray after burning, so the disc can be moved to "
            "another drive for verification. The burned disc is detected by its volume "
            "label in any drive"
        ),
    )
    bu.add_argument(
        "--skip-fit-check",
        action="store_true",
        help="Skip size checks. An unformatted BD-RE still prompts for formatting.",
    )
    bu.add_argument(
        "--accept-folder-changes",
        action="store_true",
        help=(
            "Burn disc folders with their current contents, even if files were added, "
            "changed or removed after creation. Added files are not covered by the disc's "
            "checksums or recovery data. Each disc's contents must remain unchanged from "
            "its insertion prompt until its burn finishes"
        ),
    )

    # ── verify ──────────────────────────────────────────────────────────
    ve = sub.add_parser(
        "verify",
        help="Check a disc, directory or ISO with PAR2 or SHA-512",
        description="Check raw or DAR data without modifying it, reading past unreadable areas. "
        "Uses SHA-512 checksums when PAR2 is absent. "
        "A disc can fail verification even if its files can be repaired. "
        "Exit codes: 0 = intact or within the limit, 1 = failed but repairable above the limit, "
        "2 = broken.",
    )
    ve.add_argument(
        "target",
        nargs="?",
        default=None,
        help="Mounted disc/directory, device (e.g. /dev/sr0) or .iso file. "
        "Omit to use the auto-detected drive.",
    )
    ve.add_argument(
        "--max-damage",
        type=_argtype(_max_damage),
        metavar="PERCENT",
        help="Pass if repairable damage uses at most this percentage of each PAR2 set's "
        "recovery blocks, including lost blocks (0-100). Use 0 to require an intact disc. "
        f"Default: {DEFAULT_MAX_DAMAGE} for drives, 0 for folders and ISO files because "
        "they can still be replaced before burning.",
    )

    # ── extract ─────────────────────────────────────────────────────────
    ex = sub.add_parser(
        "extract",
        help="Restore DAR archives or copy raw discs, with PAR2 repair",
        description="Restore all collected generations of a DAR archive, or copy the original "
        "files of raw discs. The disc type is detected automatically. Damaged data is repaired "
        "with PAR2; damage that cannot be repaired returns exit code 1.",
    )
    ex.add_argument(
        "-o",
        "--output",
        type=_argtype(_output_dir),
        required=True,
        help="Restore directory. DAR: empty or a previous restore of this archive. "
        "Raw: may hold other files, which are never overwritten",
    )
    ex_source = ex.add_mutually_exclusive_group()
    ex_source.add_argument(
        "-D",
        "--device",
        default=None,
        help="Source drive, e.g. /dev/sr0 (default: auto-detect); alternative to --iso",
    )
    ex_source.add_argument(
        "-i",
        "--input",
        "--iso",
        dest="iso",
        nargs="+",
        default=None,
        metavar="PATH",
        help="Disc folders, ISO files or the discs_... folders of create runs. "
        "Reads discs in sorted order; alternative to --device (--iso is a legacy alias).",
    )
    ex.add_argument(
        "-w",
        "--workdir",
        default=None,
        help="DAR only: temporary slice storage (default: <output>/.bd-archive-work/). "
        "Use a tmpfs path to keep slices in RAM.",
    )
    ex.add_argument(
        "--catalog",
        nargs="+",
        default=None,
        metavar="FILE",
        help="Isolated catalog file(s) of the archive, e.g. the "
        "<name>-gen<N>-catalog.0001.dar that create persists in its "
        "output directory. One file per generation. Needed if no supplied disc "
        "has a usable catalog: disc 1 carries one, and so does the last disc of "
        "newer archives. A catalog created with dar 2.9.0 or later also replaces "
        "disc 1 and the last disc.",
    )

    return p


def _dispatch(args):
    match args.command:
        case "create":
            cmd_create(args)
        case "burn":
            cmd_burn(args)
        case "verify":
            cmd_verify(args)
        case "extract":
            cmd_extract(args)


def main():
    print(f"\n{Logger._c('bold')}bd-archive{Logger._c('reset')} v{__version__}\n")

    parser = build_parser()
    argcomplete.autocomplete(parser)
    args = parser.parse_args()

    try:
        _dispatch(args)
    except KeyboardInterrupt:
        # Newline so the cancel message starts on a fresh line even when
        # ^C was caught mid-progress-bar (which uses \r without \n).
        print()
        log.warn("Cancelled by user (Ctrl+C)")
        sys.exit(130)
    except EOFError:
        # Ctrl+D at a prompt — treat the same as Ctrl+C.
        print()
        log.warn("Cancelled by user (EOF)")
        sys.exit(130)
    except subprocess.CalledProcessError as e:
        # A child tool exited non-zero. Show the bare command name +
        # exit code instead of a full traceback; the tool's own output
        # has already streamed to the terminal via shell.runner.
        tool = e.cmd[0] if e.cmd else "command"
        log.error(f"{tool} failed (exit {e.returncode})")
        sys.exit(1)
    except FileNotFoundError as e:
        log.error(str(e))
        sys.exit(1)
    except PermissionError as e:
        log.error(f"Permission denied: {e}")
        sys.exit(1)
    except ValueError as e:
        log.error(str(e))
        sys.exit(1)
