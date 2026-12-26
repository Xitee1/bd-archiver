import contextlib
import os
import re
import shlex
import shutil
import sys
from datetime import datetime
from pathlib import Path

from bd_archive import __version__
from bd_archive.archive.config import ArchiveConfig
from bd_archive.archive.dar_archive import (
    DarArchive,
    dar_basename,
    find_disc_archives,
    parse_dar_filename,
)
from bd_archive.archive.disc import LoopMountError, loop_mounted, prepare_disc_capacity
from bd_archive.archive.disc_folder import (
    disc_name,
    prepare_folder,
    project_dir,
    save_disc_set,
    tree_signature,
)
from bd_archive.archive.labels import label_range
from bd_archive.archive.readme import write_readme
from bd_archive.archive.share import FILL_MIN_PERMILLE, fill_skipped_message, parse_redundancy
from bd_archive.archive.sizing import (
    compute_slice_bytes,
    dar_fill_layout,
    dar_recovery_bytes,
    disc_write_bytes,
    measure_compression_ratio,
    slice_available,
)
from bd_archive.archive.source_scan import (
    SourceFile,
    list_source_files,
    scan_delta_bytes,
    scan_source,
)
from bd_archive.commands.create_raw import cmd_create_raw
from bd_archive.constants import (
    DISC_END_MARGIN,
    ISO9660_LABEL_NAME_MAX,
    ISO9660_VOLUME_LABEL_MAX,
    PAR2_AND_MISC_OVERHEAD,
)
from bd_archive.shell.deps import check_deps
from bd_archive.shell.format import count_text, human_bytes
from bd_archive.tools import mkisofs
from bd_archive.tools.dar import list_catalog_paths
from bd_archive.tools.optical import resolve_device
from bd_archive.tools.software import software_info
from bd_archive.ui.logger import log
from bd_archive.ui.prompts import prompt_yn

# The archive name becomes a dar basename, an on-disc folder name, a
# glob input (slice/par2 discovery) and part of the -E hook command —
# restrict it to a filesystem- and glob-safe charset.
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")


def _validate_name(name: str) -> None:
    """Reject archive names that would break filename parsing or globs.

    '-catalog' anywhere in the name makes every slice invisible to the
    substring filters in DarArchive.slices / find_disc_archives (create
    would build zero discs; existing discs would be unextractable), and
    a trailing '-gen<N>' collides with the generation suffix.
    """
    if not _NAME_RE.match(name):
        log.error(
            f"--name '{name}' contains unsupported characters; use letters, "
            f"digits, '.', '_', '+', '-' (must start with a letter or digit)"
        )
        sys.exit(1)
    if "-catalog" in name:
        log.error("--name must not contain '-catalog' — reserved for catalog slice files")
        sys.exit(1)
    if re.search(r"-gen\d+$", name):
        log.error("--name must not end in '-gen<N>' — reserved for the generation suffix")
        sys.exit(1)


def _resolve_base(base_arg: str, archive_name: str) -> tuple[Path, int]:
    """Validate and unpack a --base argument.

    Returns ``(catalog_basename_path, base_generation)``. Raises
    SystemExit with a user-readable error if the path is missing, the
    filename doesn't look like a dar catalog slice, or the embedded
    archive name disagrees with ``-n``.
    """
    base_path = Path(base_arg).resolve()
    if not base_path.is_file():
        log.error(f"--base path does not exist: {base_path}")
        sys.exit(1)
    parsed = parse_dar_filename(base_path.name)
    if parsed is None or not parsed[2]:
        log.error(
            f"--base must point to a dar catalog slice "
            f"(<name>[-gen<N>]-catalog.NNNN.dar); got '{base_path.name}'"
        )
        sys.exit(1)
    base_name, base_gen, _ = parsed
    if base_name != archive_name:
        log.error(
            f"--base belongs to archive '{base_name}' but -n is '{archive_name}'. "
            f"Chain identity is the archive name; keep it consistent across generations."
        )
        sys.exit(1)
    # Strip the ".NNNN.dar" slice suffix to get the catalog basename
    # suitable for `-A`. dar resolves the actual slice file(s) from the
    # basename, so we never hand it the raw filename.
    return base_path.parent / dar_basename(base_path.name), base_gen


@contextlib.contextmanager
def _loop_mounted(iso_path: Path):
    """Open a --pack-with folder or loop-mount an ISO with readable errors."""
    if iso_path.is_dir():
        yield iso_path
        return
    try:
        with loop_mounted(iso_path, prefix="bd-pack-") as mounted:
            yield mounted
    except LoopMountError as e:
        log.error(str(e))
        sys.exit(1)


def _inspect_pack_iso(pack_path: Path, new_dar_name: str) -> set[str]:
    """Inspect a --pack-with disc folder or ISO and catalogue its archives.

    Returns the set of dar basenames found inside. Exits with a
    user-readable error when the path is missing, contains no dar
    slices, or already holds an archive with this run's basename (same
    name + generation would collide on the combined disc).
    """
    if not pack_path.is_file() and not pack_path.is_dir():
        log.error(f"--pack-with path does not exist: {pack_path}")
        sys.exit(1)
    with _loop_mounted(pack_path) as mounted:
        archives = find_disc_archives(mounted)
    if not archives:
        log.error(f"--pack-with input contains no dar slices: {pack_path}")
        sys.exit(1)
    basenames = {a.basename for a in archives}
    if new_dar_name in basenames:
        log.error(
            f"--pack-with input already contains '{new_dar_name}' — the new archive's "
            f"files would collide on the combined disc. Use a different -n, or "
            f"--base to bump the generation."
        )
        sys.exit(1)
    return basenames


def _pack_graft_entries(pack_mount: Path) -> list[tuple[str, Path]]:
    """Graft entries replicating a leftover ISO's contents onto the
    combined disc. Folders from a foldered-layout source ISO pass
    through unchanged; a legacy flat ISO's root files (incl. its
    README.txt) are re-foldered under that archive's dar basename, so
    the combined disc is uniformly foldered either way."""
    entries: list[tuple[str, Path]] = []
    for sub in sorted(p for p in pack_mount.iterdir() if p.is_dir()):
        entries += [(f"{sub.name}/{f.name}", f) for f in sorted(sub.iterdir()) if f.is_file()]
    root_files = sorted(p for p in pack_mount.iterdir() if p.is_file())
    if root_files:
        flat = [a for a in find_disc_archives(pack_mount) if a.rel_dir == ""]
        if flat:
            base = flat[0].basename
            entries += [(f"{base}/{f.name}", f) for f in root_files]
        else:
            # Root files but no flat archive (stray files on a foldered
            # ISO) — keep them at the root rather than guess a folder.
            entries += [(f.name, f) for f in root_files]
    return entries


def _filled_redundancy(size: int, slice_size: int) -> str:
    """Actual recovery of a slice extended by --fill-recovery, as created by the hook."""
    block_size, count = dar_fill_layout(size, slice_size)
    recovery = block_size * count
    return f"{100 * recovery / slice_size:.2f}% ({human_bytes(recovery)})"


def cmd_create(args):
    fill = getattr(args, "fill_recovery", False)
    if fill and args.redundancy is not None and args.redundancy.text.lower() == "none":
        log.error(
            "--fill-recovery cannot be combined with -r none; use -r 0 to fill free space only"
        )
        sys.exit(1)
    if args.redundancy is None:
        args.redundancy = parse_redundancy("5")
    if args.mode == "raw":
        _validate_name(args.name)
        if len(args.name) > ISO9660_VOLUME_LABEL_MAX - 5:
            log.error(f"--name must be at most {ISO9660_VOLUME_LABEL_MAX - 5} characters")
            sys.exit(1)
        cmd_create_raw(args)
        return
    raw_only = [
        flag
        for flag, active in (
            ("--group-by", hasattr(args, "group_by")),
            ("--order-by", hasattr(args, "order_by")),
            ("--max-free", getattr(args, "max_free", None) is not None),
            ("--attach", bool(getattr(args, "attach", None))),
            ("--show-all-discs", getattr(args, "show_all_discs", False)),
        )
        if active
    ]
    if raw_only:
        log.error(f"DAR mode cannot be combined with {', '.join(raw_only)}; these require -m raw")
        sys.exit(1)
    if args.compression is None:
        args.compression = "zstd"
    deps = ["dar", "mkisofs", "dvd+rw-mediainfo"]
    if not args.redundancy.disabled or fill:
        deps.append("par2")
    if args.pack_with is not None and not Path(args.pack_with).is_dir():
        # --pack-with loop-mounts the leftover ISO via udisksctl.
        deps.append("udisksctl")
    check_deps(*deps)
    software = software_info(
        [tool for tool in deps if tool != "dvd+rw-mediainfo" or args.bytes is None]
    )

    if not 0 <= args.min_last_disc_fill <= 100:
        log.error(f"--min-last-disc-fill must be 0-100, got {args.min_last_disc_fill}")
        sys.exit(1)

    _validate_name(args.name)

    # Hard cap matches the pre-Phase-2 label format (32 - 5) so existing
    # archive names that lived right up against the old limit still work.
    # Names longer than ISO9660_LABEL_NAME_MAX (23) get truncated in the
    # volume label only; filenames inside the ISO keep the full name.
    legacy_max_name_len = ISO9660_VOLUME_LABEL_MAX - 5
    if len(args.name) > legacy_max_name_len:
        log.error(f"--name '{args.name}' is {len(args.name)} chars; max {legacy_max_name_len}")
        sys.exit(1)
    if args.label is None and len(args.name) > ISO9660_LABEL_NAME_MAX:
        log.warn(
            f"--name '{args.name}' is {len(args.name)} chars; "
            f"volume labels will be truncated to {ISO9660_LABEL_NAME_MAX} chars "
            f"('{args.name[:ISO9660_LABEL_NAME_MAX]}'). Filenames on disc keep the full name."
        )

    # --base: parse and validate. Sets `ref_catalog` (dar -A argument)
    # and `generation` (current run's gen number = base_gen + 1).
    ref_catalog: Path | None = None
    generation = 1
    if args.base is not None:
        ref_catalog, base_gen = _resolve_base(args.base, args.name)
        generation = base_gen + 1
        log.info(f"Incremental against: {ref_catalog.name} (Gen {base_gen}) → new Gen {generation}")

    # Runs share the output directory, so an earlier catalog may be there.
    existing = sorted(Path(args.output).glob(f"{args.name}-gen{generation}-catalog.*.dar"))
    if existing:
        log.error(f"Catalog already exists: {existing[0]}; choose another output directory or -n")
        sys.exit(1)

    # --pack-with: validate + catalogue the leftover ISO that will share
    # disc 1 with this archive. Loop-mounted briefly here; mounted again
    # only while disc 1's combined image is built.
    pack_iso: Path | None = None
    pack_basenames: set[str] = set()
    pack_bytes = 0
    pack_signature = None
    if args.pack_with is not None:
        pack_iso = Path(args.pack_with).resolve()
        if pack_iso.is_dir():
            pack_signature = tree_signature(pack_iso)
        pack_basenames = _inspect_pack_iso(pack_iso, f"{args.name}-gen{generation}")
        # The ISO's own file size is the sizing input: it over-counts
        # the contents by the ISO metadata, making the first-slice
        # budget strictly conservative. The post-build hard fit check
        # against raw_capacity stays the real gate.
        pack_bytes = (
            mkisofs.estimate_size(_pack_graft_entries(pack_iso), "PACK", "bd-archive")
            if pack_iso.is_dir()
            else pack_iso.stat().st_size
        )
        log.info(
            f"Packing with: {pack_iso.name} ({human_bytes(pack_bytes)}; "
            f"contains {', '.join(sorted(pack_basenames))})"
        )

    source = Path(args.source).resolve()
    if not source.is_dir():
        log.error(f"Does not exist: {source}")
        sys.exit(1)

    if args.bytes is not None:
        raw_capacity = args.bytes
        log.info(f"Using manual capacity: {human_bytes(raw_capacity)}")
    else:
        device = resolve_device(args.device)
        raw_capacity = prepare_disc_capacity(device)
        if raw_capacity is None:
            log.error(f"No disc detected at {device}.")
            log.info("Insert a blank disc, or specify capacity manually with -b/--bytes <int>.")
            sys.exit(1)
        log.info(f"Detected {human_bytes(raw_capacity)} writable, sizing discs accordingly")

    # Reserve room for filesystem growth beyond the slice estimate.
    # The final mkisofs sector count (or actual ISO size) is checked
    # against the full writable capacity as the hard limit.
    sizing_target = raw_capacity - DISC_END_MARGIN

    log.info("Scanning source...")
    scan = scan_source(source)
    if args.min_last_disc_fill == 0:
        scan.hardlinks.check()

    slice_bytes = compute_slice_bytes(sizing_target, scan.catalog_est, args.redundancy)
    if slice_bytes == 0:
        log.error(
            f"Per-disc overhead "
            f"({human_bytes(scan.catalog_est + PAR2_AND_MISC_OVERHEAD)}) "
            f"exceeds disc capacity ({human_bytes(raw_capacity)})"
        )
        sys.exit(1)

    # With --pack-with, disc 1's budget shrinks by the leftover ISO; the
    # first slice is sized separately (dar -S) while discs 2..N keep the
    # full slice_bytes. Without packing the two sizes are identical.
    first_slice_bytes = slice_bytes
    if pack_iso is not None:
        first_slice_bytes = compute_slice_bytes(
            sizing_target - pack_bytes, scan.catalog_est, args.redundancy
        )
        if first_slice_bytes == 0:
            log.error(
                f"--pack-with input ({human_bytes(pack_bytes)}) leaves no room for a "
                f"first slice + catalog + par2 on a {human_bytes(raw_capacity)} disc."
            )
            log.info("Burn the leftover disc on its own instead, or use larger media.")
            sys.exit(1)

    # Space for each slice and its recovery data; --fill-recovery uses the
    # same rule for every finished slice (archive.sizing.dar_recovery_bytes).
    available = slice_available(sizing_target, scan.catalog_est)
    first_available = slice_available(sizing_target - pack_bytes, scan.catalog_est)

    # Workdir must exist before --sample so the sample tempdir lives
    # in the user-chosen location (e.g. tmpfs). Default-pathed workdir
    # also implies output_dir creation here, since the default workdir
    # lives inside output_dir.
    output_dir = Path(args.output)
    workdir_is_default = args.workdir is None
    work_dir = Path(args.workdir) if args.workdir else output_dir / ".bd-archive-work"
    leftovers = work_dir / "tmp"
    if leftovers.is_dir() and any(leftovers.iterdir()):
        # Slices of an interrupted run would be mistaken for this run's slices.
        log.error(f"{leftovers} holds files of an earlier run; remove it or use another -w")
        sys.exit(1)
    output_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    # ── Compression-ratio preview ───────────────────────────────────────
    if args.sample:
        ratio = measure_compression_ratio(
            Path(args.sample).resolve(), args.compression, args.level, work_dir
        )
        ratio_source = f"measured from {args.sample}"
    elif args.ratio is not None:
        ratio = args.ratio
        ratio_source = "manual"
    else:
        ratio = 1.0
        ratio_source = "default (no compression assumed)"

    # For an incremental, the data payload is only new/changed files;
    # estimating against the full source overstates disc count and
    # last-disc fill. Re-scan the source against the base catalog to
    # get a delta-aware payload size. mtime is a heuristic — see
    # scan_delta_bytes for why it's good enough for previews.
    base_paths: set[str] = set()
    if ref_catalog is not None:
        base_paths = list_catalog_paths(ref_catalog)
        # Stat the user-supplied catalog slice file directly — its mtime
        # is the timestamp dar wrote the catalog at, which we use as the
        # cutoff for "modified since base".
        base_mtime = Path(args.base).resolve().stat().st_mtime
        delta_bytes = scan_delta_bytes(source, base_paths, base_mtime)
        archive_est = int(delta_bytes * ratio)
    else:
        archive_est = int(scan.total_bytes * ratio)

    def _last_slice(est: int) -> tuple[int, int]:
        """(n_discs, last slice size) for a positive archive size."""
        if est <= first_slice_bytes:
            return 1, est
        n = 1 + (est - first_slice_bytes + slice_bytes - 1) // slice_bytes
        last_sl = est - first_slice_bytes - (n - 2) * slice_bytes
        return n, last_sl or slice_bytes

    def _layout(est: int) -> tuple[int, int, int]:
        """(n_discs, last_disc_content, last_fill_pct) for a given archive size.

        The first slice may be smaller than the rest (--pack-with);
        without packing first_slice_bytes == slice_bytes and this
        collapses to plain ceil-division. When the set is a single
        disc and packing is active, that disc is the shared one — the
        leftover ISO counts towards its fill (pack_bytes is 0 otherwise).
        """
        if est == 0:
            # Incremental with no new file data — catalog + par2 overhead
            # still take up a disc, but the data portion is empty.
            overhead = pack_bytes + scan.catalog_est + PAR2_AND_MISC_OVERHEAD
            return 1, overhead, overhead * 100 // sizing_target
        n, last_sl = _last_slice(est)
        last_content = (
            last_sl + args.redundancy.bytes_of(last_sl) + scan.catalog_est + PAR2_AND_MISC_OVERHEAD
        )
        if n == 1:
            last_content += pack_bytes
        return n, last_content, last_content * 100 // sizing_target

    n_discs, last_disc_content, fill_pct = _layout(archive_est)

    # ── Auto-defer (--min-last-disc-fill) ───────────────────────────────
    # When the last disc would be too empty, push newest files to a
    # future generation so this set "rounds down" to fewer discs with
    # higher fill. Pool is "files truly new vs. base catalog" when
    # incremental, "all files" when full (with warning — those files
    # won't be archived anywhere until a later incremental run picks
    # them up).
    deferred_files: list[SourceFile] = []
    if args.min_last_disc_fill > 0 and fill_pct < args.min_last_disc_fill:
        if ref_catalog is not None:
            pool = [f for f in list_source_files(source) if f.rel_path not in base_paths]
            pool_kind = "files not in base catalog"
        else:
            pool = list_source_files(source)
            pool_kind = "all source files"
            log.warn(
                "--min-last-disc-fill on a Full archive defers files that will "
                "NOT be archived until a future incremental run picks them up."
            )
        pool.sort(key=lambda f: f.mtime, reverse=True)

        # Initialise loop-mutated state to the pre-defer layout so the
        # "pool exhausted / threshold unreachable" fallback below has
        # values to read even when the pool is empty (all source files
        # are already in the base catalog).
        cum_size = 0
        reached = False
        new_n, new_last, new_fill = n_discs, last_disc_content, fill_pct
        for f in pool:
            cum_size += f.size
            new_est = max(0, archive_est - int(cum_size * ratio))
            new_n, new_last, new_fill = _layout(new_est) if new_est > 0 else (0, 0, 0)
            deferred_files.append(f)
            if new_est == 0:
                # Pool would empty the archive entirely — stop here.
                break
            if new_fill >= args.min_last_disc_fill:
                archive_est, n_discs, last_disc_content, fill_pct = (
                    new_est,
                    new_n,
                    new_last,
                    new_fill,
                )
                reached = True
                break

        if not reached:
            if not pool:
                # Nothing was deferrable (incremental + base already
                # contains every source file). Keep original layout
                # and let dar handle the delta-empty run — its
                # archive will contain only deletion markers if any.
                log.info(
                    "Auto-defer pool empty (nothing new vs base); "
                    "proceeding with the original layout."
                )
            else:
                log.warn(
                    f"--min-last-disc-fill {args.min_last_disc_fill}% not reachable; "
                    f"pool ({len(pool)} candidate file(s), {pool_kind}) exhausted "
                    f"after deferring {human_bytes(cum_size)}. Proceeding with "
                    f"what we have."
                )
                new_est = archive_est - int(cum_size * ratio)
                if new_est > 0:
                    archive_est, n_discs, last_disc_content, fill_pct = (
                        new_est,
                        new_n,
                        new_last,
                        new_fill,
                    )
                else:
                    log.error(
                        "Deferring all candidates would leave 0 bytes to archive. "
                        "Lower --min-last-disc-fill or skip the run."
                    )
                    sys.exit(1)

    # Deferral changes which source names are included in this archive.
    # Unchanged paths in incremental sources still belong to the archive tree;
    # the mtime-based delta preview is not an exclusion list.
    if args.min_last_disc_fill > 0:
        scan.hardlinks.check({file.rel_path for file in deferred_files})

    last_disc_free = max(0, sizing_target - last_disc_content)
    last_disc_free_raw = int(last_disc_free / max(ratio, 0.001))

    par2_est = args.redundancy.bytes_of(slice_bytes)
    cfg = ArchiveConfig(
        name=args.name,
        description=args.description,
        disc_bytes=raw_capacity,
        redundancy=args.redundancy,
        compression=args.compression,
        comp_level=args.level,
        generation=generation,
    )

    log.step("Source")
    log.info(f"Path:             {source}")
    log.info(f"Size:             {human_bytes(scan.total_bytes)} ({scan.entry_count} entries)")
    log.info(f"Catalog:          ~{human_bytes(scan.catalog_est)} (estimated)")

    log.step("Disc layout")
    log.info(f"Disc capacity:    {human_bytes(raw_capacity)} (writable)")
    log.info(f"Slice size:       {human_bytes(slice_bytes)}")
    if cfg.redundancy.disabled and not fill:
        log.info("Redundancy:       none (SHA-512 checksums only)")
    elif cfg.redundancy.percent:
        log.info(
            f"Redundancy:       {cfg.redundancy.label} of the data (fixed), "
            f"~{human_bytes(par2_est)} per full disc"
        )
    else:
        log.info(f"Redundancy:       {cfg.redundancy.label} per disc (fixed)")
    log.info(f"Fill free space:  {'enabled (--fill-recovery)' if fill else 'disabled'}")
    log.info(f"Compression:      {cfg.comp_str} (ratio {ratio:.3f}, {ratio_source})")
    archive_kind = "delta vs base" if ref_catalog is not None else "full source"
    log.info(f"Estimated archive: {human_bytes(archive_est)} ({archive_kind})")

    if pack_iso is not None:
        log.step("Pack-with")
        log.info(f"Leftover disc:    {pack_iso}")
        log.info(f"Leftover size:    {human_bytes(pack_bytes)}")
        log.info(f"Contains:         {', '.join(sorted(pack_basenames))}")
        log.info(f"First slice:      {human_bytes(first_slice_bytes)} (disc 1 shared)")
        log.info(f"Rest slices:      {human_bytes(slice_bytes)}")

    log.step("Estimate")
    log.info(f"Discs needed:     {n_discs}")
    log.info(
        f"Last disc fill:   {human_bytes(last_disc_content)} / "
        f"{human_bytes(sizing_target)}  ({fill_pct}%)"
    )
    log.info(f"Free on last:     {human_bytes(last_disc_free)} archive")
    if abs(ratio - 1.0) > 0.001:
        log.info(f"                  ~{human_bytes(last_disc_free_raw)} raw (at ratio {ratio:.3f})")
    if fill and archive_est > 0:
        # The same rule the -E hook applies to the finished last slice.
        last_n, last_sl = _last_slice(archive_est)
        last_recovery = dar_recovery_bytes(
            last_sl, first_available if last_n == 1 else available, cfg.redundancy, True
        )
        last_fill = last_recovery - cfg.redundancy.bytes_of(last_sl)
        if last_fill > 0:
            log.info(f"Recovery (fill):  ~{human_bytes(last_fill)} on the last disc (estimate)")
        else:
            log.info(
                f"Recovery (fill):  skipped on the last disc "
                f"(below {FILL_MIN_PERMILLE / 10}% of its data, estimate)"
            )

    if deferred_files:
        defer_bytes = sum(f.size for f in deferred_files)
        oldest_deferred = min(f.mtime for f in deferred_files)
        log.step(f"Auto-defer (--min-last-disc-fill {args.min_last_disc_fill}%)")
        log.info(f"Files deferred:   {len(deferred_files)}")
        log.info(f"Bytes deferred:   {human_bytes(defer_bytes)} (raw)")
        oldest_dt = datetime.fromtimestamp(oldest_deferred)
        log.info(f"Oldest deferred:  mtime {oldest_dt:%Y-%m-%d %H:%M}")
        sample = deferred_files[:3]
        for f in sample:
            log.info(f"  - {f.rel_path}")
        if len(deferred_files) > len(sample):
            log.info(f"  - ... and {len(deferred_files) - len(sample)} more")

    log.step("Configuration")
    log.info(f"Source:        {source}")
    log.info(f"Output:        {output_dir}")
    log.info(f"Workdir:       {work_dir}{' (default)' if workdir_is_default else ' (custom)'}")
    log.info(f"Generation:    {cfg.generation} ({'incremental' if ref_catalog else 'full'})")
    if ref_catalog is not None:
        log.info(f"Base catalog:  {args.base}")

    if not args.yes and not prompt_yn(f"Create {count_text(n_discs, 'disc')}?", default_yes=False):
        log.info("Cancelled; nothing was created.")
        if workdir_is_default:
            with contextlib.suppress(OSError):
                work_dir.rmdir()
        with contextlib.suppress(OSError):
            output_dir.rmdir()
        sys.exit(0)

    project = project_dir(output_dir)
    project.mkdir()
    dar_archive = DarArchive(cfg.dar_name, work_dir)
    tmp_dir = dar_archive.tmp_dir

    # ── Create dar archive ──────────────────────────────────────────────
    # par2 runs inline via dar's -E hook: par2 reads each slice while
    # its bytes are still hot in the OS page cache, eliminating most
    # SSD read traffic. Phase 3 below skips par2 and just verifies the
    # files are present.
    # The slice dir + basename reach the helper via environment (dar's
    # /bin/sh hook inherits it) rather than %p/%b macros: dar substitutes
    # those literally into the shell command, so no quoting survives a
    # workdir path containing quotes, '$' or backticks. %N is always
    # digits and safe to pass inline.
    log.step("Creating dar archive")
    par2_hook = None
    if not cfg.redundancy.disabled or fill:
        os.environ["BD_ARCHIVE_SLICE_DIR"] = str(tmp_dir)
        os.environ["BD_ARCHIVE_SLICE_BASENAME"] = cfg.dar_name
        os.environ["BD_ARCHIVE_SLICE_AVAILABLE"] = str(available)
        os.environ["BD_ARCHIVE_FIRST_SLICE_AVAILABLE"] = str(first_available)
        par2_hook = (
            f"{shlex.quote(sys.executable)} -m bd_archive._par2_helper %N {cfg.redundancy.text}"
            + (" fill" if fill else "")
        )
    dar_archive.create(
        source,
        slice_bytes,
        cfg.compression,
        cfg.comp_level,
        par2_hook=par2_hook,
        ref_catalog=ref_catalog,
        excludes=[f.rel_path for f in deferred_files] if deferred_files else None,
        first_slice_bytes=first_slice_bytes if pack_iso is not None else None,
    )

    slices = dar_archive.slices
    slice_count = len(slices)
    log.ok(f"{slice_count} slice(s) created")

    total_archive = 0
    for s in slices:
        sz = s.stat().st_size
        total_archive += sz
        log.info(f"  {s.name}: {human_bytes(sz)}")
    log.info(f"Total: {human_bytes(total_archive)}")

    log.info("Isolating catalog...")
    dar_archive.isolate_catalog()
    catalog_actual = sum(c.stat().st_size for c in dar_archive.catalog_files)
    log.ok(f"Catalog isolated ({human_bytes(catalog_actual)})")
    if catalog_actual > scan.catalog_est:
        log.warn(
            f"Catalog exceeds estimate by "
            f"{human_bytes(catalog_actual - scan.catalog_est)} — "
            f"per-disc fit check may fail"
        )

    # Prepare discs sequentially; move generated payloads or build optional ISOs.
    log.step("Building ISO images" if args.iso else "Preparing disc folders")
    discs = []
    labels = []

    publisher = f"bd-archive v{__version__}"

    for i, slice_file in enumerate(slices, 1):
        slice_name = slice_file.name
        slice_size = slice_file.stat().st_size
        log.info(f"Disc {i}/{slice_count}: {slice_name} ({human_bytes(slice_size)})")

        # par2 was already produced via the -E hook during dar create
        # (above). Verify the files are present — a missing file means
        # the helper silently failed on this slice.
        base_recovery = cfg.redundancy.bytes_of(slice_size)
        recovery_size = dar_recovery_bytes(
            slice_size, first_available if i == 1 else available, cfg.redundancy, fill
        )
        if fill and recovery_size == base_recovery:
            space = (first_available if i == 1 else available) - slice_size
            log.info(
                f"Disc {i}/{slice_count}: {fill_skipped_message(max(0, space - base_recovery))}"
            )
        par2_files = sorted(tmp_dir.glob(f"{slice_name}.*par2")) if recovery_size else []
        if recovery_size and not par2_files:
            log.error(
                f"par2 files missing for {slice_name} "
                f"(_par2_helper likely failed during dar create)"
            )
            sys.exit(1)

        # One final README per disc, using completed slice and recovery information.
        readme_path = tmp_dir / "README.txt"
        checksum_files = [f"{slice_name}.sha512"]
        has_catalog = i in (1, slice_count)
        if has_catalog:
            checksum_files.extend(f"{cat.name}.sha512" for cat in dar_archive.catalog_files)
        write_readme(
            readme_path,
            name=cfg.name,
            description=cfg.description,
            archive_format="DAR",
            details={
                "GENERATION": f"{cfg.generation}"
                f" ({'full' if cfg.generation == 1 else 'incremental'})",
                "DISC": f"{i}/{slice_count}",
                "COMPRESSION": cfg.comp_str,
            },
            checksum_files=checksum_files,
            recovery={
                "Format": "PAR2",
                "Coverage": "DAR slice",
                "Redundancy": _filled_redundancy(recovery_size, slice_size)
                if recovery_size > base_recovery
                else cfg.redundancy.label,
                "Index": f"{slice_name}.par2",
                "Volumes": f"{slice_name}.vol*.par2",
            }
            if recovery_size
            else None,
            software=software,
        )

        # Files to include on this disc
        slice_hash = Path(str(slice_file) + ".sha512")
        sources = [slice_file]
        if slice_hash.exists():
            sources.append(slice_hash)
        # The catalog goes onto disc 1 and the last disc: either one of them
        # is then enough to read any other disc. The one embedded at the end
        # of the archive can start on an earlier disc than the last. The slice
        # size leaves room for the catalog on every disc.
        if has_catalog:
            for cat in dar_archive.catalog_files:
                sources.append(cat)
                cat_hash = Path(str(cat) + ".sha512")
                if cat_hash.exists():
                    sources.append(cat_hash)
        sources.extend(par2_files)
        sources.append(readme_path)

        # Everything lives inside the archive's top-level folder, named
        # after the dar basename so extract can resolve it directly.
        # The per-archive README sits in there too — no top-level files.
        entries = [(f"{cfg.dar_name}/{p.name}", p) for p in sources]

        # Without --label: "<truncated_name>_G<NN>_<NNNN>" — name budget
        # derived from the actual suffix so variants (e.g. the packed-disc
        # "+" marker) always fit the 32-byte ISO9660 limit.
        label_suffix = f"_G{cfg.generation:02d}_{i:04d}"
        if pack_iso is not None and i == 1:
            label_suffix += "+"  # marks a packed (shared, multi-archive) disc
        name_budget = ISO9660_VOLUME_LABEL_MAX - len(label_suffix)
        volume_label = args.label.at(i) if args.label else f"{cfg.name[:name_budget]}{label_suffix}"
        labels.append(volume_label)
        disc_path = project / disc_name(i, args.iso)
        log.info(f"  preparing {disc_path.name}...")
        with contextlib.ExitStack() as stack:
            if pack_iso is not None and i == 1:
                if pack_signature is not None and tree_signature(pack_iso) != pack_signature:
                    raise ValueError("The --pack-with folder changed during creation")
                pack_mount = stack.enter_context(_loop_mounted(pack_iso))
                entries = _pack_graft_entries(pack_mount) + entries
            if args.iso:
                mkisofs.build(disc_path, entries, volume_label, publisher)
                iso_size = disc_path.stat().st_size
                if disc_write_bytes(iso_size) > raw_capacity:
                    log.error(
                        f"Disc {i} ISO requires {disc_write_bytes(iso_size)} bytes including "
                        f"32-KiB write padding, exceeding writable capacity ({raw_capacity} bytes)"
                    )
                    disc_path.unlink()
                    sys.exit(1)
                discs.append(disc_path)
            else:
                try:
                    folder = prepare_folder(
                        disc_path,
                        entries,
                        volume_label,
                        publisher,
                        raw_capacity,
                        move_sources={slice_file, slice_hash, *par2_files},
                    )
                except ValueError as exc:
                    log.error(str(exc))
                    sys.exit(1)
                discs.append(folder)
                iso_size = folder.image_bytes
            if i == 1 and pack_signature is not None and tree_signature(pack_iso) != pack_signature:
                raise ValueError("The --pack-with folder changed during copying")

        pct = iso_size * 100 // raw_capacity
        log.ok(
            f"  Disc {i}/{slice_count}: {human_bytes(iso_size)} "
            f"({pct}% of {human_bytes(raw_capacity)})"
        )

        # Cleanup this disc's intermediate files. Catalog + dar's
        # remaining files are dropped by the rmtree below.
        slice_file.unlink(missing_ok=True)
        if slice_hash.exists():
            slice_hash.unlink()
        for pf in par2_files:
            pf.unlink(missing_ok=True)
        readme_path.unlink(missing_ok=True)

    # Persist the isolated catalog beside the project folder for two reasons:
    #   1. It survives the project folder being burned and then
    #      deleted — user keeps the catalog as part of their
    #      regular backup.
    #   2. Future incremental generations will reference this file via
    #      `--base` (not implemented yet in this phase, but the artifact
    #      needs to exist from this phase onward).
    for cat in dar_archive.catalog_files:
        shutil.copy2(cat, output_dir / cat.name)
        cat_hash = Path(str(cat) + ".sha512")
        if cat_hash.exists():
            shutil.copy2(cat_hash, output_dir / cat_hash.name)
    catalog_persisted = sorted(output_dir.glob(f"{cfg.dar_name}-catalog.*.dar"))
    if catalog_persisted:
        log.info(f"Catalog persisted: {catalog_persisted[0].parent}/{cfg.dar_name}-catalog.*.dar")

    # Final cleanup: drop the entire tmp/ tree (catalog, dar internals).
    # If workdir is the default hidden one, also remove it — the only
    # thing inside was tmp/, so leaving it would just be cruft. A
    # user-supplied workdir is left alone so they can keep tmpfs mounts
    # etc. exactly as configured.
    shutil.rmtree(tmp_dir)
    if workdir_is_default:
        with contextlib.suppress(OSError):
            work_dir.rmdir()

    save_disc_set(project, discs, raw_capacity)

    # ── Summary ─────────────────────────────────────────────────────────
    ratio = total_archive * 100 // max(scan.total_bytes, 1)

    if pack_iso is not None:
        log.warn(f"Packed: {pack_iso}")
        log.warn(
            f"  is superseded by {project.name}/{disc_name(1, args.iso)} "
            "— do NOT burn the original "
            "disc separately; retain it until the combined disc is burned and verified."
        )

    log.step("Summary")
    print(f"\n  Source:       {human_bytes(scan.total_bytes)}")
    print(f"  Archive:      {human_bytes(total_archive)} ({ratio}%)")
    print(f"  Discs:        {slice_count} x {human_bytes(raw_capacity)}")
    print(
        f"  PAR2:         {cfg.redundancy.label} per disc"
        + (", plus filled free space (--fill-recovery)" if fill else "")
    )
    print(f"  Compression:  {cfg.comp_str}")
    print(f"  Labels:       {label_range(labels)}")
    log.info(f"Disc output:   {project}")
    print(f"  Catalog:      {output_dir}/{cfg.dar_name}-catalog.*.dar")
    log.info(f"Next step: bd-archive burn -i {shlex.quote(str(project))}")
    log.info(f"The created files remain in {output_dir}.")
