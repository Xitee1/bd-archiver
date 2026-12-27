"""Unpack copied DAR slices and move the finished files to the output.

dar never writes to the output. Each run unpacks into an empty folder of its
own, `<unpack>/<archive>/<run>`, and only what its slices hold completely
according to the catalog. A second thread does that while further discs are
copied. The files stay there until `move` puts them into the output.
"""

import contextlib
import fcntl
import os
import re
import shutil
import stat
import struct
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from bd_archive.archive.dar_archive import slice_number
from bd_archive.constants import EXTRACT_MARKER_NAME
from bd_archive.shell.format import count_text, human_bytes
from bd_archive.tools import dar
from bd_archive.ui.logger import log

_FS_IOC_GETFLAGS = 0x80086601
_FS_IOC_SETFLAGS = 0x40086602
_CHATTR_FLAGS = 0x3C0FF  # those dar stores


def disc_list(numbers: Iterable[int]) -> str:
    """`3, 4` for {3, 4}."""
    return ", ".join(map(str, sorted(numbers)))


def disc_ranges(numbers: Iterable[int]) -> str:
    """`1-3, 5` for {1, 2, 3, 5}, for missing discs, which can be many."""
    parts: list[list[int]] = []
    for n in sorted(numbers):
        if parts and parts[-1][-1] == n - 1:
            parts[-1] = [parts[-1][0], n]
        else:
            parts.append([n])
    return ", ".join("-".join(map(str, part)) for part in parts)


@dataclass
class Record:
    """Which discs of a chain are completely restored, per generation, and which
    were inserted but are not. Kept in the output, and in the unpack folder for
    files not moved yet."""

    chain: str
    discs: dict[int, set[int]] = field(default_factory=dict)
    incomplete: dict[int, set[int]] = field(default_factory=dict)
    written: float = 0.0

    @classmethod
    def read(cls, folder: Path) -> "Record | None":
        path = folder / EXTRACT_MARKER_NAME
        if not path.exists():
            return None
        chain, *lines = path.read_text().split("\n")
        record = cls(chain.strip(), written=path.stat().st_mtime)
        for line in lines:
            if m := re.fullmatch(r"gen (\d+): (discs|incomplete)([ \d]*)", line):
                getattr(record, m[2])[int(m[1])] = {int(n) for n in m[3].split()}
        return record if record.chain else None

    def update(self, gen: "Generation", restored: set[int]):
        self.discs[gen.number] = restored
        self.incomplete[gen.number] = gen.inserted - restored

    def write(self, folder: Path):
        lines = [self.chain]
        for gen, discs in sorted(self.discs.items()):
            lines.append(" ".join([f"gen {gen}: discs", *map(str, sorted(discs))]))
            if incomplete := self.incomplete.get(gen):
                lines.append(" ".join([f"gen {gen}: incomplete", *map(str, sorted(incomplete))]))
        (folder / EXTRACT_MARKER_NAME).write_text("\n".join(lines) + "\n")


@dataclass(frozen=True)
class Source:
    """How dar reads an archive: with which isolated catalog, and which
    slice holds the layout (None if the catalog does)."""

    catalog: Path | None = None
    header: int | None = None
    force_first: bool = False
    sequential: bool = False


@dataclass
class Generation:
    number: int
    basename: str
    restored: set[int] = field(default_factory=set)  # discs nothing is missing of
    inserted: set[int] = field(default_factory=set)  # discs of this and of earlier runs
    read: set[int] = field(default_factory=set)  # discs dar had in this run
    queue: set[int] = field(default_factory=set)  # copied discs waiting for dar
    unpacking: set[int] = field(default_factory=set)  # discs of the current run
    catalog: Path | None = None  # given by the user
    entries: dict[str, dar.CatalogEntry] = field(default_factory=dict)
    source: Source | None = None
    runs: list[Path] = field(default_factory=list)
    found: dict[str, Path] = field(default_factory=dict)  # finished file → its run
    damaged: dict[str, Path] = field(default_factory=dict)


@dataclass
class Listed:
    """Contents of the reports in the output."""

    missing: list[str] = field(default_factory=list)
    bare_folders: list[str] = field(default_factory=list)
    corrupted: list[str] = field(default_factory=list)


def is_complete(path: Path, entry: dar.CatalogEntry) -> bool:
    """True if `path` is what the catalog describes. dar sets the mtime of a
    file last, after its data passed the CRC check."""
    try:
        st = path.lstat()
    except OSError:
        return False
    if stat.filemode(st.st_mode)[0] != entry.mode[:1]:
        return False
    same_size = not stat.S_ISREG(st.st_mode) or st.st_size == entry.size
    return same_size and time.ctime(st.st_mtime_ns // 10**9) == entry.mtime


def _mode_bits(mode: str) -> int:
    bits = sum(1 << (8 - i) for i, c in enumerate(mode[1:]) if c not in "-ST")
    special = ((3, 0o4000), (6, 0o2000), (9, 0o1000))
    return bits | sum(bit for i, bit in special if mode[i] in "sStT")


def _flags(path: Path, new: int | None = None) -> int:
    """Read the chattr flags of a file or folder, or change them to `new`."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        current = struct.unpack("l", fcntl.ioctl(fd, _FS_IOC_GETFLAGS, struct.pack("l", 0)))[0]
        if new is not None and new != current & _CHATTR_FLAGS:
            changed = (current & ~_CHATTR_FLAGS) | new
            fcntl.ioctl(fd, _FS_IOC_SETFLAGS, struct.pack("l", changed))
        return current & _CHATTR_FLAGS
    finally:
        os.close(fd)


def _copy_attributes(source: Path, target: Path):
    """Give `target` the extended attributes, ACLs and chattr flags of `source`."""
    with contextlib.suppress(OSError):
        names = set(os.listxattr(source))
        for name in names:
            with contextlib.suppress(OSError):
                os.setxattr(target, name, os.getxattr(source, name))
        for name in set(os.listxattr(target)) - names:
            with contextlib.suppress(OSError):
                os.removexattr(target, name)
    with contextlib.suppress(OSError):
        _flags(target, _flags(source))


def _is_real_folder(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


class Unpacker:
    """Knows what is restored and what is missing, and unpacks the rest.

    `listed` holds what the reports in the output name: such files may be
    replaced, and `reports`, the reports themselves. Any other file in the
    output that differs from the catalog was changed by the user, unless it
    belongs to an older generation.
    """

    def __init__(
        self,
        output: Path,
        slices: Path,
        unpack: Path,
        record: Record,
        listed: Listed,
        reports: list[str],
    ):
        self.output = output
        self.slices = slices
        self.unpack = unpack
        self.record = record
        self.listed = listed
        self.earlier = max(record.discs, default=0)  # newest generation in the output
        self.generations: dict[int, Generation] = {}
        self.final: dict[str, dar.CatalogEntry] = {}  # content of the newest known generation
        self.final_generation = 0
        self.lock = threading.Condition(threading.RLock())
        self._replaceable = {*listed.missing, *listed.corrupted, *reports}
        self._active: Generation | None = None
        self._running: dar.Running | None = None
        self._sizes: dict[str, int] = {}
        self._done = 0
        self._current: Path | None = None
        self._error: BaseException | None = None
        self._stopped = False
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    # ── What is known ───────────────────────────────────────────────────

    def generation(self, number: int, basename: str) -> Generation:
        if number not in self.generations:
            gen = Generation(number, basename)
            for record in filter(None, (self.record, Record.read(self.unpack))):
                gen.restored |= record.discs.get(number, set())
                gen.inserted |= gen.restored | record.incomplete.get(number, set())
            gen.runs = sorted(p for p in self.unpack.glob(f"{basename}/*") if p.is_dir())
            self.generations[number] = gen
        return self.generations[number]

    def label(self, gen: Generation, discs: str) -> str:
        """What a status line is about; names the generation if there are several."""
        return f"Gen {gen.number}, disc {discs}" if len(self.generations) > 1 else f"Disc {discs}"

    def staged(self, gen: Generation) -> set[int]:
        return {
            n
            for p in self.slices.glob(f"{gen.basename}.[0-9]*.dar")
            if (n := slice_number(p.name)) is not None
        }

    def open(self, gen: Generation):
        """Find out how dar can read a generation, after its slices or its
        catalog changed."""
        base = self.slices / gen.basename
        with self.lock:
            staged = self.staged(gen)
            has_last = bool(staged) and dar.has_last_slice(base)
            catalog: Path | None = Path(f"{base}-catalog")
            if not any(self.slices.glob(f"{gen.basename}-catalog.*.dar")):
                catalog = gen.catalog
            if catalog is None and has_last and dar.list_entries(base)[1]:
                # The slices with the catalog at the end of the archive may go later.
                dar.isolate_catalog(base, quiet=True)
                catalog = Path(f"{base}-catalog")
            if catalog is not None and not gen.entries:
                entries, complete = dar.list_entries(catalog)
                if not complete:
                    name = min(catalog.parent.glob(f"{catalog.name}.*.dar")).name
                    raise ValueError(f"Catalog: {name} not readable")
                self._learn(gen, entries)
            self._update_final()
            gen.source = None
            if catalog is None:
                return
            if has_last:
                gen.source = Source(catalog, max(staged))
            elif 1 in staged and dar.installed_version() >= dar.FORCE_FIRST_SLICE_VERSION:
                gen.source = Source(catalog, 1, force_first=True)
            elif dar.catalog_has_layout(catalog):
                gen.source = Source(catalog)
            self.lock.notify_all()

    def open_sequential(self, gen: Generation):
        """Without the layout or a catalog, dar can still read from slice 1 up
        to the first gap."""
        with self.lock:
            if not gen.entries:
                self._learn(gen, dar.list_entries(self.slices / gen.basename, True)[0])
            self._update_final()
            gen.source = Source(sequential=True)
            self.lock.notify_all()

    def _update_final(self):
        """The newest generation that is in the output or has discs in this run
        decides what the output shall hold."""
        for number, gen in self.generations.items():
            used = gen.queue or gen.unpacking or gen.runs or gen.restored or number <= self.earlier
            if gen.entries and used and number >= self.final_generation:
                self.final, self.final_generation = gen.entries, number

    def _learn(self, gen: Generation, entries: dict[str, dar.CatalogEntry]):
        gen.entries = entries
        # Files of runs before a restart. An interrupted run ends in ".part".
        for run in gen.runs:
            for path, entry in entries.items():
                if entry.has_data and not entry.is_folder:
                    finished = is_complete(run / path, entry)
                else:
                    finished = entry.has_attributes and not run.suffix
                    finished = finished and os.path.lexists(run / path)
                if finished and not entry.is_folder:
                    gen.found[path] = run

    def _is_outdated(self, gen: Generation, path: str, entry: dar.CatalogEntry) -> bool:
        """True if a newer generation changed or deleted the file."""
        if gen.number >= self.final_generation:
            return False
        final = self.final.get(path)
        if final is None or final.removed or final.has_data:
            return True
        return (final.mode[:1], final.size, final.mtime) != (
            entry.mode[:1],
            entry.size,
            entry.mtime,
        )

    def _is_missing(self, gen: Generation, path: str, entry: dar.CatalogEntry) -> bool:
        """True if the output lacks what a generation holds of a file."""
        target = self.output / path
        if not os.path.lexists(target):
            return True
        if path in self._replaceable and (entry.has_attributes or not is_complete(target, entry)):
            return True
        if gen.number <= self.earlier:
            return False
        if entry.has_attributes:
            return True
        return not is_complete(target, entry) and target.lstat().st_mtime <= self.record.written

    def wanted(self, gen: Generation) -> list[str]:
        """Files of a generation that are neither in the output nor unpacked."""
        return [
            path
            for path, entry in gen.entries.items()
            if not entry.is_folder
            and (entry.has_data or (entry.has_attributes and entry.mode[:1] == "-"))
            and path not in gen.found
            and path not in gen.damaged
            and not self._is_outdated(gen, path, entry)
            and self._is_missing(gen, path, entry)
        ]

    def missing_files(self, gen: Generation) -> Counter[int]:
        """The number of missing files for each disc that is needed for them."""
        with self.lock:
            waiting = gen.queue | gen.unpacking
            wanted = (gen.entries[path].slices - waiting for path in self.wanted(gen))
            return Counter(number for discs in wanted for number in discs)

    def missing_discs(self, gen: Generation) -> set[int]:
        return set(self.missing_files(gen))

    def has_everything_of(self, gen: Generation, discs: set[int]) -> bool:
        with self.lock:
            return discs <= gen.restored and not discs & self.missing_discs(gen)

    # ── Unpacking ───────────────────────────────────────────────────────

    def add(self, gen: Generation, discs: set[int]):
        with self.lock:
            gen.queue |= discs
            gen.inserted |= discs
            self.open(gen)

    def is_busy(self) -> bool:
        with self.lock:
            self.check()
            return self._active is not None or self._next() is not None

    def is_reading(self, gen: Generation, slice_path: Path) -> bool:
        """True until dar has opened the archive with this slice for all waiting
        discs and gone on to another one."""
        with self.lock:
            self.check()
            if gen.queue or not gen.unpacking:
                return bool(gen.queue)
            return self._running is not None and not self._running.has_left(slice_path)

    def check(self):
        if self._error is not None:
            raise self._error

    def status(self) -> str:
        """What is being unpacked, for a progress line; empty if nothing is."""
        with self.lock:
            gen, current = self._active, self._current
            if gen is None or not gen.unpacking:
                return ""
            done = self._done
            if current is not None:
                with contextlib.suppress(OSError):
                    done += current.lstat().st_size
            percent = min(99, done * 100 // max(1, sum(self._sizes.values())))
            label = self.label(gen, disc_list(gen.unpacking)).replace("Disc", "disc")
            return f"unpacking {label}: {percent}%"

    def stop(self):
        """Stop dar and the thread. What is unpacked stays for the next start."""
        with self.lock:
            self._stopped = True
            running = self._running
            self.lock.notify_all()
        if running is not None:
            running.kill()
        self._thread.join()

    def _next(self) -> Generation | None:
        for _, gen in sorted(self.generations.items()):
            if gen.queue and gen.source is not None:
                return gen
        return None

    def _loop(self):
        try:
            while True:
                with self.lock:
                    while not self._stopped and self._next() is None:
                        self.lock.wait()
                    if self._stopped:
                        return
                    gen = self._active = self._next()
                self._unpack(gen)
                with self.lock:
                    self._active = self._running = None
        except BaseException as exc:  # raised again in the main thread
            if not self._stopped:
                self._error = exc
                self._active = None

    def _unpack(self, gen: Generation):
        """Run dar once for all discs that are waiting."""
        with self.lock:
            source, staged = gen.source, self.staged(gen)
            assert source is not None
            gen.unpacking, gen.queue = gen.queue, set()
            files = [p for p in self.wanted(gen) if gen.entries[p].slices <= staged]
            run = self.unpack / gen.basename / f"{len(gen.runs) + 1:04d}.part"
            self._sizes = {p: gen.entries[p].size for p in files if gen.entries[p].has_data}
            self._done, self._current = 0, None
            self._running = dar.Running(lambda path: self._entered(run, path))
            label = self.label(gen, disc_list(gen.unpacking))
            log.info(f"{label}: unpacking")
        run.mkdir(parents=True)
        for path in files:
            if not gen.entries[path].has_data:
                # dar changes the attributes of an existing file only.
                (run / path).parent.mkdir(parents=True, exist_ok=True)
                (run / path).touch()
        with tempfile.TemporaryDirectory() as tmp:
            chosen = set(files)
            skip = Path(tmp) / "skip"
            skip.write_text(
                "".join(
                    f"{path}\n"
                    for path, entry in gen.entries.items()
                    if not entry.is_folder and path not in chosen
                ),
                errors="surrogateescape",
            )
            result = dar.extract(
                self.slices / gen.basename,
                run,
                source.catalog,
                sequential=source.sequential,
                force_first_slice=source.force_first,
                skip=skip if skip.stat().st_size else None,
                running=self._running,
            )
        if self._stopped:
            return
        stopped_at_gap = source.sequential and result.missing_slice is not None
        if result.returncode and not stopped_at_gap and not result.corrupted:
            for line in filter(None, result.lines):
                log.error(f"  [dar] {line}")
            raise ValueError(f"{label}: unpacking failed, dar exit code {result.returncode}")

        finished = run.with_suffix("")
        run.rename(finished)
        with self.lock:
            gen.runs.append(finished)
            corrupted = {os.path.relpath(raw, run) for raw in result.corrupted}
            for path in files:
                entry = gen.entries[path]
                if path in corrupted:
                    gen.damaged[path] = finished
                elif entry.has_attributes or is_complete(finished / path, entry):
                    gen.found[path] = finished
            size = sum(gen.entries[p].size for p in files if p in gen.found and p in self._sizes)
            log.ok(f"{label}: unpacked ({count_text(len(files), 'file')}, {human_bytes(size)})")
            gen.read |= staged
            gen.unpacking = set()
            self._release(gen, staged, source.header)

    def _entered(self, run: Path, path: str):
        """dar starts with another entry, so the one before is done."""
        with self.lock:
            if self._current is not None:
                self._done += self._sizes.get(os.path.relpath(self._current, run), 0)
            self._current = Path(path)

    def _release(self, gen: Generation, staged: set[int], header: int | None):
        """Delete the copies that are not needed any more."""
        waiting = [gen.entries[path].slices for path in self.wanted(gen)]
        needed = set().union(*waiting)
        damaged = set().union(*(gen.entries[path].slices for path in gen.damaged))
        gen.restored |= staged - needed - damaged
        for number in sorted(staged & needed):
            count = sum(number in slices for slices in waiting)
            others = set().union(*(slices for slices in waiting if number in slices))
            others -= staged | gen.queue
            if others:
                log.info(
                    f"{self.label(gen, str(number))}: {count_text(count, 'file')} incomplete, "
                    f"disc {disc_ranges(others)} missing"
                )
        for path in self.slices.glob(f"{gen.basename}.[0-9]*.dar"):
            number = slice_number(path.name)
            if number in staged - needed - {header}:
                path.unlink()
        record = Record(self.record.chain)
        for known in self.generations.values():
            record.update(known, known.restored)
        record.write(self.unpack)

    # ── Moving ──────────────────────────────────────────────────────────

    def has_files(self) -> bool:
        return any(gen.found or gen.damaged for gen in self.generations.values())

    def move(self) -> Listed:
        """Move everything unpacked to the output; returns what is still
        missing or damaged there."""
        gens = [gen for _, gen in sorted(self.generations.items()) if gen.entries]
        folders = [path for path, entry in self.final.items() if entry.is_folder]
        times = self._folder_times(gens, folders)
        existing: dict[str, os.stat_result] = {}
        for path in folders:
            folder = self.output / path
            if _is_real_folder(folder):
                existing[path] = folder.stat()
                folder.chmod(stat.S_IMODE(existing[path].st_mode) | stat.S_IRWXU)
        moved: set[str] = set()
        try:
            for gen in gens:
                if gen.number > self.earlier:
                    for path, entry in gen.entries.items():
                        if entry.removed and self.final.get(path, entry).removed:
                            self._delete(self.output / path)
            for path in folders:
                folder = self.output / path
                if not _is_real_folder(folder):
                    self._delete(folder)
                    with contextlib.suppress(FileExistsError, NotADirectoryError):
                        folder.mkdir()
            for path, entry in self.final.items():
                if not entry.is_folder and not entry.removed and self._move_file(gens, path):
                    moved.add(path)
            self._set_attributes(gens, moved)
        finally:
            for path in reversed(folders):
                self._finish_folder(gens, path, existing.get(path), times.get(path))
        return self._remaining(gens, folders, existing, moved)

    def _folder_times(self, gens: list[Generation], folders: list[str]) -> dict[str, int]:
        """Exact mtimes of the folders, before anything is moved out of them."""
        times: dict[str, int] = {}
        for run in (run for gen in gens for run in gen.runs):
            for path in folders:
                with contextlib.suppress(OSError):
                    mtime = (run / path).stat().st_mtime_ns
                    if time.ctime(mtime // 10**9) == self.final[path].mtime:
                        times[path] = mtime
        return times

    def _move_file(self, gens: list[Generation], path: str) -> bool:
        for gen in reversed(gens):
            entry = gen.entries.get(path)
            if entry is None or not entry.has_data:
                continue
            run = gen.found.get(path) or gen.damaged.get(path)
            if run is None or self._is_outdated(gen, path, entry):
                return False
            source, target = run / path, self.output / path
            if not os.path.lexists(source) or not self._is_missing(gen, path, entry):
                return False
            if _is_real_folder(target):
                self._delete(target)
            if _is_real_folder(target) or not _is_real_folder(target.parent):
                return False
            source.parent.chmod(stat.S_IRWXU)
            source.replace(target)
            return True
        return False

    def _set_attributes(self, gens: list[Generation], moved: set[str]):
        """Apply what later generations changed of a file without its content."""
        changed = set(moved)
        for gen in gens:
            for path, run in gen.found.items():
                if gen.entries[path].has_attributes and (
                    path in moved or path in self._replaceable or gen.number > self.earlier
                ):
                    changed.add(path)
                    _copy_attributes(run / path, self.output / path)
        for path in changed:
            target = self.output / path
            if path in self.final and target.is_file() and not target.is_symlink():
                target.chmod(_mode_bits(self.final[path].mode))

    def _finish_folder(
        self,
        gens: list[Generation],
        path: str,
        before: os.stat_result | None,
        mtime: int | None,
    ):
        """Give a folder its permissions, times and attributes, or those back
        that it had."""
        folder, entry = self.output / path, self.final[path]
        gen = self._folder_origin(gens, path)
        if not _is_real_folder(folder):
            return
        is_new = before is None or (gen is not None and gen.number > self.earlier)
        if gen is not None and (is_new or path in self.listed.bare_folders):
            for run in gen.runs if gen.entries[path].slices <= gen.read | gen.restored else ():
                source = run / path
                # Only a run with the disc that holds the attributes has them.
                if source.is_dir() and (os.listxattr(source) or run == gen.runs[0]):
                    _copy_attributes(source, folder)
        if is_new:
            if mtime is None:
                mtime = int(time.mktime(time.strptime(entry.mtime))) * 10**9
            folder.chmod(_mode_bits(entry.mode))
            os.utime(folder, ns=(mtime, mtime))
        else:
            assert before is not None
            folder.chmod(stat.S_IMODE(before.st_mode))
            os.utime(folder, ns=(before.st_atime_ns, before.st_mtime_ns))

    def _folder_origin(self, gens: list[Generation], path: str) -> Generation | None:
        """The newest generation that stores the attributes of a folder."""
        for gen in reversed(gens):
            entry = gen.entries.get(path)
            if entry is not None and entry.is_folder and (entry.has_data or entry.has_attributes):
                return gen
        return None

    def _delete(self, path: Path):
        """Delete what a newer generation deleted or replaced, except files the
        user changed since the last run."""
        if _is_real_folder(path):
            path.chmod(stat.S_IRWXU)
            for child in list(path.iterdir()):
                self._delete(child)
            with contextlib.suppress(OSError):
                path.rmdir()
        elif os.path.lexists(path) and path.lstat().st_mtime <= self.record.written:
            path.unlink()

    def _remaining(
        self,
        gens: list[Generation],
        folders: list[str],
        existing: dict[str, os.stat_result],
        moved: set[str],
    ) -> Listed:
        """Compare the output with the catalogs and update the record."""
        damaged = {path for gen in gens for path in gen.damaged if path in moved}
        corrupted = [
            path
            for path in dict.fromkeys([*self.listed.corrupted, *sorted(damaged)])
            if path in damaged
            or (
                path not in moved
                and os.path.lexists(self.output / path)
                and not is_complete(self.output / path, self.final.get(path, dar.CatalogEntry()))
            )
        ]
        wanted = {path for gen in gens for path in self.wanted(gen)}
        missing = [
            path
            for path, entry in self.final.items()
            if not entry.is_folder
            and not entry.removed
            and path not in corrupted
            and (
                path in wanted
                or not os.path.lexists(self.output / path)
                or (path in self.listed.missing and not is_complete(self.output / path, entry))
            )
        ]
        bare = []
        for path in folders:
            gen = self._folder_origin(gens, path)
            if (
                gen is not None
                and not gen.entries[path].slices <= gen.read | gen.restored
                and (
                    path not in existing
                    or gen.number > self.earlier
                    or path in self.listed.bare_folders
                )
            ):
                bare.append(path)
        for gen in gens:
            if gen.runs or gen.number in self.record.discs:
                self.record.update(gen, gen.restored - self.missing_discs(gen))
        self.record.write(self.output)
        return Listed(missing, bare, corrupted)

    def clean_up(self) -> bool:
        """Delete the copies and the unpacked files. The copies of a generation
        that dar could not read stay; returns whether there are any."""
        kept = [gen for gen in self.generations.values() if gen.queue]
        for folder, _, _ in os.walk(self.unpack):
            os.chmod(folder, stat.S_IRWXU)
        shutil.rmtree(self.unpack)
        for path in self.slices.iterdir():
            if not any(path.name.startswith((f"{g.basename}.", f"{g.basename}-")) for g in kept):
                path.unlink()
        return bool(kept)
