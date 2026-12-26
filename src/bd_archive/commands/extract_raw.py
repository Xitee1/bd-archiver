"""Copy the original files of raw discs, with automatic PAR2 repair."""

import errno
import hashlib
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Collection
from pathlib import Path

from bd_archive.archive.checksums import _hash_file_sha512, read_manifest
from bd_archive.archive.disc_reader import DiscReader
from bd_archive.archive.par2_check import Par2Report, check_par2, recovery_files
from bd_archive.archive.raw import RawDisc
from bd_archive.archive.verify import log_damage
from bd_archive.shell.deps import check_deps
from bd_archive.shell.format import count_text, human_bytes
from bd_archive.tools import par2
from bd_archive.tools.par2 import VerifyResult
from bd_archive.ui.logger import log
from bd_archive.ui.par2_progress import FileScanProgress


def extract_raw(disc: RawDisc, output: Path) -> bool:
    """Copy one raw disc to output and repair it if needed; True if all files are intact.

    Raises ValueError before anything is copied if a file already exists in the
    output or the free space is too small.
    """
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
    log.info(f"Copying {count_text(len(files), 'file')} ({human_bytes(size)})")

    created = [name for name in folders if not (output / name).exists()]
    for name in created:
        (output / name).mkdir(parents=True)
    damaged |= _copy(files, output, digests, size)
    unchecked = files.keys() - digests.keys() - damaged
    repaired = 0
    if damaged:
        remaining = _repair(disc, output, files.keys(), damaged, digests)
        repaired = len(damaged - remaining)
        damaged = remaining
    # Creating files changes the time of their folder, so folders come last.
    for name in reversed(created):
        _copy_mtime(folders[name], output / name)

    if unchecked:
        log.warn(f"{count_text(len(unchecked), 'file')} without a checksum copied unchecked")
    if repaired:
        log.ok(f"{count_text(repaired, 'file')} repaired")
    for name in sorted(damaged):
        log.error(f"Still damaged: {name}")
    if not damaged:
        log.ok(f"{count_text(len(files), 'file')} copied")
    return not damaged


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


def _copy(files: dict[str, Path], output: Path, digests: dict[str, str], size: int) -> set[str]:
    """Copy all files, with zeros for unreadable data; return those not proven intact."""
    damaged = set()
    done = 0
    with FileScanProgress("Copying", size) as progress:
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
                            progress.report_unreadable(name)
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
                        progress.report(f"{name} - damaged")
            elif lost or (not digests and file.size):
                damaged.add(name)
    return damaged


def _repair(
    disc: RawDisc,
    output: Path,
    copied: Collection[str],
    damaged: set[str],
    digests: dict[str, str],
) -> set[str]:
    """Repair the copies with the recovery data on the disc; return what is still damaged."""
    if disc.index is None:
        log.error("No recovery data on this disc, repair NOT possible")
        return damaged
    log.info("Checking the recovery data")
    try:
        # Without SHA-512 checksums, only PAR2 knows whether files are missing.
        report = check_par2(disc.index, output, damaged if digests else None)
    except (OSError, ValueError) as exc:
        log.error(f"Repair NOT possible: {exc}")
        return damaged
    damaged = (damaged | report.damaged.keys()) - report.intact
    if not report.damaged:
        return damaged
    log_damage(report)
    if report.result == VerifyResult.BROKEN:
        return damaged

    recovery = recovery_files(disc.index) if report.recovery_unreadable else []
    try:
        # par2 writes repaired files anew and keeps the damaged versions beside them.
        _check_output(output, (), report.damaged.keys() - set(copied) - digests.keys())
        _check_space(
            output, sum(report.damaged.values()) + sum(path.stat().st_size for path in recovery)
        )
    except ValueError as exc:
        log.error(f"Repair skipped, the copy is kept: {exc}")
        return damaged
    check_deps("par2")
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
            )
        return damaged - _run_repair(disc, index, output, report, digests)


def _run_repair(
    disc: RawDisc, index: Path, output: Path, report: Par2Report, digests: dict[str, str]
) -> set[str]:
    """Run par2 and return the files that are intact afterwards."""
    folders = {(output / name).parent for name in report.damaged}
    before = {path for folder in folders if folder.is_dir() for path in folder.iterdir()}
    success = par2.repair(index, base_dir=output)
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
