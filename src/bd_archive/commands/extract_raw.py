"""Copy the original files of raw discs, with automatic PAR2 repair."""

import errno
import hashlib
import os
import re
import shutil
import stat
import sys
import tempfile
from collections.abc import Collection
from pathlib import Path

from bd_archive.archive.checksums import _hash_file_sha512, read_manifest
from bd_archive.archive.disc_reader import DiscReader
from bd_archive.archive.par2_check import Par2Report, check_par2, recovery_files
from bd_archive.archive.raw import RawDisc
from bd_archive.shell.deps import check_deps
from bd_archive.shell.format import count_text, human_bytes
from bd_archive.tools import par2
from bd_archive.tools.par2 import VerifyResult
from bd_archive.ui.logger import log
from bd_archive.ui.par2_progress import FileScanProgress, Par2RepairProgress


def extract_raw(disc: RawDisc, output: Path, number: int = 1) -> bool:
    """Copy one raw disc to output and repair it if needed; True if all files are intact.

    Raises ValueError before anything is copied if a file already exists in the
    output or the free space is too small.
    """
    log.section(f"Copy raw disc {number}")
    output = Path(os.path.abspath(output))  # all messages name full paths
    folders: dict[str, Path] = {}
    files: dict[str, Path] = {}
    size = 0
    lost = set()  # directory entries that cannot be read
    for path in disc.payload():
        name = path.relative_to(disc.root).as_posix()
        try:
            info = path.stat()
        except OSError as exc:
            if exc.errno != errno.EIO:
                raise
            lost.add(name)
            continue
        if stat.S_ISDIR(info.st_mode):
            folders[name] = path
        else:
            files[name] = path
            size += info.st_size
    try:
        records = read_manifest(disc.checksums, disc.root)
    except (OSError, ValueError) as exc:
        log.warn(f"SHA-512 checksums cannot be used: {exc}")
        records = {}
    digests = {path.relative_to(disc.root).as_posix(): sha for path, sha in records.items()}
    # A repair also creates files that are missing on the disc.
    damaged = digests.keys() - files.keys()
    damaged |= {name for name in lost if not any(d.startswith(f"{name}/") for d in digests)}

    _check_output(output, folders.keys(), files.keys() | damaged)
    _check_space(output, size)
    log.info(f"Copying & Checking {count_text(len(files), 'file')} ({human_bytes(size)})")

    created = [name for name in folders if not (output / name).exists()]
    for name in created:
        (output / name).mkdir(parents=True)
    for name in sorted(damaged):
        log.warn(f"{output / name} - missing")
    damaged |= _copy(files, output, digests, size, "Copying & Checking", output)
    unchecked = files.keys() - digests.keys() - damaged
    if digests:
        checked = len(files.keys() | damaged) - len(unchecked)
        report = log.warn if damaged else log.ok
        report(
            f"{count_text(checked, 'file')} checked: "
            f"{checked - len(damaged)} ok, {len(damaged)} damaged"
        )
    repaired: set[str] = set()
    if damaged:
        log.section("Checking the recovery data")
        damaged, repaired = _repair(disc, output, files.keys(), damaged, digests)
    # Creating files changes the time of their folder, so folders come last.
    for name in reversed(created):
        _copy_mtime(folders[name], output / name)

    log.section("Result")
    if unchecked and digests:
        log.warn(f"{count_text(len(unchecked), 'file')} without a checksum copied unchecked")
    if repaired:
        log.ok(f"{count_text(len(repaired), 'file')} repaired")
    if damaged:
        for name in sorted(damaged):
            _error(f"Still damaged: {output / name}")
        _error(f"Copied with damaged files to {output}")
        return False
    log.ok(f"{count_text(len(files), 'file')} copied")
    log.ok(f"Copy complete: {output}")
    return True


def _error(message: str) -> None:
    # Keep the order of both streams when they are redirected to the same file.
    sys.stdout.flush()
    log.error(message)


def _check_output(output: Path, folders: Collection[str], files: Collection[str]) -> None:
    existing = [
        name
        for name in sorted([*folders, *files])
        if os.path.lexists(output / name) and not (name in folders and (output / name).is_dir())
    ]
    if existing:
        more = f" (and {len(existing) - 1} more)" if len(existing) > 1 else ""
        raise ValueError(f"Already exists in the output, nothing copied: {existing[0]}{more}")


def _check_space(output: Path, required: int) -> None:
    available = shutil.disk_usage(output).free
    if required > available:
        raise ValueError(
            f"Not enough free space in {output}: need {human_bytes(required)}, "
            f"available {human_bytes(available)}"
        )


def _copy_mtime(source: Path, target: Path) -> None:
    info = source.stat()
    os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))


def _copy(
    files: dict[str, Path],
    output: Path,
    digests: dict[str, str],
    size: int,
    action: str,
    shown: Path,
) -> set[str]:
    """Copy all files, with zeros for unreadable data; return those not proven intact.

    Messages name the files below ``shown``.
    """
    damaged = set()
    done = 0
    with FileScanProgress(action, size) as progress:
        unreadable: list[Path] = []
        reader = DiscReader(unreadable.append)
        for name, source in files.items():
            progress.reading(name)
            sha512 = hashlib.sha512()
            unreadable.clear()
            target = output / name
            with reader.open(source) as file, target.open("xb") as writer:
                try:
                    for chunk in file.chunks(0, file.size):
                        if unreadable:
                            progress.report_unreadable(shown / name)
                            unreadable.clear()
                        writer.write(chunk)
                        sha512.update(chunk)
                        done += len(chunk)
                        progress.update(done)
                except BaseException:
                    # Do not leave a partial file that looks complete.
                    target.unlink()
                    raise
                lost = bool(file.unreadable)
            _copy_mtime(source, target)
            if name in digests:
                if sha512.hexdigest() != digests[name]:
                    damaged.add(name)
                    if not lost:
                        progress.report(f"{shown / name} - damaged")
            elif lost or (not digests and file.size):
                damaged.add(name)
    return damaged


def _repair(
    disc: RawDisc,
    output: Path,
    copied: Collection[str],
    damaged: set[str],
    digests: dict[str, str],
) -> tuple[set[str], set[str]]:
    """Repair the copies with the recovery data on the disc.

    Returns the files that are still damaged and those that were repaired.
    """
    if disc.index is None:
        _error("No recovery data on this disc, repair NOT possible")
        return damaged, set()
    try:
        # Without SHA-512 checksums, only PAR2 knows whether files are missing.
        report = check_par2(disc.index, output, damaged if digests else None, name_files=False)
    except (OSError, ValueError) as exc:
        _error(f"Repair NOT possible: {exc}")
        return damaged, set()
    damaged = (damaged | report.damaged.keys()) - report.intact
    if not report.damaged:
        return damaged, set()

    blocks = sum(file.blocks for file in report.damaged.values())
    found = (
        f"{count_text(report.spots, 'damaged spot')} "
        f"(found {blocks - report.needed} of {count_text(blocks, 'block')})"
    )
    if report.result == VerifyResult.BROKEN:
        _error(f"{found}, repair NOT possible")
        _print_blocks(report)
        return damaged, set()
    log.warn(f"{found}, repair possible")

    recovery = recovery_files(disc.index) if report.recovery_unreadable else []
    try:
        # par2 writes repaired files anew and keeps the damaged versions beside them.
        _check_output(output, (), report.damaged.keys() - set(copied) - digests.keys())
        _check_space(
            output,
            sum(file.size for file in report.damaged.values())
            + sum(path.stat().st_size for path in recovery),
        )
    except ValueError as exc:
        _print_blocks(report)
        _error(f"Repair skipped, the copy is kept: {exc}")
        return damaged, set()
    try:
        check_deps("par2")
    except SystemExit:
        _print_blocks(report)
        return damaged, set()
    with tempfile.TemporaryDirectory(dir=output, prefix=".bd-archive-recovery-") as temporary:
        index = disc.index
        if recovery:
            # par2 stops at the first read error, so give it copies with gaps.
            log.info("Copying the readable recovery data")
            index = Path(temporary) / disc.index.name
            _copy(
                {path.name: path for path in recovery},
                Path(temporary),
                {},
                sum(path.stat().st_size for path in recovery),
                "Copying",
                Path(),
            )
        print()
        repaired = _run_repair(disc, index, output, report, digests)
    return damaged - repaired, repaired


def _print_blocks(report: Par2Report) -> None:
    """Show how many blocks are intact and how many of them a repair needs."""

    def available(intact: int, total: int, noun: str) -> str:
        lost = total - intact
        damaged = f", {lost} {'is' if lost == 1 else 'are'} damaged" if lost else ""
        return f"You have {intact} out of {count_text(total, noun)} available{damaged}."

    print()
    print(available(report.data_blocks - report.needed, report.data_blocks, "data block"))
    print(available(report.available, report.recovery_blocks, "recovery block"))
    if report.result == VerifyResult.BROKEN:
        verb = "is" if report.available == 1 else "are"
        print(
            f"Not enough recovery blocks available, need {report.needed} "
            f"but only {report.available} {verb} available."
        )
    else:
        blocks = "block" if report.needed == 1 else "blocks"
        print(
            f"Need {report.needed} out of {count_text(report.available, 'recovery block')} "
            f"to repair the damaged data {blocks}."
        )


def _run_repair(
    disc: RawDisc, index: Path, output: Path, report: Par2Report, digests: dict[str, str]
) -> set[str]:
    """Run par2 and return the files that are intact afterwards."""

    def repair_starts() -> None:
        _print_blocks(report)
        log.section("Repair")
        log.info(
            f"Repairing {count_text(len(report.damaged), 'file')} "
            f"with {count_text(report.needed, 'recovery block')}:"
        )
        for name, file in report.damaged.items():
            blocks = f"{file.damaged} of {count_text(file.blocks, 'block')} damaged"
            print(f"        {output / name} ({blocks})")

    folders = {(output / name).parent for name in report.damaged}
    before = {path for folder in folders if folder.is_dir() for path in folder.iterdir()}
    progress = Par2RepairProgress(output, report.damaged.keys(), repair_starts)
    success = par2.repair(index, base_dir=output, progress=progress)
    repaired = set()
    for name in report.damaged:
        target = output / name
        # par2 renames the damaged version to <name>.1, or the next free number.
        leftovers = [
            path
            for path in (target.parent.iterdir() if target.parent.is_dir() else [])
            if path not in before and re.fullmatch(re.escape(target.name) + r"\.\d+", path.name)
        ]
        if not target.exists():
            if leftovers:
                leftovers[0].rename(target)
            continue
        if not (_hash_file_sha512(target) == digests[name] if name in digests else success):
            continue
        for leftover in leftovers:
            leftover.unlink()
        if (disc.root / name).exists():
            _copy_mtime(disc.root / name, target)
        repaired.add(name)
    return repaired
