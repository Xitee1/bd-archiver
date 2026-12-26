"""Inventory and format helpers for directly readable, single-disc archives."""

import os
import stat
from dataclasses import dataclass, replace
from pathlib import Path

from bd_archive.archive.checksums import _hash_file_sha512
from bd_archive.archive.hardlinks import HardlinkTracker
from bd_archive.archive.share import Share, recovery_blocks
from bd_archive.constants import (
    MAX_PAR2_BLOCKS,
    PAR2_RECOVERY_RE,
    RAW_METADATA_DIR,
    RAW_PAR2_INDEX,
    RAW_README,
    RAW_ROOT_MARKER,
    RAW_V3_MARKER,
)
from bd_archive.ui.progress import Progress

RAW_CHECKSUMS = "checksums.sha512"
# Stay within par2cmdline's source-block limit and a supported recovery count.


def is_raw_metadata_name(name: str) -> bool:
    """Recognize legacy v2 root metadata names, including recovery volumes, ignoring case."""
    name = name.casefold()
    return name in {"readme.txt", RAW_CHECKSUMS, RAW_PAR2_INDEX, RAW_ROOT_MARKER} or (
        name.startswith("recovery.vol") and PAR2_RECOVERY_RE.search(name) is not None
    )


def is_reserved_root_name(name: str) -> bool:
    """Root names a v3 payload must not use: its metadata and anything v2 detection reads."""
    return is_raw_metadata_name(name) or name.casefold() == RAW_METADATA_DIR


@dataclass(frozen=True)
class RawDisc:
    """A finished raw disc; every layout records paths relative to the disc root."""

    root: Path
    version: int

    @property
    def metadata(self) -> Path:
        return self.root if self.version == 2 else self.root / RAW_METADATA_DIR

    @property
    def checksums(self) -> Path:
        return self.metadata / RAW_CHECKSUMS

    @property
    def index(self) -> Path | None:
        index = self.metadata / RAW_PAR2_INDEX
        return index if index.is_file() else None

    def payload(self) -> list[Path]:
        """All archived files and folders, without checksums, recovery data and our README."""
        return [path for path in sorted(self.root.rglob("*")) if not self._is_metadata(path)]

    def _is_metadata(self, path: Path) -> bool:
        if self.version == 2:
            return path.parent == self.root and path.is_file() and is_raw_metadata_name(path.name)
        return path.is_relative_to(self.metadata) or (
            self.version == 3 and path == self.root / RAW_README
        )


def find_raw_disc(root: Path) -> RawDisc | None:
    """Recognize every raw layout; None for other discs and discs without verification files.

    v3 is recognized first by its marker: its root README is metadata, not payload.
    v1 and v2 are recognized from their verification files; v2 root metadata takes
    precedence over metadata-like names in the payload.
    """
    if (root / RAW_METADATA_DIR / RAW_V3_MARKER).is_file():
        disc = RawDisc(root, 3)
    elif any((root / name).is_file() for name in (RAW_PAR2_INDEX, RAW_CHECKSUMS)):
        return RawDisc(root, 2)
    else:
        disc = RawDisc(root, 1)
    return disc if disc.index or disc.checksums.is_file() else None


def write_raw_checksums(
    source: Path,
    inventory: list["RawEntry"],
    destination: Path,
    *,
    placeholder: bool = False,
    digests: dict[str, str] | None = None,
) -> None:
    """Write disc-relative GNU hashes; placeholders have the same encoded size.

    ``digests`` supplies hex hashes already computed while copying, by path.
    """
    files = [entry for entry in inventory if stat.S_ISREG(entry.mode)]
    known = digests or {}
    pending = 0 if placeholder else sum(e.size for e in files if e.path not in known)
    with (
        destination.open("w", encoding="utf-8", errors="surrogateescape", newline="\n") as out,
        Progress("SHA-512", pending) as progress,
    ):
        for entry in files:
            if placeholder:
                digest = "0" * 128
            elif entry.path in known:
                digest = known[entry.path]
            else:
                digest = _hash_file_sha512(source / entry.path, progress.advance)
            # GNU checksum tools prefix escaped records with a backslash.
            disc_path = entry.path
            escaped = "\\" in disc_path
            name = disc_path.replace("\\", "\\\\")
            prefix = "\\" if escaped else ""
            out.write(f"{prefix}{digest}  {name}\n")


@dataclass(frozen=True)
class RawPar2Sizing:
    block_size: int
    critical_bytes: int

    def file_sizes(self, recovery_blocks: int) -> tuple[int, int]:
        """Upper bounds for par2cmdline's index and single recovery volume.

        Critical packets repeat bit_length(count) times in the volume; each
        recovery packet adds 68 bytes. Reserve 4 KiB per creator packet.
        See par2cmdline Par2Creator::InitialiseOutputFiles.
        """
        return (
            self.critical_bytes + 4096,
            recovery_blocks * (self.block_size + 68)
            + recovery_blocks.bit_length() * self.critical_bytes
            + 4096,
        )


def raw_par2_sizing(inventory: list["RawEntry"], capacity: int, free: int) -> RawPar2Sizing:
    files = [entry for entry in inventory if stat.S_ISREG(entry.mode) and entry.size]
    if len(files) > MAX_PAR2_BLOCKS:
        raise ValueError("PAR2 supports at most 32768 non-empty files in one recovery set")
    total = sum(entry.size for entry in files)
    # Normally use about 2000 source blocks, like par2cmdline. Near capacity,
    # use finer blocks so even less than 1% free space can provide recovery.
    target = max(2000, min(MAX_PAR2_BLOCKS, (total * 16) // max(free, 1)))
    block_size = max(
        4, (total + target - 1) // target, (capacity + MAX_PAR2_BLOCKS - 1) // MAX_PAR2_BLOCKS
    )
    block_size = (block_size + 3) // 4 * 4
    while sum((entry.size + block_size - 1) // block_size for entry in files) > MAX_PAR2_BLOCKS:
        block_size *= 2
    # Main, File Description and Input File Slice Checksum packet lengths.
    critical = 76 + 16 * len(files)
    for entry in files:
        name_bytes = len(os.fsencode(entry.path))
        blocks = (entry.size + block_size - 1) // block_size
        critical += 120 + (name_bytes + 3) // 4 * 4 + 80 + 20 * blocks
    return RawPar2Sizing(block_size, critical)


def fixed_raw_recovery(
    inventory: list["RawEntry"],
    capacity: int,
    payload_bytes: int,
    redundancy: Share,
) -> tuple[RawPar2Sizing, int]:
    """Use explicit blocks so planning and creation reserve identical recovery."""
    sizing = raw_par2_sizing(inventory, capacity, max(1, capacity - payload_bytes))
    source_blocks = sum(
        (e.size + sizing.block_size - 1) // sizing.block_size
        for e in inventory
        if stat.S_ISREG(e.mode)
    )
    return sizing, recovery_blocks(redundancy, source_blocks, sizing.block_size)


@dataclass(frozen=True)
class RawEntry:
    path: str
    mode: int
    size: int
    mtime_ns: int
    ctime_ns: int
    inode: int
    device: int


def scan_raw_source(source: Path) -> list[RawEntry]:
    """Inventory all files/dirs without silently skipping unsupported entries.

    Keep stat signatures to catch edits between PAR2 creation and ISO build.
    A raw data disc is not a Unix metadata backup: symlinks and special files
    are rejected, as are multiple hardlink names within the selected tree.
    """
    entries = []
    hardlinks = HardlinkTracker()

    def visit(directory):
        with os.scandir(directory) as children:
            for child in children:
                path = Path(child.path)
                rel = path.relative_to(source).as_posix()
                if "\n" in rel or "\r" in rel:
                    raise ValueError(f"Raw mode does not support line breaks in filenames: {rel!r}")
                st = child.stat(follow_symlinks=False)
                if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
                    raise ValueError(f"Raw mode supports regular files and directories only: {rel}")
                entries.append(
                    RawEntry(
                        rel,
                        st.st_mode,
                        st.st_size,
                        st.st_mtime_ns,
                        st.st_ctime_ns,
                        st.st_ino,
                        st.st_dev,
                    )
                )
                if stat.S_ISDIR(st.st_mode):
                    visit(path)
                else:
                    hardlinks.add(rel, st.st_dev, st.st_ino)

    visit(source)
    hardlinks.check()
    return sorted(entries, key=lambda entry: entry.path)


def scan_attachment(path: Path) -> list[RawEntry]:
    """Inventory one attached file or folder; paths start with its own name."""
    st = path.lstat()
    if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
        raise ValueError(f"--attach supports regular files and directories only: {path}")
    if "\n" in path.name or "\r" in path.name:
        raise ValueError(f"Raw mode does not support line breaks in filenames: {path.name!r}")
    root = RawEntry(
        path.name, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino, st.st_dev
    )
    if not stat.S_ISDIR(st.st_mode):
        return [root]
    return [root] + [replace(e, path=f"{path.name}/{e.path}") for e in scan_raw_source(path)]
