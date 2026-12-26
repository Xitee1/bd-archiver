import contextlib
import dataclasses
import itertools
import os
import re
import shutil
import stat
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from bd_archive.archive.checksums import verify_slice
from bd_archive.archive.dar_archive import (
    DiscArchive,
    dar_basename,
    find_disc_archives,
    parse_dar_filename,
    slice_number,
)
from bd_archive.archive.disc import (
    DiscIO,
    LoopMountError,
    UnmountError,
    log_mount_error,
    loop_mounted,
)
from bd_archive.archive.raw import RawDisc, find_raw_disc
from bd_archive.commands.extract_raw import extract_raw
from bd_archive.constants import (
    CORRUPTED_FILES_NAME,
    EXTRACT_MARKER_NAME,
    MISSING_FILES_NAME,
)
from bd_archive.shell.deps import check_deps
from bd_archive.shell.format import human_bytes
from bd_archive.tools import dar, par2
from bd_archive.tools import eject as eject_tool
from bd_archive.tools.optical import resolve_device
from bd_archive.tools.par2 import VerifyResult, is_par2_index
from bd_archive.ui.keypress import cbreak_stdin, read_keypress
from bd_archive.ui.logger import log
from bd_archive.ui.progress import Progress, copy_with_progress
from bd_archive.ui.prompts import prompt_disc, prompt_yn

SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧"
POLL_INTERVAL_S = 0.3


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


def _mount_with_prompt(dio: DiscIO, mount_dir: Path, prompt_msg: str) -> Path | None:
    while True:
        prompt_disc(prompt_msg, dio.device)
        mounted, mount_err = dio.mount(mount_dir)
        if mounted is not None:
            return mounted
        log_mount_error("Could not mount disc", mount_err)
        if not prompt_yn("Retry?"):
            return None


def _wait_for_next_disc(dio: DiscIO, mount_dir: Path) -> Path | None:
    """Poll drive + stdin until a disc is mountable or the user presses 'e'.

    Returns the mount path when a disc is detected and mounts cleanly.
    Returns None when the user pressed 'e' — caller should break the
    disc-collection loop and proceed to the extraction phase.
    """
    is_stdout_tty = sys.stdout.isatty()
    log.info("Waiting for the next disc... (press 'e' to extract all collected discs)")
    if not sys.stdin.isatty():
        log.warn("stdin not a TTY — send 'e' followed by a newline to finish collecting")

    frame = 0
    last_error = None
    try:
        with cbreak_stdin():
            while True:
                if is_stdout_tty:
                    sys.stdout.write(f"\r  {SPINNER_FRAMES[frame]} polling drive...")
                    sys.stdout.flush()
                    frame = (frame + 1) % len(SPINNER_FRAMES)

                key = read_keypress(POLL_INTERVAL_S)
                if key == "e":
                    return None

                # status None = the CDROM ioctl is unavailable (odd device,
                # missing permission) — fall back to blind mount attempts
                # so the wait can still complete.
                status = eject_tool.drive_status(dio.device)
                if status == eject_tool.CDS_DISC_OK or status is None:
                    if is_stdout_tty:
                        sys.stdout.write("\r\033[K")
                    mounted, err = dio.mount(mount_dir)
                    if mounted is not None:
                        return mounted
                    if isinstance(err, UnmountError) and err != last_error:
                        log_mount_error("Could not mount disc", err)
                    last_error = err
                else:
                    last_error = None
    finally:
        if is_stdout_tty:
            sys.stdout.write("\r\033[K")
            sys.stdout.flush()


class _DeviceSource:
    """Discs handed to us one at a time through a physical drive.

    The first disc waits at the classic press-Enter prompt so the user can
    read the header first; all further ones auto-detect. The set is open-ended —
    open_next() returns None only when the user pressed 'e'.
    """

    item_label = "Disc"

    def __init__(self, device: str):
        self.dio = DiscIO(device)
        self._mount_dir: Path | None = None
        self._mounted: Path | None = None

    def log_source(self):
        log.info(f"Device:   {self.dio.device}")

    def log_hint(self):
        log.info("Insert discs from any generation, in any order. The tool")
        log.info("detects generations from filenames and extracts the chain")
        log.info("in order at the end.")

    def _remember(self, mount_dir: Path, mounted: Path | None) -> Path | None:
        if mounted is None:
            with contextlib.suppress(OSError):
                mount_dir.rmdir()
            return None
        self._mount_dir, self._mounted = mount_dir, mounted
        return mounted

    def open_next(self, target: int) -> Path | None:
        mount_dir = Path(tempfile.mkdtemp(prefix="bd-mount-"))
        if target == 1:
            mounted = _mount_with_prompt(self.dio, mount_dir, "Insert a disc")
            if mounted is None:
                # User gave up on mounting the very first disc — nothing
                # was collected, so this is a failure, not a clean stop.
                self._remember(mount_dir, None)
                sys.exit(1)
        else:
            # None here = 'e' pressed → done collecting.
            mounted = _wait_for_next_disc(self.dio, mount_dir)
        return self._remember(mount_dir, mounted)

    def reopen_current(self, disc: str) -> Path | None:
        mount_dir = Path(tempfile.mkdtemp(prefix="bd-mount-"))
        mounted = _mount_with_prompt(self.dio, mount_dir, f"Re-insert disc {disc} for par2 repair")
        return self._remember(mount_dir, mounted)

    def close_current(self):
        if self._mounted is not None:
            self.dio.umount(self._mounted)
        if self._mount_dir is not None:
            with contextlib.suppress(OSError):
                self._mount_dir.rmdir()
        self._mounted = self._mount_dir = None
        self.dio.eject()


class _IsoSource:
    """A fixed list of disc folders or ISO images, opened one at a time.

    Same per-disc flow as a physical drive, minus the interaction: the
    set is known up front, so open_next() walks its own cursor and
    returns None once the list is exhausted. A failed image is fatal —
    the user named it explicitly, so silently skipping it would hide a
    typo or a truncated download.
    """

    item_label = "Input"

    def __init__(self, isos: list[Path]):
        self._isos = isos
        self._cursor = 0
        self._current: Path | None = None
        self._stack: contextlib.ExitStack | None = None

    def log_source(self):
        log.info(f"Inputs:   {len(self._isos)} disc folder(s) / ISO file(s)")
        for iso in self._isos:
            log.info(f"            {iso}")

    def log_hint(self):
        log.info("Reading from disc folders / ISO images. Generations are")
        log.info("detected from filenames and extracted in order at the end.")

    def _mount(self, iso: Path) -> Path:
        if iso.is_dir():
            return iso
        stack = contextlib.ExitStack()
        try:
            mounted = stack.enter_context(loop_mounted(iso, prefix="bd-extract-"))
        except LoopMountError as e:
            stack.close()
            log.error(str(e))
            sys.exit(1)
        self._stack = stack
        return mounted

    def open_next(self, target: int) -> Path | None:
        if self._cursor >= len(self._isos):
            return None
        iso = self._isos[self._cursor]
        self._cursor += 1
        self._current = iso
        log.info(f"Input {self._cursor}/{len(self._isos)}: {iso.name}")
        return self._mount(iso)

    def reopen_current(self, disc: str) -> Path | None:
        assert self._current is not None
        log.info(f"Re-mounting {self._current.name} for par2 repair")
        return self._mount(self._current)

    def close_current(self):
        if self._stack is not None:
            self._stack.close()
            self._stack = None


def _resolve_iso_paths(raw_paths: list[str]) -> list[Path]:
    """Expand local input arguments into an ordered list of folders/images.

    A create run's `discs_...` folder expands to its disc folders or
    `disc_*.iso` in lexical (= numerical, they are zero-padded) order.
    Files are taken as given. Duplicates are dropped so an accidental
    `-i discs_... discs_.../disc_0001.iso` doesn't process an image
    twice.
    """
    resolved: list[Path] = []
    seen: set[Path] = set()
    for raw in raw_paths:
        p = Path(raw)
        if p.is_dir():
            if find_raw_disc(p) or find_disc_archives(p):
                found = [p]
            else:
                folders = sorted(d for d in p.glob("disc_*") if d.is_dir())
                images = sorted(p.glob("disc_*.iso"))
                if folders and images:
                    log.error(f"Both disc folders and images found in {p}; select one set")
                    sys.exit(1)
                found = folders or images
            if not found:
                log.error(
                    f"No disc folders or disc_*.iso found in {p}; "
                    "use the discs_... folder that create reported"
                )
                sys.exit(1)
        elif p.is_file():
            found = [p]
        else:
            log.error(f"--iso path does not exist: {p}")
            sys.exit(1)
        for iso in found:
            key = iso.resolve()
            if key not in seen:
                seen.add(key)
                resolved.append(iso)
    return resolved


def _disc_number(archive: DiscArchive) -> str:
    """Number of the disc within its archive, which is that of its slice."""
    return ", ".join(map(str, _staged_slice_numbers(archive.directory, archive.basename)))


def _copy_disc_data(
    disc_dir: Path, disc_basename: str, staging: Path, catalog_verified: bool
) -> list[Path]:
    """Copy slices + sha512 sidecars (and the catalog of this disc's
    generation, if not yet verified) from one archive's directory on
    disc (its top-level folder, or the disc root on legacy flat discs)
    to staging. par2 files are NOT copied — fetched lazily on damage.

    Returns the list of slice paths in staging that came from this disc.
    """
    catalog_basename = f"{disc_basename}-catalog"
    if not catalog_verified:
        for cat in disc_dir.glob(f"{catalog_basename}.*.dar"):
            dest = staging / cat.name
            if not dest.exists():
                copy_with_progress(cat, dest, label=f"copy {cat.name}")
        for cat_hash in disc_dir.glob(f"{catalog_basename}.*.dar.sha512"):
            dest = staging / cat_hash.name
            if not dest.exists():
                copy_with_progress(cat_hash, dest)

    slices = sorted(
        p for p in disc_dir.glob(f"{disc_basename}.[0-9]*.dar") if "-catalog" not in p.name
    )
    copied: list[Path] = []
    for sp in slices:
        dest = staging / sp.name
        if dest.exists():
            log.info(f"  {sp.name} already in staging — skipping copy")
            copied.append(dest)
            continue
        copy_with_progress(sp, dest, label=f"copy {sp.name}")
        sha = sp.parent / f"{sp.name}.sha512"
        if sha.exists():
            copy_with_progress(sha, staging / sha.name)
        copied.append(dest)
    return copied


def _verify_catalog_on_staging(staging: Path, catalog_basename: str) -> bool:
    """Verify every catalog slice currently in staging for one generation.
    Drop any that fail sha512 so the next disc carrying them can refetch.

    Returns True only when every present slice verified — a single pass
    flags every corrupt slice (no early return), so multi-slice catalogs
    converge in one fewer disc-iteration than a 'stop at first failure'
    variant would.
    """
    catalog_files = sorted(staging.glob(f"{catalog_basename}.*.dar"))
    if not catalog_files:
        return False
    all_ok = True
    for cf in catalog_files:
        if not verify_slice(cf):
            log.warn(f"Catalog: {cf.name} failed sha512 — discarding, will retry from next disc")
            cf.unlink(missing_ok=True)
            (staging / f"{cf.name}.sha512").unlink(missing_ok=True)
            all_ok = False
    if all_ok:
        log.ok(f"Catalog verified ({len(catalog_files)} slice(s))")
    return all_ok


def _repair_slice(slice_path: Path, disc_dir: Path, staging: Path) -> bool:
    """Fetch par2 for one slice from its directory on a mounted disc,
    attempt repair, re-verify via sha512. Returns True on success."""
    name = slice_path.name
    par2_files = sorted(disc_dir.glob(f"{name}.*par2"))
    if not par2_files:
        log.error(f"  {name}: no par2 files found on disc")
        return False
    log.info(f"  Fetching par2 ({len(par2_files)} file(s))...")
    for pf in par2_files:
        copy_with_progress(pf, staging / pf.name, label=f"copy {pf.name}")

    idx_candidates = [staging / pf.name for pf in par2_files if is_par2_index(staging / pf.name)]
    if not idx_candidates:
        log.error(f"  {name}: no par2 index file present")
        return False
    par2_idx = idx_candidates[0]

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


def _cleanup_par2(staging: Path):
    for pf in staging.glob("*.par2"):
        pf.unlink(missing_ok=True)


@dataclass(frozen=True)
class _GenPlan:
    """How one generation of the chain gets handed to dar.

    `slice_numbers` is what actually made it into staging. A set that
    starts at 1 without gaps can be read sequentially (dar's tape mode,
    independent of the catalog); anything else needs random access,
    which restores from any subset of slices that includes the last one,
    or the first one with `force_first_slice` — that is what makes
    single-disc restores possible. Random access reads the isolated
    catalog when `catalog_base` is set, otherwise the catalog at the end
    of the archive, which can span several slices.
    """

    generation: int
    basename: str
    catalog_base: Path | None
    slice_numbers: list[int]
    sequential: bool
    has_last_slice: bool = True
    force_first_slice: bool = False

    @property
    def gaps(self) -> list[int]:
        """Slice numbers missing below the highest staged one. Slices
        past that are invisible to us — only the catalog knows how many
        there are."""
        if not self.slice_numbers:
            return []
        return sorted(set(range(1, self.slice_numbers[-1])) - set(self.slice_numbers))

    @property
    def fallback_sequential(self) -> bool:
        """Random access fails as a whole when dar cannot open the
        archive: the slice with the layout is absent, or one holding the
        archive's own catalog. With slice 1 staged, sequential read
        still restores everything before the first gap."""
        return not self.sequential and 1 in self.slice_numbers


def _staged_slice_numbers(staging: Path, basename: str) -> list[int]:
    nums = [
        n
        for p in staging.glob(f"{basename}.[0-9]*.dar")
        if "-catalog" not in p.name and (n := slice_number(p.name)) is not None
    ]
    return sorted(nums)


def _resolve_catalog_args(raw_paths: list[str] | None, chain_name: str) -> dict[int, Path]:
    """Map --catalog arguments to ``{generation: catalog basename}``.

    Takes the isolated catalog slice files `create` persists in its
    output directory (``<name>-gen<N>-catalog.0001.dar``) and strips the slice
    suffix, since that is what dar's -A wants. Rejects files belonging
    to another chain — restoring with a foreign catalog would produce
    nonsense rather than an error.
    """
    catalogs: dict[int, Path] = {}
    for raw in raw_paths or []:
        path = Path(raw)
        if not path.is_file():
            log.error(f"--catalog file does not exist: {path}")
            sys.exit(1)
        parsed = parse_dar_filename(path.name)
        if parsed is None or not parsed[2]:
            log.error(
                f"--catalog must point to a dar catalog slice "
                f"(<name>[-gen<N>]-catalog.NNNN.dar); got '{path.name}'"
            )
            sys.exit(1)
        name, gen, _ = parsed
        if name != chain_name:
            log.error(
                f"--catalog '{path.name}' belongs to chain '{name}', "
                f"but this restore is for '{chain_name}'."
            )
            sys.exit(1)
        catalogs[gen] = path.parent / dar_basename(path.name)
    return catalogs


def _plan_generation(
    gen: int, basename: str, staging: Path, external_catalogs: dict[int, Path]
) -> _GenPlan:
    """Pick catalog source and read mode for one generation."""
    catalog_basename = f"{basename}-catalog"
    staged_catalog = staging / catalog_basename
    catalog_base: Path | None = None
    if any(staging.glob(f"{catalog_basename}.*.dar")):
        catalog_base = staged_catalog
    elif gen in external_catalogs:
        catalog_base = external_catalogs[gen]

    nums = _staged_slice_numbers(staging, basename)
    # Contiguous from slice 1: sequential read works and stays the
    # default — it does not depend on the catalog being usable. Anything
    # else uses random access, with the archive's own catalog when no
    # isolated one is available.
    contiguous = nums == list(range(1, len(nums) + 1))
    if contiguous or dar.has_last_slice(staging / basename):
        return _GenPlan(gen, basename, catalog_base, nums, contiguous)
    # dar reads the slice layout from the first slice instead, but only
    # together with an isolated catalog.
    force_first = (
        1 in nums
        and catalog_base is not None
        and dar.installed_version() >= dar.FORCE_FIRST_SLICE_VERSION
    )
    return _GenPlan(gen, basename, catalog_base, nums, False, False, force_first)


def _confirm_partial_sets(plans: dict[int, _GenPlan], staging: Path, ask: bool) -> bool:
    """Warn about generations whose slice set has holes and, with `ask`,
    ask once.

    Returns False when the user declines. A complete set (the normal
    case) produces no output at all.
    """
    partial = [p for p in plans.values() if p.gaps]
    if not partial:
        return True

    for plan in partial:
        log.warn(
            f"Gen {plan.generation}: slice(s) {plan.gaps} were not supplied "
            f"(staged: {plan.slice_numbers})."
        )
        # A gap always means random access (see _plan_generation).
        if not plan.has_last_slice and not plan.force_first_slice:
            if 1 not in plan.slice_numbers:
                log.info("  Disc 1 or the last disc is needed to read it.")
            elif plan.catalog_base is None:
                log.info(
                    "  Skipping discs without the last disc needs the isolated catalog; "
                    "pass it via --catalog."
                )
            else:
                needed, installed = (
                    ".".join(map(str, version))
                    for version in (dar.FORCE_FIRST_SLICE_VERSION, dar.installed_version())
                )
                log.info(
                    f"  Skipping discs without the last disc needs dar {needed} "
                    f"(installed: {installed})."
                )
            if plan.fallback_sequential:
                log.info(f"  Restoring slices 1-{plan.gaps[0] - 1} by sequential read instead.")
            else:
                log.info("  Nothing can be restored.")
        elif plan.catalog_base is not None:
            log.info(
                "  Restoring the files stored on the supplied slices with the isolated "
                f"catalog. The rest is listed in {MISSING_FILES_NAME}."
            )
        else:
            log.info(
                "  Restoring the files stored on the supplied slices with the catalog "
                "at the end of the archive. This needs every disc holding part of that "
                f"catalog. The rest is listed in {MISSING_FILES_NAME}."
            )
            if plan.fallback_sequential:
                log.info(
                    f"  If dar cannot open the archive this way, extract falls back to "
                    f"sequential read of slices 1-{plan.gaps[0] - 1}."
                )
            else:
                log.info(
                    "  If dar cannot open the archive this way, nothing can be restored; "
                    "pass the isolated catalog via --catalog."
                )

    if ask and not prompt_yn("Restore from the incomplete slice set?", default_yes=False):
        log.info(f"Slices remain in: {staging}")
        log.info("Re-run extract and supply the missing disc(s) as well.")
        return False
    return True


def _extract_generation(
    plan: _GenPlan, staging: Path, output_dir: Path, **selection
) -> tuple[dar.ExtractResult, bool]:
    """Run dar for one generation; returns the result and whether it
    came from sequential read.

    Random access aborts before writing anything when dar cannot open
    the archive. With slice 1 staged the generation is then rerun
    sequentially, so a partial set never restores less than its prefix.

    Always overwrite (-wa): later generations carry newer file contents
    than earlier ones. Without -wa, dar's overwrite prompt gets
    auto-answered negatively (no terminal) and silently keeps the old
    bytes. Files of an earlier run are kept away from this, see
    _extract_into_earlier(), which limits dar through `selection`.
    """
    res = dar.extract(
        staging / plan.basename,
        output_dir,
        catalog_base=plan.catalog_base,
        overwrite=True,
        sequential=plan.sequential,
        force_first_slice=plan.force_first_slice,
        **selection,
    )
    if res.missing_slice is None or not plan.fallback_sequential:
        return res, plan.sequential
    if res.missing_slice == dar.LAST_SLICE:
        log.warn(
            f"Gen {plan.generation}: the last disc of the set was not supplied; "
            f"falling back to sequential read."
        )
    else:
        log.warn(
            f"Gen {plan.generation}: {res.missing_slice} holds part of the catalog at the "
            f"end of the archive and was not supplied; falling back to sequential read."
        )
    res = dar.extract(
        staging / plan.basename,
        output_dir,
        catalog_base=plan.catalog_base,
        overwrite=True,
        sequential=True,
        **selection,
    )
    return res, True


def _could_not_open(res: dar.ExtractResult, sequential: bool) -> bool:
    """Random access gives up on a missing slice only before it writes
    anything, while opening the archive."""
    return res.missing_slice is not None and not sequential


def _is_complete(path: Path, entry: dar.CatalogEntry) -> bool:
    """True if `path` is what the catalog describes.

    dar sets the mtime of a file last, after its data passed the CRC check
    and its attributes were restored. A file cut off at a missing slice
    keeps the time it was written.
    """
    try:
        st = path.lstat()
    except OSError:
        return False
    if stat.filemode(st.st_mode)[0] != entry.mode[:1]:
        return False
    if entry.is_folder:
        return True
    same_size = not stat.S_ISREG(st.st_mode) or st.st_size == entry.size
    return same_size and time.ctime(st.st_mtime_ns // 10**9) == entry.mtime


@dataclass(frozen=True)
class _Earlier:
    """The output of earlier runs, compared with the catalogs of this one.

    `final` holds the newest known entry of every path and its generation.
    A complete catalog describes every path of its generation; if the
    newest one is complete (`fully_known`), all other paths were deleted.
    `report` holds the lists of the last missing-files.txt.
    """

    output_dir: Path
    entries: dict[int, dict[str, dar.CatalogEntry]]
    final: dict[str, tuple[int, dar.CatalogEntry]]
    fully_known: bool
    report: dict[str, list[str]]

    def _is_outdated(self, gen: int, path: str) -> bool:
        """True if a newer generation changed or deleted what `gen` has."""
        entry = self.entries[gen][path]
        final_gen, final = self.final.get(path, (gen + 1, dar.CatalogEntry(removed=True)))
        if final_gen == gen:
            return False
        if entry.removed:
            return not final.removed
        if entry.is_folder:
            return not final.is_folder
        return final.has_data or (final.mode[:1], final.size, final.mtime) != (
            entry.mode[:1],
            entry.size,
            entry.mtime,
        )

    def select(self, gen: int) -> tuple[list[str], list[str]]:
        """Paths of a generation that replace an existing file, and paths dar
        must leave alone."""
        replace: list[str] = []
        leave: list[str] = []
        for path, entry in self.entries[gen].items():
            target = self.output_dir / path
            exists = os.path.lexists(target)
            if self._is_outdated(gen, path):
                leave.append(path)
            elif entry.removed or entry.is_folder:
                continue
            elif entry.has_data:
                if exists and (target.is_symlink() or not target.is_dir()):
                    replace.append(path)
            elif not exists:
                # dar fails to change the permissions of a missing file.
                leave.append(path)
        return replace, leave

    def missing(
        self, skipped: list[str], bare_folders: list[str], corrupted: set[str], all_read: bool
    ) -> tuple[list[str], list[str]]:
        """Files and folders for missing-files.txt after this run.

        The attributes of existing folders are only certain after a run
        that read every disc (`all_read`), so listed folders stay listed.
        """
        unread = set(skipped)
        files = [
            path
            for path, (_, entry) in self.final.items()
            if not entry.removed
            and path not in corrupted
            and (path in unread or not _is_complete(self.output_dir / path, entry))
        ]
        # A folder that is absent because of the files in it is not listed.
        parents = {str(parent) for path in files for parent in Path(path).parents}
        files = [path for path in files if path not in parents]
        folders = list(bare_folders)
        if not all_read:
            folders += [
                path
                for path in self.report["folder"]
                if path not in folders and (path in self.final or not self.fully_known)
            ]
        if not self.fully_known:
            unknown = dict.fromkeys([*skipped, *self.report["file"]])
            files += [path for path in unknown if path not in self.final]
        return files, folders


def _list_generation(plan: _GenPlan, staging: Path) -> tuple[dict[str, dar.CatalogEntry], bool]:
    """Entries of a generation, and whether these are all. Without a readable
    catalog only those before the first missing slice are known."""
    archive = staging / plan.basename
    for base in (plan.catalog_base, archive):
        if base is not None:
            entries, complete = dar.list_entries(base)
            if complete:
                return entries, True
    if 1 not in plan.slice_numbers:
        return {}, False
    return dar.list_entries(archive, sequential=True)


def _compare_with_earlier(
    output_dir: Path,
    marker: "_Marker",
    plans: dict[int, _GenPlan],
    catalogs: dict[int, Path],
    staging: Path,
) -> _Earlier:
    """Read the catalogs for a run into the output of earlier ones.

    The catalog of the newest generation restored so far tells which files
    of an older one are outdated. Without it the run stops before anything
    is changed.
    """
    newest = marker.generation
    entries: dict[int, dict[str, dar.CatalogEntry]] = {}
    known = 0
    for gen in sorted({*plans, *catalogs}):
        if gen in plans:
            entries[gen], complete = _list_generation(plans[gen], staging)
        elif newest is None or gen <= max(newest, *plans):
            entries[gen], complete = dar.list_entries(catalogs[gen])
        else:
            continue
        if complete:
            known = gen
    if newest is not None and min(plans) < newest and known < newest:
        log.error(
            f"Output dir holds Gen {newest} of chain '{marker.chain}'. Without its catalog, "
            f"older files would overwrite newer ones."
        )
        log.info(
            f"Insert disc 1 of Gen {newest} as well, or pass its catalog "
            f"({marker.chain}-gen{newest}-catalog.0001.dar) via --catalog."
        )
        log.info(f"Slices remain in: {staging}")
        sys.exit(1)
    final: dict[str, tuple[int, dar.CatalogEntry]] = {}
    for gen, listed in entries.items():
        if gen >= known:
            final |= {path: (gen, entry) for path, entry in listed.items()}
    report = _read_missing_report(output_dir)
    return _Earlier(output_dir, entries, final, known == max(entries), report)


@contextlib.contextmanager
def _writable_folders(earlier: _Earlier):
    """Keep existing folders writable while dar fills them. Afterwards they
    get their permissions and times back, unless dar set the final ones."""
    before: list[tuple[Path, dar.CatalogEntry, os.stat_result]] = []
    try:
        for path, (_, entry) in earlier.final.items():
            folder = earlier.output_dir / path
            if entry.is_folder and folder.is_dir() and not folder.is_symlink():
                old = folder.stat()
                before.append((folder, entry, old))
                if old.st_mode & stat.S_IRWXU != stat.S_IRWXU:
                    folder.chmod(stat.S_IMODE(old.st_mode) | stat.S_IRWXU)
        yield
    finally:
        for folder, entry, old in reversed(before):
            if not folder.is_dir():
                continue
            now = folder.stat()
            if (stat.filemode(now.st_mode), time.ctime(now.st_mtime_ns // 10**9)) != (
                entry.mode,
                entry.mtime,
            ):
                folder.chmod(stat.S_IMODE(old.st_mode))
                os.utime(folder, ns=(old.st_atime_ns, old.st_mtime_ns))


def _remove_tree(folder: Path) -> None:
    """Delete a folder tree, including read-only folders."""
    for parent, _, _ in os.walk(folder):
        os.chmod(parent, stat.S_IRWXU)
    if folder.exists():
        shutil.rmtree(folder)


def _replace_files(
    plan: _GenPlan, staging: Path, earlier: _Earlier, paths: list[str], only: Path
) -> tuple[dar.ExtractResult, bool, set[str]]:
    """Restore files that exist into a folder on the same filesystem and move
    each into place as soon as it is complete. That needs no more extra
    space than about the largest file. Also returns the replaced paths."""
    entries = earlier.entries[plan.generation]
    folder = earlier.output_dir.resolve() / _REPLACE_DIR
    by_name = {str(folder / path): path for path in paths}
    replaced: set[str] = set()
    announced: list[str] = []

    def move(path: str):
        source = folder / path
        if _is_complete(source, entries[path]):
            source.parent.chmod(stat.S_IRWXU)
            source.replace(earlier.output_dir / path)
            replaced.add(path)

    def move_previous(name: str):
        path = by_name.get(announced.pop()) if announced else None
        announced.append(name)
        # Hard links need the file they refer to until the end.
        if path is not None and not entries[path].hard_link:
            move(path)

    _remove_tree(folder)
    folder.mkdir(parents=True)
    try:
        res, sequential = _extract_generation(
            plan, staging, folder, only=only, on_restoring=move_previous
        )
        for path in paths:
            if path not in replaced:
                move(path)
    finally:
        _remove_tree(folder)
        with contextlib.suppress(OSError):
            folder.parent.rmdir()
    log.info(
        f"Gen {plan.generation}: {len(replaced)} existing file(s) replaced, "
        f"{len(paths) - len(replaced)} left as they are"
    )
    return res, sequential, replaced


def _extract_into_earlier(
    plan: _GenPlan, staging: Path, earlier: _Earlier
) -> tuple[dar.ExtractResult, bool]:
    """Run dar for one generation on top of what earlier runs restored.

    dar deletes an existing file before it looks for the slice with the new
    content, so files that exist take the detour of _replace_files().
    Everything else goes straight into the output.
    """
    output_dir, entries = earlier.output_dir, earlier.entries[plan.generation]
    replace, leave = earlier.select(plan.generation)
    incomplete: list[str] = []
    with tempfile.TemporaryDirectory() as lists, _writable_folders(earlier):
        listed = Path(lists) / "paths"
        if replace:
            listed.write_text("\n".join(replace) + "\n", errors="surrogateescape")
            res, sequential, replaced = _replace_files(plan, staging, earlier, replace, listed)
            if _could_not_open(res, sequential) or (res.returncode and not res.missing_slice):
                return res, sequential
            plan = dataclasses.replace(plan, sequential=sequential)
            incomplete = [
                str(output_dir / path)
                for path in replace
                if path not in replaced and not _is_complete(output_dir / path, entries[path])
            ]
        skip = [*replace, *leave]
        listed.write_text("\n".join(skip) + "\n", errors="surrogateescape")
        res, sequential = _extract_generation(
            plan, staging, output_dir, skip=listed if skip else None
        )
    res.skipped += incomplete
    return res, sequential


def _output_relative(raw: str, output_dir: Path) -> str:
    """Path dar printed, relative to the output dir (unchanged if outside)."""
    try:
        return str(Path(raw).resolve().relative_to(output_dir.resolve()))
    except ValueError:
        return raw


def _files_below(folders: list[str], catalog_base: Path | None, output_dir: Path) -> list[str]:
    """Name the files of folders dar left out as a whole. A folder without
    files, or without a catalog to look them up, is named itself."""
    if not folders:
        return []
    saved = dar.list_saved_files(catalog_base) if catalog_base is not None else []
    reported: list[str] = []
    for folder in (_output_relative(f, output_dir) for f in folders):
        reported += [f for f in saved if f.startswith(f"{folder}/")] or [folder]
    return reported


def _cleanup_skipped(
    skipped: list[str], output_dir: Path, entries: dict[str, dar.CatalogEntry] | None = None
) -> list[str]:
    """Remove the 0-byte placeholders dar leaves for files whose slice
    was absent, and return their paths relative to the output dir.

    dar creates the inode before it discovers it cannot fill it, so a
    partial restore otherwise looks complete while consisting of empty
    files — dangerous if the result is backed up again. Anything that
    is not empty is kept (it holds data from an earlier generation) and
    still reported. So are files the catalog `entries` describe as empty.
    """
    reported: list[str] = []
    out_resolved = output_dir.resolve()
    for raw in skipped:
        path = Path(raw)
        try:
            rel = str(path.resolve().relative_to(out_resolved))
        except ValueError:
            # Outside the output dir — never touch it, just report.
            reported.append(raw)
            continue
        reported.append(rel)
        if entries and rel in entries and _is_complete(path, entries[rel]):
            continue
        with contextlib.suppress(OSError):
            if path.is_file() and path.stat().st_size == 0:
                _unlink_keeping_folder(path)
    return reported


def _unlink_keeping_folder(path: Path) -> None:
    """Delete a file, also from a read-only folder, and leave the folder's
    restored permissions and times as they are."""
    folder = path.parent
    before = folder.stat()
    folder.chmod(stat.S_IMODE(before.st_mode) | stat.S_IWUSR)
    try:
        path.unlink()
    finally:
        folder.chmod(stat.S_IMODE(before.st_mode))
        os.utime(folder, ns=(before.st_atime_ns, before.st_mtime_ns))


# Under the output dir, because a move has to stay on one filesystem.
_REPLACE_DIR = ".bd-archive-work/replace"

_CORRUPTED_REPORT_HEADER = "# bd-archive: corrupted-files manifest"
_MISSING_REPORT_HEADER = "# bd-archive: missing-files manifest"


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
        path.write_text("\n".join([header, *body]) + "\n")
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


_FOLDERS_NOTE = [
    "# These folders exist in the output with their permissions and",
    "# times. Their extended attributes, ACLs and chattr flags are on",
    "# a slice that was not supplied.",
]
_REPORT_SECTION_RE = re.compile(r"## (\d+) (generation|file|folder)\(s\) ")


def _read_missing_report(output_dir: Path) -> dict[str, list[str]]:
    """The lists of the report an earlier run left, by kind of section."""
    report: dict[str, list[str]] = {"generation": [], "file": [], "folder": []}
    for path in _report_candidates(output_dir, MISSING_FILES_NAME):
        if not _is_own_report(path, _MISSING_REPORT_HEADER):
            continue
        lines = iter(path.read_text(errors="replace").split("\n"))
        for line in lines:
            if m := _REPORT_SECTION_RE.match(line):
                note = _FOLDERS_NOTE if m[2] == "folder" else []
                section = list(itertools.islice(lines, len(note) + int(m[1])))
                report[m[2]] = section[len(note) :]
        break
    return report


@dataclass(frozen=True)
class _Marker:
    """Content of the marker file: the chain, and the newest generation
    restored so far (unknown in markers of older versions)."""

    chain: str
    generation: int | None = None

    @classmethod
    def read(cls, output_dir: Path) -> "_Marker | None":
        path = output_dir / EXTRACT_MARKER_NAME
        lines = path.read_text().split("\n") if path.exists() else []
        if not lines or not lines[0].strip():
            return None
        m = re.fullmatch(r"generation (\d+)", lines[1].strip()) if len(lines) > 1 else None
        return cls(lines[0].strip(), int(m[1]) if m else None)

    def write(self, output_dir: Path):
        text = f"{self.chain}\n"
        if self.generation is not None:
            text += f"generation {self.generation}\n"
        (output_dir / EXTRACT_MARKER_NAME).write_text(text)


def _restored_content(output_dir: Path, work_dir: Path) -> list[Path]:
    """Entries of the output dir that this tool did not add for itself."""
    own = (
        CORRUPTED_FILES_NAME,
        MISSING_FILES_NAME,
        EXTRACT_MARKER_NAME,
        Path(_REPLACE_DIR).parts[0],
    )
    return [
        e for e in output_dir.iterdir() if e.name not in own and e.resolve() != work_dir.resolve()
    ]


def _check_output_dir(output_dir: Path, work_dir: Path) -> _Marker | None:
    """Refuse to extract into a directory holding foreign data.

    dar runs with -wa (always overwrite), so any colliding file in the
    output dir would be silently replaced. The only non-empty dir that
    is safe to write into is a previous extract of the same chain (the
    documented repair/resume path) — identified by the marker file this
    tool drops on every run. Returns the marker, or None when the dir is
    fresh; the chain match itself happens once the first disc reveals
    which chain this run restores.
    """
    if (output_dir / EXTRACT_MARKER_NAME).exists():
        return _Marker.read(output_dir)
    foreign = _restored_content(output_dir, work_dir)
    if foreign:
        log.error(f"Output dir {output_dir} already contains data (e.g. '{foreign[0].name}').")
        log.info("Extraction overwrites colliding files — refusing to restore into")
        log.info("a directory holding foreign data. Choose an empty -o directory.")
        log.info(
            f"(To resume a pre-existing extract made with an older version, create "
            f"'{EXTRACT_MARKER_NAME}' in it containing the chain name.)"
        )
        sys.exit(1)
    return None


def _extract_raw_discs(source: _DeviceSource | _IsoSource, disc: RawDisc, output_dir: Path):
    """Copy the opened raw disc, and all further ones if the inputs are known up front."""
    intact = True
    number = 1
    while True:
        try:
            intact &= extract_raw(disc, output_dir, number)
        except OSError as exc:
            raise ValueError(f"Copying stopped: {exc}") from exc
        finally:
            sys.stdout.flush()  # an error follows on the other stream
            source.close_current()
        number += 1
        mounted = source.open_next(number) if isinstance(source, _IsoSource) else None
        if mounted is None:
            break
        found = find_raw_disc(mounted)
        if found is None:
            source.close_current()
            raise ValueError("Raw and DAR discs cannot be extracted together")
        disc = found
    if not intact:
        sys.exit(1)


def cmd_extract(args):
    # Resolve the disc source first: bad --iso paths and a failed drive
    # detection abort here, before the output dir exists.
    source: _DeviceSource | _IsoSource
    if args.iso:
        inputs = _resolve_iso_paths(args.iso)
        if any(p.is_file() for p in inputs):
            check_deps("udisksctl")
        source = _IsoSource(inputs)
    else:
        source = _DeviceSource(resolve_device(args.device))

    output_dir = Path(args.output)

    workdir_is_default = args.workdir is None
    work_dir = Path(args.workdir) if args.workdir else output_dir / ".bd-archive-work"
    if args.iso:
        for folder in (p.resolve() for p in inputs if p.is_dir()):
            for destination in (output_dir.resolve(), work_dir.resolve()):
                if destination.is_relative_to(folder) or folder.is_relative_to(destination):
                    raise ValueError(
                        f"Disc input and output/workdir must not overlap: {folder} / {destination}"
                    )
    output_dir.mkdir(parents=True, exist_ok=True)

    log.step("Restore from discs")
    source.log_source()
    log.info(f"Output:   {output_dir}")

    # The first disc decides between copying raw discs and restoring DAR archives.
    first_disc = source.open_next(1)
    try:
        raw_disc = find_raw_disc(first_disc) if first_disc is not None else None
        if raw_disc is None:
            check_deps("dar", "par2")
            # Guard before anything (incl. staging) is created in the output dir:
            # a refused run must not leave litter in a directory we don't own.
            marker = _check_output_dir(output_dir, work_dir)
            marker_chain = marker.chain if marker else None
            has_content = bool(_restored_content(output_dir, work_dir))
    except BaseException:
        source.close_current()
        raise
    if raw_disc is not None:
        _extract_raw_discs(source, raw_disc, output_dir)
        return

    staging = work_dir / "slices"
    staging.mkdir(parents=True, exist_ok=True)
    log.info(f"Staging:  {staging}")
    source.log_hint()

    # Per-generation state. Catalog verification and dar basename live
    # under each gen because the chain may mix legacy (gen 1 without
    # -gen<N> suffix) and new-format generations.
    chain_name: str | None = None
    catalogs_verified: dict[int, bool] = {}
    gen_basenames: dict[int, str] = {}
    unrepairable_slices: list[str] = []
    disc_num = 0

    while True:
        target = disc_num + 1

        # ── 1. Mount disc ─────────────────────────────────────────────────
        # None = the source is done handing out discs ('e' pressed on a
        # drive, list exhausted on --iso) → proceed to extraction.
        mounted = first_disc if first_disc is not None else source.open_next(target)
        first_disc = None
        if mounted is None:
            break

        try:
            # Detect every archive on the disc: per-archive top-level
            # folders on v1.1+ discs, slice files at the root on legacy
            # flat discs. A packed (shared) disc carries several.
            archives = find_disc_archives(mounted)
            if not archives:
                log.error(f"No dar files found on this {source.item_label.lower()} — skipping")
                continue

            if chain_name is None:
                names = sorted({a.chain_name for a in archives})
                if marker_chain is not None and marker_chain in names:
                    # Re-run into a previous extract of this chain (repair
                    # or resume) — adopt it without prompting, even on a
                    # packed disc carrying other chains.
                    chain_name = marker_chain
                    log.info(f"Resuming previous extract of chain '{chain_name}'")
                else:
                    chain_name = names[0] if len(names) == 1 else _prompt_chain(names)
                if marker_chain is not None and chain_name != marker_chain:
                    log.error(
                        f"Output dir holds a previous extract of chain "
                        f"'{marker_chain}', but this disc carries '{chain_name}'."
                    )
                    log.info("Choose an empty -o directory for this chain.")
                    sys.exit(1)
                if marker is None:
                    marker = _Marker(chain_name)
                    marker.write(output_dir)
                log.info(f"Chain: {chain_name}")

            matching = [a for a in archives if a.chain_name == chain_name]
            foreign = sorted(a.basename for a in archives if a.chain_name != chain_name)
            if not matching:
                log.error(
                    f"Disc belongs to {', '.join(foreign)}, but this run is for "
                    f"chain '{chain_name}'. Eject and insert a matching disc."
                )
                continue
            if foreign:
                log.info(f"Ignoring foreign archive(s) on disc: {', '.join(foreign)}")

            disc_num = target

            # ── 2. Copy data (no par2) ────────────────────────────────────
            # A packed disc can hold several generations of this chain
            # (e.g. gen1's last disc + gen2's first disc) — stage each.
            # It is disc 1 of the newest.
            staged: list[tuple[DiscArchive, list[Path]]] = []
            disc = _disc_number(max(matching, key=lambda a: a.generation))
            for arc in matching:
                number = _disc_number(arc)
                log.info(f"Disc {number}: Gen {arc.generation} ({arc.basename})")
                gen_basenames.setdefault(arc.generation, arc.basename)
                log.info(f"Copying disc {number} ({arc.basename})...")
                copied = _copy_disc_data(
                    arc.directory,
                    arc.basename,
                    staging,
                    catalogs_verified.get(arc.generation, False),
                )
                log.ok(f"  {len(copied)} slice(s) staged")
                staged.append((arc, copied))
        finally:
            source.close_current()

        # ── 3. Verify catalogs for generations that just landed ──────────
        for arc, _ in staged:
            if not catalogs_verified.get(arc.generation, False):
                log.info(f"Verifying Gen {arc.generation} catalog on staging...")
                if _verify_catalog_on_staging(staging, f"{arc.basename}-catalog"):
                    catalogs_verified[arc.generation] = True

        # ── 4. Verify slices on staging via sha512 ───────────────────────
        log.info(f"Verifying disc {disc} slices on staging...")
        failed: list[tuple[Path, DiscArchive]] = []
        n_copied = 0
        for arc, copied in staged:
            n_copied += len(copied)
            for sp in copied:
                with Progress(f"sha512 {sp.name}", sp.stat().st_size) as p:
                    if not verify_slice(sp, progress=p.advance):
                        failed.append((sp, arc))
        if not failed:
            log.ok(f"  All {n_copied} slice(s) intact")
        else:
            log.warn(f"  {len(failed)} slice(s) failed sha512 — par2 repair needed")

        # ── 5. Damage path: re-mount disc, fetch par2, repair ────────────
        if failed:
            mounted = source.reopen_current(disc)
            if mounted is None:
                sys.exit(1)
            try:
                for sp, arc in failed:
                    # Re-resolve the archive's directory on the fresh
                    # mount — the mountpoint path differs per mount.
                    src_dir = mounted / arc.rel_dir if arc.rel_dir else mounted
                    if _repair_slice(sp, src_dir, staging):
                        continue
                    log.error(f"  {sp.name}: unrecoverable damage")
                    log.warn(
                        f"  {sp.name}: keeping as-is — files from this slice may "
                        f"be corrupt; will be listed in corrupted-files.txt"
                    )
                    unrepairable_slices.append(sp.name)
            finally:
                source.close_current()
            _cleanup_par2(staging)

        # Report current chain collection state.
        gens_collected = sorted(gen_basenames)
        log.info(f"Chain so far: Gen {gens_collected} ({disc_num} disc(s) total)")
        if isinstance(source, _DeviceSource):
            for gen, basename in sorted(gen_basenames.items()):
                if 1 in _staged_slice_numbers(staging, basename):
                    continue
                if not dar.has_last_slice(staging / basename):
                    text = "Disc 1 or the last disc is needed to read it"
                    log.info(text if len(gen_basenames) == 1 else f"Gen {gen}: {text}")

    if chain_name is None:
        log.error(f"No {source.item_label.lower()}s processed")
        sys.exit(1)

    # ── Extract: one dar -x per generation in order ──────────────────────
    log.step("Extracting archive chain")
    sorted_gens = sorted(gen_basenames)
    log.info(f"Chain: {chain_name}")
    log.info(f"Generations: {sorted_gens}")

    # An incomplete chain restores incomplete data: a missing earlier
    # generation means its file contents are absent, and deletions/
    # renames recorded in a skipped generation are silently lost. Warn
    # and let the user decide — they may only have partial media left.
    missing_gens = sorted(set(range(1, sorted_gens[-1] + 1)) - set(sorted_gens))
    if missing_gens and has_content:
        log.warn(
            f"Generation(s) {missing_gens} of this chain were not collected. "
            f"Files saved only in those generations stay as they are."
        )
    elif missing_gens:
        log.warn(
            f"Generation(s) {missing_gens} of this chain were not collected. "
            f"Files saved only in those generations will be missing, and "
            f"deletions/renames they recorded will not be applied."
        )
        if not prompt_yn("Extract the incomplete chain anyway?", default_yes=False):
            log.info(f"Slices remain in: {staging}")
            log.info("Re-run extract and insert the missing generation's discs as well.")
            sys.exit(1)

    external_catalogs = _resolve_catalog_args(args.catalog, chain_name)
    plans = {
        gen: _plan_generation(gen, gen_basenames[gen], staging, external_catalogs)
        for gen in sorted_gens
    }
    # A further run only adds to the output, so it does not ask.
    earlier: _Earlier | None = None
    assert marker is not None
    if has_content:
        earlier = _compare_with_earlier(output_dir, marker, plans, external_catalogs, staging)
    if not _confirm_partial_sets(plans, staging, ask=not has_content):
        sys.exit(1)

    all_corrupted: list[str] = []
    all_skipped: list[str] = []
    all_bare_folders: list[str] = []
    stopped: list[str] = []
    all_read = not missing_gens
    for gen in sorted_gens:
        plan = plans[gen]
        if plan.sequential:
            mode = "sequential read"
        elif plan.catalog_base is not None:
            mode = "random access with the isolated catalog"
        else:
            mode = "random access with the catalog at the end of the archive"
        log.info(f"Gen {gen}: dar -x {plan.basename} ({mode})")
        previous = marker
        marker = _Marker(chain_name, max(gen, marker.generation or 0))
        marker.write(output_dir)
        if earlier is not None:
            res, sequential = _extract_into_earlier(plan, staging, earlier)
        else:
            res, sequential = _extract_generation(plan, staging, output_dir)
        entries = earlier.entries[gen] if earlier is not None else None
        all_corrupted.extend(res.corrupted)
        all_skipped.extend(_cleanup_skipped(res.skipped, output_dir, entries))
        bare_folders = res.bare_folders
        if earlier is None or not earlier.fully_known:
            all_skipped.extend(_files_below(res.skipped_folders, plan.catalog_base, output_dir))
        else:
            # Files below may be there from an earlier run; the catalog tells.
            bare_folders = [*bare_folders, *(f for f in res.skipped_folders if Path(f).is_dir())]
        for folder in (_output_relative(f, output_dir) for f in bare_folders):
            if folder not in all_bare_folders:
                all_bare_folders.append(folder)
        all_read = all_read and sequential and res.missing_slice is None
        if _could_not_open(res, sequential):
            marker = previous
            marker.write(output_dir)
        if res.missing_slice == dar.LAST_SLICE:
            # Random access could not even open the archive: the slice
            # layout is only on the first and the final slice.
            log.error(
                f"Gen {gen}: neither disc 1 nor the last disc was supplied — dar needs "
                f"one of them to open the archive, so nothing could be restored from "
                f"the supplied disc(s)."
            )
            log.info("  Re-run with disc 1 or the last disc of this generation included.")
            stopped.append(f"Gen {gen}: not restored — disc 1 or the last disc missing")
        elif res.missing_slice is not None and not sequential:
            # Random access aborts on a missing slice only while reading
            # the archive's own catalog, which can span several slices.
            log.error(
                f"Gen {gen}: {res.missing_slice} holds part of the catalog at the end of "
                f"the archive and was not supplied, so nothing could be restored from "
                f"the supplied disc(s)."
            )
            log.info(
                "  Re-run with that disc included, or pass the isolated catalog via --catalog."
            )
            stopped.append(
                f"Gen {gen}: not restored — {res.missing_slice} with part of the catalog missing"
            )
        elif res.missing_slice is not None:
            # Sequential read hit the end of what we staged. Everything
            # up to that point is restored; the rest needs another disc.
            log.warn(
                f"Gen {gen}: stopped at {res.missing_slice} — that slice was not "
                f"supplied. Files stored beyond it were not restored."
            )
            stopped.append(f"Gen {gen}: sequential read stopped at {res.missing_slice}")
        elif res.returncode != 0:
            log.error(f"Gen {gen} dar extract failed (exit {res.returncode})")
            log.info(f"Slices remain in: {staging}")
            if earlier is None:
                log.info(
                    f"Manual retry: dar -x {staging / plan.basename} -R {output_dir} "
                    f"{'--sequential-read ' if sequential else ''}-wa"
                )
            sys.exit(1)

    if earlier is not None:
        corrupted = {_output_relative(f, output_dir) for f in all_corrupted}
        all_read = all_read and set(earlier.entries) == set(plans)
        all_skipped, all_bare_folders = earlier.missing(
            all_skipped, all_bare_folders, corrupted, all_read
        )
        if not earlier.fully_known:
            supplied = tuple(f"Gen {gen}:" for gen in sorted_gens)
            stopped += [s for s in earlier.report["generation"] if not s.startswith(supplied)]
        elif not all_skipped and not all_bare_folders:
            stopped = []
    missing = bool(all_skipped or all_bare_folders or stopped)
    if not all_corrupted and not unrepairable_slices and not missing:
        log.ok("Extraction complete!")
    else:
        log.warn(
            f"Extraction finished incomplete: "
            f"{len(all_corrupted)} file(s) with bad CRC, "
            f"{len(unrepairable_slices)} slice(s) unrepairable, "
            f"{len(all_skipped)} file(s) not restored (slice not supplied)"
            + (
                f", {len(all_bare_folders)} folder(s) without their attributes"
                if all_bare_folders
                else ""
            )
            + (f", {len(stopped)} generation(s) cut short" if stopped else "")
        )

    # Write corrupted-files.txt manifest into output_dir (NOT into the
    # workdir, which may be auto-cleaned) when anything went sideways.
    manifest_path: Path | None = None
    if all_corrupted or unrepairable_slices:
        lines = [
            "# Files listed here are present in the output but their bytes",
            "# could not be validated. par2 repair on the affected disc(s)",
            "# followed by a re-run of `bd-archive extract` will overwrite",
            "# them with intact data if the par2 recovery succeeds.",
            "",
        ]
        if all_corrupted:
            lines.append(f"## {len(all_corrupted)} file(s) reported by dar with bad CRC:")
            for fp in all_corrupted:
                try:
                    rel = str(Path(fp).resolve().relative_to(output_dir.resolve()))
                except ValueError:
                    rel = fp
                lines.append(rel)
            lines.append("")
        if unrepairable_slices:
            lines.append(f"## {len(unrepairable_slices)} slice(s) failed sha512 + par2 repair:")
            for sn in unrepairable_slices:
                lines.append(sn)
            lines.append("")
            lines.append(
                "# Files originating from these slices may be "
                "corrupt even if dar didn't report them above —"
            )
            lines.append("# slice-level corruption can also damage dar's internal metadata.")
        manifest_path = _write_report(
            output_dir, CORRUPTED_FILES_NAME, _CORRUPTED_REPORT_HEADER, lines
        )

    # Files whose slice was never supplied are a separate category: not
    # damaged, simply absent from the output. Their own manifest doubles
    # as the shopping list of what a later run with more discs recovers.
    missing_path: Path | None = None
    if missing:
        lines = [
            "# Content of this archive that was NOT restored, because the",
            "# slice holding it was not among the supplied discs/images.",
            "# Where dar created empty placeholders, bd-archive removed them",
            "# again — those files are absent from the output, not empty.",
            "# A listed file that DOES exist in the output was cut off mid-way",
            "# (its data ran into a slice that was not supplied) or could not be",
            "# confirmed as complete: treat it as unusable until it has been",
            "# restored again.",
            "# Re-run `bd-archive extract` into this same output dir with the",
            "# missing disc(s) to fill them in.",
            "",
        ]
        if stopped:
            lines.append(f"## {len(stopped)} generation(s) cut short:")
            lines += stopped
            lines.append("# Sequential read cannot skip a gap: everything stored past the")
            lines.append("# named slice is missing. A generation marked 'not restored' could")
            lines.append("# not be opened at all. Supplying the named disc, or the generation's")
            lines.append("# catalog via --catalog together with disc 1 or the last disc, lets")
            lines.append("# dar reach the files on the discs you do have.")
            lines.append("")
        if all_skipped:
            lines.append(f"## {len(all_skipped)} file(s) not restored:")
            lines += all_skipped
            lines.append("")
        if all_bare_folders:
            lines.append(f"## {len(all_bare_folders)} folder(s) without their attributes:")
            lines += _FOLDERS_NOTE
            lines += all_bare_folders
        missing_path = _write_report(output_dir, MISSING_FILES_NAME, _MISSING_REPORT_HEADER, lines)
    else:
        # A re-run that recovered everything must not leave the previous
        # run's list of holes behind.
        _remove_reports(output_dir, MISSING_FILES_NAME, _MISSING_REPORT_HEADER)

    # Sum extracted size BEFORE cleaning the workdir, since the default
    # workdir lives under output_dir and we'd otherwise count its bytes.
    total = sum(
        f.stat().st_size for f in output_dir.rglob("*") if f.is_file() and work_dir not in f.parents
    )

    if workdir_is_default:
        shutil.rmtree(work_dir, ignore_errors=True)

    log.step("Restore complete")
    print(f"\n  Chain:        {chain_name}")
    print(f"  Generations:  {sorted_gens}")
    print(f"  {source.item_label + 's:':<14}{disc_num}")
    print(f"  Output:       {output_dir}")
    print(f"  Size:         {human_bytes(total)}")
    if manifest_path is not None:
        print(f"  CORRUPT:      {manifest_path}")
    if missing_path is not None:
        print(f"  MISSING:      {missing_path}")
    print()
    if not workdir_is_default:
        log.info(f"The staged slices remain in {work_dir}.")

    # Non-zero exit when the restore was not fully clean — corruption
    # found, or content left out because its slice was not supplied.
    if all_corrupted or unrepairable_slices or missing:
        sys.exit(1)
