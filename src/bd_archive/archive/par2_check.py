"""Check files against the block checksums in their PAR2 files, reading past damage.

``par2 verify`` drops a whole file at its first read error and then counts all of
its blocks as missing. This check counts exactly the blocks that contain damage.
Packet layout: "Parity Volume Set Specification 2.0".
"""

import errno
import hashlib
import os
import struct
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from bd_archive.archive.disc_reader import DiscFile, DiscReader
from bd_archive.constants import PAR2_RECOVERY_RE, MiB
from bd_archive.tools.par2 import VerifyResult
from bd_archive.ui.par2_progress import FileScanProgress

_MAGIC = b"PAR2\0PKT"
_HEADER = struct.Struct("<8sQ16s16s16s")  # magic, length, MD5, set ID, type
_HASHED_FROM = 32  # the packet MD5 covers everything from the set ID on
_MAIN = b"PAR 2.0\0Main\0\0\0\0"
_DESCRIPTION = b"PAR 2.0\0FileDesc"
_CHECKSUMS = b"PAR 2.0\0IFSC\0\0\0\0"
_RECOVERY = b"PAR 2.0\0RecvSlic"
# Far above the largest possible non-recovery packet (32768 blocks).
_MAX_CRITICAL_PACKET = 4 * MiB
_ZEROS = bytes(MiB)


@dataclass(frozen=True)
class _SourceFile:
    name: str
    size: int
    block_size: int
    md5: bytes  # of the whole file
    block_md5s: list[bytes]  # the last block is padded with zeros


@dataclass(frozen=True)
class DamagedFile:
    size: int  # when intact
    damaged: int  # blocks
    blocks: int


@dataclass
class Par2Report:
    needed: int = 0  # damaged data blocks, each rebuilt by one recovery block
    available: int = 0  # intact recovery blocks
    data_blocks: int = 0  # of all protected files, also of those not checked
    recovery_blocks: int = 0  # written to the disc, intact or not
    spots: int = 0  # separate damaged places in data and recovery files
    unreadable_bytes: int = 0
    recovery_unreadable: bool = False  # par2 cannot read past errors in its own files
    damaged: dict[str, DamagedFile] = field(default_factory=dict)
    intact: set[str] = field(default_factory=set)

    @property
    def result(self) -> VerifyResult:
        if not self.spots:
            return VerifyResult.OK
        return VerifyResult.REPAIRABLE if self.needed <= self.available else VerifyResult.BROKEN


def recovery_files(index: Path) -> list[Path]:
    """The index and its recovery volumes."""
    return [index] + sorted(
        path
        for path in index.parent.iterdir()
        if path.name.startswith(f"{index.stem}.") and PAR2_RECOVERY_RE.search(path.name)
    )


def check_par2(
    index: Path, base_dir: Path, files: set[str] | None = None, *, name_files: bool = True
) -> Par2Report:
    """Check the files protected by a PAR2 index, or only the named ones.

    File names are relative to base_dir. Every file is read once. Damaged files are
    named while scanning, unless the caller does that itself. Raises ValueError
    if the index data needed to check the files is itself lost.
    """
    report = Par2Report()
    sources = _load_recovery_set(index, report)
    report.data_blocks = sum(len(source.block_md5s) for source in sources)
    if files is not None:
        sources = [source for source in sources if source.name in files]
    with FileScanProgress("Scanning", sum(source.size for source in sources)) as progress:
        reader = DiscReader(
            (lambda path: progress.report_unreadable(path.relative_to(base_dir)))
            if name_files
            else None
        )
        for source in sources:
            problem = _check_source(source, base_dir, reader, report, progress)
            if problem and name_files:
                progress.report(problem)
    return report


def _load_recovery_set(index: Path, report: Par2Report) -> list[_SourceFile]:
    """Read all PAR2 files, count their intact recovery blocks and list the protected files."""
    set_id = None
    block_size = 0
    file_ids: list[bytes] = []
    descriptions: dict[bytes, bytes] = {}
    checksums: dict[bytes, bytes] = {}
    exponents: set[bytes] = set()

    paths = recovery_files(index)
    with FileScanProgress("Loading", sum(path.stat().st_size for path in paths)) as progress:
        reader = DiscReader(lambda path: progress.report_unreadable(path.name))
        for path in paths:
            progress.reading(path.name)
            with reader.open(path) as file:
                intact_until = 0
                silent = 0
                for start, end, packet_set, kind, body in _packets(file, progress):
                    # Anything between two intact packets is damage.
                    if start > intact_until and not file.is_unreadable(intact_until, start):
                        silent += 1
                    intact_until = end
                    set_id = set_id or packet_set
                    if packet_set != set_id:
                        continue
                    if kind == _MAIN:
                        block_size, recoverable = struct.unpack_from("<QI", body)
                        file_ids = [body[12 + 16 * i : 28 + 16 * i] for i in range(recoverable)]
                    elif kind == _DESCRIPTION:
                        descriptions[body[:16]] = body
                    elif kind == _CHECKSUMS:
                        checksums[body[:16]] = body
                    elif kind == _RECOVERY:
                        exponents.add(body)
                if file.size > intact_until and not file.is_unreadable(intact_until, file.size):
                    silent += 1
                if silent:
                    progress.report(f"{path.name} - damaged")
                report.spots += silent + len(file.unreadable)
                report.unreadable_bytes += file.unreadable_bytes
                report.recovery_unreadable |= bool(file.unreadable)
    report.available = len(exponents)
    volumes = [PAR2_RECOVERY_RE.search(path.name) for path in paths]
    report.recovery_blocks = max(
        report.available, sum(int(volume[1]) for volume in volumes if volume)
    )

    if not block_size or any(i not in descriptions or i not in checksums for i in file_ids):
        raise ValueError(f"PAR2 file is incomplete: {index}")
    sources = []
    for file_id in file_ids:
        md5, _, size = struct.unpack_from("<16s16sQ", descriptions[file_id], 16)
        name = os.fsdecode(descriptions[file_id][56:].rstrip(b"\0"))
        if Path(name).is_absolute() or ".." in Path(name).parts:
            raise ValueError(f"PAR2 path escapes its base directory: {name!r}")
        body = checksums[file_id]
        block_md5s = [body[i : i + 16] for i in range(16, len(body), 20)]
        if len(block_md5s) != (size + block_size - 1) // block_size:
            raise ValueError(f"PAR2 file is incomplete: {index}")
        sources.append(_SourceFile(name, size, block_size, md5, block_md5s))
    # Discs are written in name order, PAR2 lists files by ID.
    return sorted(sources, key=lambda source: source.name)


def _packets(
    file: DiscFile, progress: FileScanProgress
) -> Iterator[tuple[int, int, bytes, bytes, bytes]]:
    """Yield (start, end, set ID, type, body) of every intact packet.

    The body of a recovery packet is only its exponent, not the recovery data.
    """
    base = progress.done
    offset = 0
    while offset + _HEADER.size <= file.size:
        header = b"".join(file.chunks(offset, offset + _HEADER.size))
        magic, length, digest, set_id, kind = _HEADER.unpack(header)
        end = offset + length
        if (
            magic == _MAGIC
            and length >= _HEADER.size
            and end <= file.size
            and (kind == _RECOVERY or length <= _MAX_CRITICAL_PACKET)
        ):
            md5 = hashlib.md5(header[_HASHED_FROM:])
            body = bytearray()
            position = offset + _HEADER.size
            for chunk in file.chunks(position, end):
                md5.update(chunk)
                if kind != _RECOVERY:
                    body += chunk
                elif not body:
                    body += chunk[:4]
                position += len(chunk)
                progress.update(base + position)
            if md5.digest() == digest:
                yield offset, end, set_id, kind, bytes(body)
                offset = end
                continue
        offset = _find_magic(file, offset + 1)
    progress.update(base + file.size)


def _find_magic(file: DiscFile, offset: int) -> int:
    """The position of the next possible packet, or the file size."""
    tail = b""
    for chunk in file.chunks(offset, file.size):
        data = tail + chunk
        found = data.find(_MAGIC)
        if found >= 0:
            return offset - len(tail) + found
        offset += len(chunk)
        tail = data[-(len(_MAGIC) - 1) :]
    return file.size


def _check_source(
    source: _SourceFile,
    base_dir: Path,
    reader: DiscReader,
    report: Par2Report,
    progress: FileScanProgress,
) -> str | None:
    """Add one file to the report; return its damage unless that was a reported read error."""
    blocks = len(source.block_md5s)
    base = progress.done
    progress.reading(source.name)
    try:
        file = reader.open(base_dir / source.name)
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.EIO):
            raise
        report.needed += blocks
        report.spots += 1
        report.damaged[source.name] = DamagedFile(source.size, blocks, blocks)
        progress.update(base + source.size)
        return f"{source.name} - missing"
    with file:
        damaged = _damaged_blocks(file, source, progress)
        # Each unreadable range is one spot, and so is each run of wrong blocks
        # that were read without an error.
        silent = [
            block for block, (start, end) in damaged.items() if not file.is_unreadable(start, end)
        ]
        spots = len(file.unreadable) + sum(
            i == 0 or silent[i - 1] != block - 1 for i, block in enumerate(silent)
        )
        if file.size > source.size and not damaged:
            spots = 1  # all blocks are intact, but the file has extra data
        report.unreadable_bytes += file.unreadable_bytes
    progress.update(base + source.size)
    if not spots:
        report.intact.add(source.name)
        return None
    report.needed += len(damaged)
    report.spots += spots
    report.damaged[source.name] = DamagedFile(source.size, len(damaged), blocks)
    if silent or not damaged:
        return f"{source.name} - damaged (found {blocks - len(damaged)} of {blocks} blocks)"
    return None


def _damaged_blocks(
    file: DiscFile, source: _SourceFile, progress: FileScanProgress
) -> dict[int, tuple[int, int]]:
    """The byte range of every block that is unreadable or wrong, by block number."""
    base = progress.done
    blocks = len(source.block_md5s)
    block_size = source.block_size
    damaged = {}
    for block, expected in enumerate(source.block_md5s):
        start = block * block_size
        end = min(start + block_size, source.size)
        md5 = hashlib.md5()
        position = start
        for chunk in file.chunks(start, end):
            md5.update(chunk)
            position += len(chunk)
            progress.update(base + position)
        if blocks == 1:
            # Many small files: compare the plain file instead of hashing the padding.
            expected = source.md5
        else:
            for offset in range(end, start + block_size, len(_ZEROS)):
                md5.update(_ZEROS[: start + block_size - offset])
        if end > file.size or md5.digest() != expected or file.is_unreadable(start, end):
            damaged[block] = (start, end)
    return damaged
