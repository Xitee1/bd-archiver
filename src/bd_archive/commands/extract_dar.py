"""Restore a DAR archive from its discs.

This thread reads the discs: every disc is copied to `slices`, checked and
repaired, then `archive.unpack.Unpacker` unpacks it in the background. At the
end the finished files are moved to the output.
"""

import contextlib
import itertools
import re
import shutil
import sys
import time
from pathlib import Path

from bd_archive.archive.checksums import verify_slice
from bd_archive.archive.dar_archive import (
    DiscArchive,
    dar_basename,
    find_disc_archives,
    parse_dar_filename,
    slice_number,
)
from bd_archive.archive.unpack import Generation, Listed, Record, Unpacker, disc_list
from bd_archive.constants import CORRUPTED_FILES_NAME, MISSING_FILES_NAME
from bd_archive.shell.format import human_bytes
from bd_archive.tools import dar, par2
from bd_archive.tools.par2 import VerifyResult, is_par2_index
from bd_archive.ui.logger import log
from bd_archive.ui.progress import Progress, copy_with_progress
from bd_archive.ui.prompts import styled_input

# Under the output, because a move has to stay on one filesystem.
WORK_FOLDER = ".bd-archive-work"

CORRUPTED_REPORT_HEADER = "# bd-archive: corrupted-files manifest"
MISSING_REPORT_HEADER = "# bd-archive: missing-files manifest"
_FOLDERS_NOTE = [
    "# These folders exist in the output with their permissions and",
    "# times. Their extended attributes, ACLs and chattr flags are on",
    "# a disc that was not supplied.",
]
_REPORT_SECTION_RE = re.compile(r"## (\d+) (file|folder)\(s\) ")


# ── Reports ─────────────────────────────────────────────────────────────


def _report_candidates(output_dir: Path, name: str) -> list[Path]:
    """The report's own name, then a fallback for when the archive itself
    restored a file of that name into the output dir."""
    path = output_dir / name
    return [path, path.with_name(f"{path.stem}.bd-archive{path.suffix}")]


def _is_own_report(path: Path, header: str) -> bool:
    """True for a regular file whose first line is this tool's report
    header. Anything else — restored data, a symlink, a directory — is
    never written to or deleted."""
    if path.is_symlink() or not path.is_file():
        return False
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            return f.readline().rstrip("\n") == header
    except OSError:
        return False


def _write_report(output_dir: Path, name: str, header: str, body: list[str]) -> Path | None:
    """Write a report into the output dir without touching restored data.

    The output dir is also the restore target, so the archive may carry
    a file of the report's name. The first candidate that is free or
    holds an earlier report of this tool is used. Returns None when all
    candidates hold restored data.
    """
    for path in _report_candidates(output_dir, name):
        occupied = path.exists() or path.is_symlink()
        if occupied and not _is_own_report(path, header):
            log.warn(f"{path} is restored data, not a report; leaving it unchanged.")
            continue
        path.write_text("\n".join([header, *body]) + "\n", errors="surrogateescape")
        log.warn(f"Wrote {path}")
        return path
    log.error(f"Could not write the {name} report: every report name holds restored data.")
    return None


def _remove_reports(output_dir: Path, name: str, header: str) -> None:
    """Delete earlier reports of this tool; restored files of the same
    name stay."""
    for path in _report_candidates(output_dir, name):
        if _is_own_report(path, header):
            path.unlink()


def _read_report(output_dir: Path, name: str, header: str) -> dict[str, list[str]]:
    """The files and folders an earlier report lists."""
    listed: dict[str, list[str]] = {"file": [], "folder": []}
    for path in _report_candidates(output_dir, name):
        if _is_own_report(path, header):
            lines = iter(path.read_text(errors="surrogateescape").split("\n"))
            for line in lines:
                if m := _REPORT_SECTION_RE.match(line):
                    note = _FOLDERS_NOTE if m[2] == "folder" else []
                    section = list(itertools.islice(lines, len(note) + int(m[1])))
                    listed[m[2]] = section[len(note) :]
            break
    return listed


def _write_missing(output_dir: Path, listed: Listed) -> Path | None:
    if not listed.missing and not listed.bare_folders:
        _remove_reports(output_dir, MISSING_FILES_NAME, MISSING_REPORT_HEADER)
        return None
    lines = [
        "# Content of this archive that is not in this folder, because the",
        "# disc holding it was not supplied. Files that are only partly on the",
        "# supplied discs are listed as well.",
        "# Re-run `bd-archive extract` into this same output dir with the",
        "# missing disc(s) to fill them in.",
        "",
    ]
    if listed.missing:
        lines += [f"## {len(listed.missing)} file(s) not restored:", *listed.missing, ""]
    if listed.bare_folders:
        lines.append(f"## {len(listed.bare_folders)} folder(s) without their attributes:")
        lines += [*_FOLDERS_NOTE, *listed.bare_folders]
    return _write_report(output_dir, MISSING_FILES_NAME, MISSING_REPORT_HEADER, lines)


def _write_corrupted(output_dir: Path, corrupted: list[str], slices: list[str]) -> Path | None:
    if not corrupted and not slices:
        _remove_reports(output_dir, CORRUPTED_FILES_NAME, CORRUPTED_REPORT_HEADER)
        return None
    lines = [
        "# Files listed here are present in the output but their bytes",
        "# could not be validated. Re-run `bd-archive extract` with an",
        "# intact copy of the affected disc(s) to replace them.",
        "",
    ]
    if corrupted:
        lines += [f"## {len(corrupted)} file(s) reported by dar with bad CRC:", *corrupted, ""]
    if slices:
        lines += [f"## {len(slices)} slice(s) failed sha512 + par2 repair:", *slices, ""]
        lines.append("# Files originating from these slices may be corrupt even if dar didn't")
        lines.append("# report them above — slice-level corruption can also damage dar's")
        lines.append("# internal metadata.")
    return _write_report(output_dir, CORRUPTED_FILES_NAME, CORRUPTED_REPORT_HEADER, lines)


# ── Discs ───────────────────────────────────────────────────────────────


def _prompt_chain(names: list[str]) -> str:
    """Numbered picker for which archive chain to extract, used when the
    first disc of a run is a packed (shared) disc carrying more than one
    chain. EOFError from input() bubbles up as the usual cancel path."""
    log.info(f"Disc contains {len(names)} archive chains:")
    for i, n in enumerate(names, 1):
        log.info(f"  [{i}] {n}")
    while True:
        resp = input(f"Extract which chain [1-{len(names)}]? ").strip()
        try:
            idx = int(resp)
        except ValueError:
            continue
        if 1 <= idx <= len(names):
            return names[idx - 1]


def _slice_files(archive: DiscArchive) -> dict[int, Path]:
    """Slices of an archive on a disc by their number, which is that of the disc."""
    return {
        n: path
        for path in sorted(archive.directory.glob(f"{archive.basename}.[0-9]*.dar"))
        if (n := slice_number(path.name)) is not None
    }


def _catalog_files(folder: Path, basename: str) -> list[Path]:
    return sorted(folder.glob(f"{basename}-catalog.*.dar"))


def _copy(files: list[Path], folder: Path) -> list[Path]:
    """Copy files with their sha512 sidecars. PAR2 files are not copied,
    but fetched when a slice is damaged."""
    copied = []
    for path in files:
        copy_with_progress(path, folder / path.name, label=f"copy {path.name}")
        checksum = path.with_name(f"{path.name}.sha512")
        if checksum.exists():
            copy_with_progress(checksum, folder / checksum.name)
        copied.append(folder / path.name)
    return copied


def _repair_slice(slice_path: Path, disc_dir: Path) -> bool:
    """Fetch par2 for one copied slice from its directory on a mounted disc,
    attempt repair, re-verify via sha512. Returns True on success."""
    name = slice_path.name
    par2_files = sorted(disc_dir.glob(f"{name}.*par2"))
    if not par2_files:
        log.error(f"  {name}: no par2 files found on disc")
        return False
    log.info(f"  Fetching par2 ({len(par2_files)} file(s))...")
    copies = [slice_path.parent / pf.name for pf in par2_files]
    for pf, copy in zip(par2_files, copies, strict=True):
        copy_with_progress(pf, copy, label=f"copy {pf.name}")

    par2_idx = next((copy for copy in copies if is_par2_index(copy)), None)
    if par2_idx is None:
        log.error(f"  {name}: no par2 index file present")
        return False

    pre = par2.verify(par2_idx)
    if pre == VerifyResult.OK:
        # par2 disagrees with sha512: trust par2 (block-level) and continue.
        log.warn(f"  {name}: par2 reports OK despite sha512 mismatch")
        return True
    if pre == VerifyResult.BROKEN:
        log.error(f"  {name}: par2 reports unrepairable damage")
        return False

    log.info(f"  {name}: repairing via par2...")
    if not par2.repair(par2_idx):
        log.error(f"  {name}: par2 repair failed")
        return False
    if not verify_slice(slice_path):
        log.error(f"  {name}: sha512 still failing after repair")
        return False
    log.ok(f"  {name}: repaired")
    return True


def resolve_catalog(raw: str, chain: str) -> tuple[int, str, Path]:
    """Check a catalog file given by the user; returns the generation, the
    basename of its archive and the basename dar wants.

    Takes the isolated catalog that `create` leaves in its output directory
    (``<name>-gen<N>-catalog.0001.dar``). Restoring with the catalog of another
    chain would produce nonsense rather than an error.
    """
    path = Path(raw).expanduser()
    if not path.is_file():
        raise ValueError(f"Catalog file does not exist: {path}")
    parsed = parse_dar_filename(path.name)
    if parsed is None or not parsed[2]:
        raise ValueError(f"Not a catalog file (<name>[-gen<N>]-catalog.NNNN.dar): '{path.name}'")
    name, gen, _ = parsed
    if name != chain:
        raise ValueError(
            f"Catalog '{path.name}' belongs to chain '{name}', but this restore is for '{chain}'."
        )
    basename = dar_basename(path.name)
    return gen, basename.removesuffix("-catalog"), path.parent / basename


def has_copies(output_dir: Path, work_dir: Path) -> bool:
    """True if an earlier run left copied discs or unpacked files."""
    return any((work_dir / "slices").glob("*.dar")) or any(
        (output_dir / WORK_FOLDER / "unpack").glob("*/*")
    )


class DarRestore:
    def __init__(self, source, output_dir: Path, work_dir: Path, catalogs: list[str]):
        self.source = source
        self.output = output_dir
        self.work = work_dir
        self.slices = work_dir / "slices"
        self.incoming = work_dir / "incoming"  # the disc being copied
        self.unpack = output_dir.resolve() / WORK_FOLDER / "unpack"
        self.catalogs = catalogs
        self.record = Record.read(output_dir)
        self.unpacker: Unpacker | None = None
        self.unrepairable: list[str] = []
        self.discs = 0

    def run(self, first_disc: Path | None) -> int:
        """Restore; returns the exit code. Without a first disc, a run that was
        left continues with its copies."""
        for folder in (self.slices, self.unpack):
            folder.mkdir(parents=True, exist_ok=True)
        for path in self.slices.iterdir():
            if path.is_symlink():
                path.unlink()
        try:
            if self.record is not None:
                self._start(self.record)
            mounted = first_disc
            while True:
                if mounted is None:
                    event = self.source.open_next(self._status)
                    if event == "q":
                        return self._quit()
                    if event == "c":
                        self._enter_catalog()
                        continue
                    if event == "e":
                        if self._can_finish():
                            return self._finish()
                        if not self.source.interactive:
                            self._say_copies_stay()
                            return 1
                        continue
                    mounted = event
                self._take(mounted)
                mounted = None
                if self.source.interactive:
                    self._say_what_is_needed()
        finally:
            if self.unpacker is not None:
                self.unpacker.stop()
            shutil.rmtree(self.incoming, ignore_errors=True)

    def _status(self) -> str:
        """For the progress line while waiting; raises errors of the unpacking."""
        if self.unpacker is None:
            return ""
        self.unpacker.check()
        return self.unpacker.status()

    # ── Chain and copies of an earlier run ──────────────────────────────

    def _start(self, record: Record):
        missing = _read_report(self.output, MISSING_FILES_NAME, MISSING_REPORT_HEADER)
        corrupted = _read_report(self.output, CORRUPTED_FILES_NAME, CORRUPTED_REPORT_HEADER)
        listed = Listed(missing["file"], missing["folder"], corrupted["file"])
        reports = [
            name
            for name, header in (
                (MISSING_FILES_NAME, MISSING_REPORT_HEADER),
                (CORRUPTED_FILES_NAME, CORRUPTED_REPORT_HEADER),
            )
            if _is_own_report(self.output / name, header)
        ]
        self.record = record
        self.unpacker = Unpacker(self.output, self.slices, self.unpack, record, listed, reports)
        for raw in self.catalogs:
            self._add_catalog(raw)
        names = {dar_basename(path.name) for path in self.slices.glob("*.dar")}
        names |= {path.name for path in self.unpack.iterdir() if path.is_dir()}
        for name in sorted(names):
            parsed = parse_dar_filename(f"{name}.1.dar")
            if parsed is None or parsed[2] or parsed[0] != record.chain:
                continue
            gen = self.unpacker.generation(parsed[1], name)
            if staged := self.unpacker.staged(gen):
                log.info(f"Found disc {disc_list(staged)}: Gen {gen.number} in {self.slices}")
            if gen.runs:
                log.info(f"Found unpacked files: Gen {gen.number} in {self.unpack}")
            self.unpacker.add(gen, staged)

    def _adopt_chain(self, archives: list[DiscArchive]):
        names = sorted({a.chain_name for a in archives})
        if self.record is not None:
            if self.record.chain not in names and self.discs == 0:
                log.error(
                    f"Output dir holds a previous extract of chain "
                    f"'{self.record.chain}', but this disc carries '{', '.join(names)}'."
                )
                log.info("Choose an empty -o directory for this chain.")
                sys.exit(1)
            if self.discs == 0:
                log.info(f"Resuming previous extract of chain '{self.record.chain}'")
        else:
            chain = names[0] if len(names) == 1 else _prompt_chain(names)
            record = Record(chain)
            record.write(self.output)
            self._start(record)
        if self.discs == 0:
            log.info(f"Chain: {self.record.chain}")

    # ── One disc ────────────────────────────────────────────────────────

    def _take(self, mounted: Path):
        """Copy a disc, or say why that is not necessary."""
        shutil.rmtree(self.incoming, ignore_errors=True)
        self.incoming.mkdir()
        try:
            archives = find_disc_archives(mounted)
            if not archives:
                log.error(f"No dar files found on this {self.source.item_label.lower()} — skipping")
                return
            self._adopt_chain(archives)
            assert self.unpacker is not None and self.record is not None
            chain = self.record.chain
            matching = [a for a in archives if a.chain_name == chain]
            foreign = ", ".join(sorted(a.basename for a in archives if a.chain_name != chain))
            if not matching:
                log.error(
                    f"Disc belongs to {foreign}, but this run is for "
                    f"chain '{chain}'. Eject and insert a matching disc."
                )
                return
            if foreign:
                log.info(f"Ignoring foreign archive(s) on disc: {foreign}")
            discs: list[tuple[Generation, DiscArchive, dict[int, Path]]] = []
            for archive in matching:
                gen = self.unpacker.generation(archive.generation, archive.basename)
                discs.append((gen, archive, _slice_files(archive)))
            is_there = all(self._is_there(gen, set(files)) for gen, _, files in discs)
            if is_there and self.source.defer_current():
                return  # inputs known up front: after all others, for one dar run
            self.discs += 1
            for gen, _, files in discs:
                log.info(f"Disc {disc_list(files)}: Gen {gen.number} ({gen.basename})")
            if is_there and self._use_without_copying(discs):
                return
            copied: list[tuple[Generation, DiscArchive, list[Path]]] = []
            for gen, archive, files in discs:
                if set(files) <= self.unpacker.staged(gen):
                    continue
                log.info(f"Copying disc {disc_list(files)} ({gen.basename})...")
                if not _catalog_files(self.slices, gen.basename):
                    _copy(_catalog_files(archive.directory, gen.basename), self.incoming)
                copied.append((gen, archive, _copy(list(files.values()), self.incoming)))
                log.ok(f"  {len(files)} slice(s) copied")
        finally:
            self.source.close_current()
        self._check_copies(copied)

    def _is_there(self, gen: Generation, numbers: set[int]) -> bool:
        assert self.unpacker is not None
        return numbers <= self.unpacker.staged(gen) or self.unpacker.has_everything_of(gen, numbers)

    def _use_without_copying(
        self, discs: list[tuple[Generation, DiscArchive, dict[int, Path]]]
    ) -> bool:
        """Handle a disc of which everything is there already. If it is disc 1 or
        the last one and others are waiting for that, dar reads the archive header
        and the catalog directly from it. Returns False if it has to be copied."""
        unpacker = self.unpacker
        assert unpacker is not None
        label = "Disc " + ", ".join(disc_list(files) for _, _, files in discs)
        if any(set(files) <= unpacker.staged(gen) for gen, _, files in discs):
            log.info(f"{label}: already copied")
            return True
        missing: set[int] = set()
        for gen, archive, files in discs:
            if gen.source is not None:
                continue
            links = list(files.values())
            if not _catalog_files(self.slices, gen.basename):
                links += _catalog_files(archive.directory, gen.basename)
            linked = [self.slices / path.name for path in links]
            try:
                with unpacker.lock:
                    for link, path in zip(linked, links, strict=True):
                        link.symlink_to(path.resolve())
                    unpacker.open(gen)
                    if not unpacker.has_everything_of(gen, set(files)):
                        return False
                    if gen.source is None or not gen.queue:
                        if gen.source is not None:
                            missing |= unpacker.missing_discs(gen)
                        continue
                    log.info(
                        f"{label}: everything on it is already there, "
                        f"reading only the archive header and the catalog"
                    )
                while unpacker.is_reading(gen, linked[0]):
                    self._show(unpacker.status() or "waiting for the unpacking")
                    time.sleep(0.1)
                self._show("")
                log.ok(f"{label}: not needed any more")
                return True
            finally:
                with unpacker.lock:
                    for link in linked:
                        link.unlink(missing_ok=True)
                    unpacker.open(gen)
        if missing:
            log.info(
                f"{label}: everything on it is already there. "
                f"Insert disc {disc_list(missing)} first, then this one again"
            )
        else:
            log.info(f"{label}: everything on it is already there")
        return True

    def _check_copies(self, copied: list[tuple[Generation, DiscArchive, list[Path]]]):
        """Check the copies, repair them if needed, and queue them."""
        assert self.unpacker is not None
        for gen, _, _ in copied:
            catalogs = _catalog_files(self.incoming, gen.basename)
            if catalogs and all(map(verify_slice, catalogs)):
                log.ok(f"Catalog verified ({len(catalogs)} slice(s))")
                for path in catalogs:
                    path.replace(self.slices / path.name)
            elif catalogs:
                log.warn(f"Catalog: {gen.basename} failed sha512 — discarding")
        failed: list[tuple[Path, DiscArchive]] = []
        paths = [(path, archive) for _, archive, files in copied for path in files]
        for path, archive in paths:
            with Progress(f"sha512 {path.name}", path.stat().st_size) as p:
                if not verify_slice(path, progress=p.advance):
                    failed.append((path, archive))
        if failed:
            log.warn(f"  {len(failed)} slice(s) failed sha512 — par2 repair needed")
            self._repair(failed)
        else:
            log.ok(f"  All {len(paths)} slice(s) intact")
        for gen, _, files in copied:
            for path in files:
                path.replace(self.slices / path.name)
            self.unpacker.add(gen, {slice_number(path.name) or 0 for path in files})

    def _repair(self, failed: list[tuple[Path, DiscArchive]]):
        numbers = {slice_number(path.name) or 0 for path, _ in failed}
        mounted = self.source.reopen_current(disc_list(numbers))
        if mounted is None:
            sys.exit(1)
        try:
            for path, archive in failed:
                # The mountpoint can differ from the first time.
                folder = mounted / archive.rel_dir if archive.rel_dir else mounted
                if _repair_slice(path, folder):
                    continue
                log.error(f"  {path.name}: unrecoverable damage")
                log.warn(
                    f"  {path.name}: keeping as-is — files from this slice may "
                    f"be corrupt; will be listed in {CORRUPTED_FILES_NAME}"
                )
                self.unrepairable.append(path.name)
        finally:
            self.source.close_current()

    # ── What the user can do ────────────────────────────────────────────

    def _say_what_is_needed(self):
        if self.unpacker is None:
            return
        for _, gen in sorted(self.unpacker.generations.items()):
            if not gen.queue or gen.source is not None:
                continue
            prefix = f"Gen {gen.number}: " if len(self.unpacker.generations) > 1 else ""
            staged = self.unpacker.staged(gen)
            again = " again" if gen.read or gen.unpacking else ""
            if 1 in staged and gen.entries:
                needed, installed = (
                    ".".join(map(str, version))
                    for version in (dar.FORCE_FIRST_SLICE_VERSION, dar.installed_version())
                )
                log.warn(
                    f"{prefix}Skipping discs without the last disc needs dar {needed} "
                    f"(installed: {installed})"
                )
            elif not gen.entries and dar.has_last_slice(self.slices / gen.basename):
                log.info(f"{prefix}Disc 1 or the catalog is needed to read it")
            else:
                log.info(f"{prefix}Disc 1 or the last disc is needed{again} to read it")

    def _add_catalog(self, raw: str):
        assert self.unpacker is not None and self.record is not None
        number, basename, base = resolve_catalog(raw, self.record.chain)
        gen = self.unpacker.generation(number, basename)
        gen.catalog = base
        self.unpacker.open(gen)
        log.ok(f"{Path(raw).name} found")
        if gen.queue and gen.source is None:
            log.info(
                f"{Path(raw).name} was created with a dar older than 2.9.0: "
                f"disc 1 or the last disc is still needed"
            )

    def _enter_catalog(self):
        raw = styled_input("Catalog file: ").strip()
        if not raw:
            return
        try:
            self._add_catalog(raw)
        except ValueError as exc:
            log.error(str(exc))

    def _quit(self) -> int:
        if any(self.slices.glob("*.dar")):
            self._say_copies_stay()
        return 0

    def _say_copies_stay(self):
        log.info(f"The copied discs stay in {self.slices} and are used next time")

    # ── End ─────────────────────────────────────────────────────────────

    def _can_finish(self) -> bool:
        if self.unpacker is None:
            log.error(f"No {self.source.item_label.lower()}s processed")
            sys.exit(1)
        gens = self.unpacker.generations.values()
        blocked = [g for g in gens if g.queue and g.source is None]
        blocked = [g for g in blocked if 1 not in self.unpacker.staged(g)]
        if not blocked or len(blocked) < sum(bool(g.queue or g.unpacking or g.runs) for g in gens):
            return True
        log.warn("Nothing can be unpacked yet: disc 1, the last disc or the catalog is needed")
        if self.source.interactive:
            log.info("Insert one of the discs, press 'c' to enter the catalog or 'q' to quit")
        return False

    def _show(self, text: str):
        """Draw or clear the progress line of the unpacking."""
        if sys.stdout.isatty():
            sys.stdout.write(f"\r\033[K  {text}" if text else "\r\033[K")
            sys.stdout.flush()

    def _finish(self) -> int:
        unpacker = self.unpacker
        assert unpacker is not None and self.record is not None
        for gen in unpacker.generations.values():
            if gen.queue and gen.source is None and 1 in unpacker.staged(gen):
                unpacker.open_sequential(gen)
        while unpacker.is_busy():
            self._show(unpacker.status())
            time.sleep(0.1)
        self._show("")

        if unpacker.final_generation < unpacker.earlier and unpacker.has_files():
            newest = unpacker.earlier
            log.error(
                f"Output dir holds Gen {newest} of chain '{self.record.chain}'. Without its "
                f"catalog, older files would overwrite newer ones."
            )
            log.info(
                f"Insert disc 1 of Gen {newest} as well, or pass its catalog "
                f"({self.record.chain}-gen{newest}-catalog.0001.dar) via --catalog."
            )
            log.info(f"The unpacked files stay in {self.unpack} and are used next time")
            return 1

        if unpacker.final_generation < max(1, unpacker.earlier):
            log.info("Nothing to restore")
            remaining = unpacker.listed
        else:
            self._warn_about_gaps()
            log.info(f"Moving the files to {self.output}...")
            remaining = unpacker.move()
        corrupted = _write_corrupted(self.output, remaining.corrupted, self.unrepairable)
        missing = _write_missing(self.output, remaining)
        if unpacker.clean_up():
            self._say_copies_stay()
        shutil.rmtree(self.incoming, ignore_errors=True)
        for folder in (self.slices, self.unpack.parent):
            with contextlib.suppress(OSError):
                folder.rmdir()
        if self.work.name == WORK_FOLDER:
            with contextlib.suppress(OSError):
                self.work.rmdir()
        self._summarize(corrupted, missing, remaining)
        return 1 if remaining.missing or remaining.bare_folders or corrupted else 0

    def _warn_about_gaps(self):
        unpacker = self.unpacker
        assert unpacker is not None
        known = {n for n, gen in unpacker.generations.items() if gen.entries or gen.queue}
        gaps = set(range(1, unpacker.final_generation)) - known - set(unpacker.record.discs)
        if gaps:
            log.warn(
                f"Generation(s) {sorted(gaps)} of this chain were not collected. "
                f"Files saved only in those generations are missing, and "
                f"deletions/renames they recorded are not applied."
            )
        for number, gen in sorted(unpacker.generations.items()):
            if discs := unpacker.missing_discs(gen):
                log.warn(
                    f"Gen {number}: disc(s) {disc_list(discs)} were not supplied. "
                    f"Their files are listed in {MISSING_FILES_NAME}."
                )

    def _summarize(self, corrupted: Path | None, missing: Path | None, remaining: Listed):
        assert self.unpacker is not None and self.record is not None
        if corrupted is None and missing is None:
            log.ok("Extraction complete!")
        else:
            log.warn(
                f"Extraction finished incomplete: "
                f"{len(remaining.corrupted)} file(s) with bad CRC, "
                f"{len(self.unrepairable)} slice(s) unrepairable, "
                f"{len(remaining.missing)} file(s) not restored, "
                f"{len(remaining.bare_folders)} folder(s) without their attributes"
            )
        total = sum(
            path.stat().st_size
            for path in self.output.rglob("*")
            if path.is_file() and self.work not in path.parents
        )
        log.step("Restore complete")
        print(f"\n  Chain:        {self.record.chain}")
        print(f"  Generations:  {sorted(self.record.discs)}")
        print(f"  {self.source.item_label + 's:':<14}{self.discs}")
        print(f"  Output:       {self.output}")
        print(f"  Size:         {human_bytes(total)}")
        if corrupted is not None:
            print(f"  CORRUPT:      {corrupted}")
        if missing is not None:
            print(f"  MISSING:      {missing}")
        print()
