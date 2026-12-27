# AGENTS

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Required: keep the wiki current with code changes

- Every code change must include a review of the affected documentation in the
  GitHub Wiki checkout at `../bd-archiver.wiki`. Update it in the same task whenever
  behavior, CLI options/defaults, dependencies, installation, Docker, workflows,
  archive formats or documented limitations change. Documentation is part of
  completing the implementation, not a follow-up task.
- Check explanations and command examples against the final code, and keep wiki
  links and navigation valid. If a change has no documentation impact, no cosmetic
  wiki edit is required; state that the documentation was reviewed.
- Keep `README.md` concise and update its essentials and wiki links when affected.
  Detailed usage documentation belongs in the wiki.
- The wiki is a separate Git repository. Commit and push affected wiki updates
  directly in the same task, without waiting for the code PR to merge. A patch
  included in the code PR does not replace publishing the live wiki. This is
  standing authorization to publish the documentation covered by the task.
  Report whether publication succeeded. If the checkout or remote is unavailable,
  report the blocker rather than silently leaving the documentation stale.

## Current output workflow: disc folders by default

Raw `create` (`commands/create_raw.py`) plans the whole source and builds the
**selected discs** of the plan (default: disc 1); there is no separate `prepare`
or `plan` command, planning always happens inside `create`. It groups whole units
(`--group-by depth:N|depth:inf`), fills discs in `--order-by name|mtime|content-date`
order (default `name`; `archive/plan.py:disorder` scores departures in positions
or nanoseconds), always offers three plans for the whole source (`efficient`
size-first packing, `balanced` in-order packing with backfilling, `ordered`
strict sequence; each row falls back to a more ordered packing that needs no
extra disc; with `--max-free`, plans meeting the limit rank first and
`plan.py:fill` gives `efficient` a bounded exact search for the most ordered one,
up to 200 units). Each plan block describes disc 1 (the group with the
earliest unit; units, data, range, free
space, `Recovery (fixed)`, with `--fill-recovery` also `Recovery (fill)` and
`Recovery (total)`, estimated size), the remaining data
and further discs; `plan_sizing.plan_recovery` and creation share
`choose_recovery`, so the preview shows the recovery creation writes.
`--show-all-discs` additionally lists every disc of each plan (and the units
deferred by `--max-free`) before the plan prompt; it changes nothing else. The
plan prompt appears whenever the available plans differ anywhere, the disc prompt
(`plan.py:disc_selection`: `5`, `3,5`, `1-20`; Enter = 1) whenever the plan has
several discs. `-y` answers only `Create N discs?`, never a selection. `--max-free` permits deferring a suffix in fill order and limits the
unused data budget on every disc of a plan. Plans reserve exactly the `-r`
recovery (default 5%); `-r 0`/`none` reserve nothing. `--attach PATH` (repeatable) puts files or
folders outside the source at the disc root on every disc; they are never
removed and use reflink or verified copy, never hardlinks. `archive/plan_sizing.py`
measures a candidate disc with sparse stand-ins in the final v3 layout
(payload, attachments, checksums, README allowance, minimum recovery).
`archive/staging.py` builds each disc tree after the default-no `Create N discs?`
confirmation: reflink, else hardlink (units only), else `copy_verified` (whose
SHA-512 is reused for the manifest), and logs `Transfer method` before the first
long copy. The source is unchanged until the final default-no
`Remove the N archived units from the source?` prompt; `-y` never removes source
files. A failure or cancellation removes the unfinished disc; finished discs stay
burnable, since the manifest is replaced atomically after every disc. `remove_units` checks
all selected units (ignoring ctime, which hardlinking changes) before unlinking
and removes emptied grouping ancestors, never the source root. No plan, history
or numbering is stored between runs; an unchanged source with the same options
gives the same plan, so later runs can create its remaining discs.
Raw-only options are rejected with `-m dar`. See the wiki's `Raw-data-discs` and
`Planning-raw-discs` pages.
`--order-by content-date` requires ExifTool: `archive/content_dates.py` resolves whitelisted
recording/original dates, then release dates, then file mtime. Container/muxing
dates are excluded by tag IDs, including Matroska's misleading DateTimeOriginal
ID 1121. `tools/exiftool.py` reads metadata in bounded batches without user config
or stream extraction. Unit dates are size-weighted medians (earlier on exact ties);
previews count mtime fallbacks and show the media date range of the disc.
Unknown-zone content dates and displayed ranges use UTC. Files remain unchanged.

Both modes save each run in a new project folder `<output>/discs_<date>_<time>/`
(`disc_folder.project_dir`) with `disc_NNNN/` folders, or `disc_NNNN.iso` with
`--iso`, plus `manifest.json`. Folders are numbered from 1 per run for burning,
independently of the disc numbers of a raw plan. One output directory holds any
number of runs. `burn -i` and `extract -i` take the project folder itself, never
the output above it; `discs/` and `images/` folders of older versions work the
same way, the former raw `disc/` folder does not. DAR catalogs stay beside the
project folders and are never overwritten.

`--label` (`archive/labels.py`) sets the volume label in both modes; one number in
braces counts from disc to disc (`BD_{0123}`). `-n` only names the payload folder
or DAR archive and is the default label (DAR: `<name>_G<NN>_<NNNN>`). The label is
part of the manifest, not of checksums or payload paths. `burn --label` overrides
it for one run without changing the project, the number belonging to disc 1 also
with `--start`; it is rejected for ISO images.

Both modes reject multiple regular-file names with the same `(st_dev, st_ino)`
within the selected source, for folder and ISO output. External hardlinks and
independent copies/reflinks are allowed. DAR validation excludes auto-deferred
paths; incremental preview heuristics do not exclude unchanged source names.
The error names the conflicting relative paths before archive/recovery creation.

- `archive/disc_folder.py` materializes disc contents, checks exact filesystem
  size with `mkisofs -print-size`, and publishes `manifest.json` (DAR: after the
  complete set, raw: after every disc). It records the planned `capacity_bytes`,
  which `burn` uses as the media class of sets with several discs; sets without it
  fall back to their largest disc. The manifest remains outside disc contents.
- `archive/sizing.py:disc_write_bytes` rounds image lengths up to growisofs's
  32-KiB write blocks. Creation and burn capacity gates use this padded length
  for folders and ISOs, as does raw recovery planning. Manifest `image_bytes`
  remains the unpadded filesystem size; older manifests need no migration.
- DAR slices/recovery move from scratch without rewriting on the same filesystem;
  cross-filesystem workdirs require copies. Non-moved DAR files, including packed
  archive files, try a reflink before a normal progress copy. Raw payload uses
  `archive/staging.py` instead (reflink, hardlink, verified copy; totals report
  reflinked, hardlinked and copied). `tools/reflink.py` preserves metadata and
  propagates I/O/storage/permission errors; only unsupported cloning falls back.
  DAR totals report logical bytes reflinked, copied and moved. Packed archives are
  never moved or hard-linked. Restore staging and optional ISO output retain
  their existing paths.
- `burn` reads folders plus the manifest, or legacy ISOs. Folder burns require
  `mkisofs`, remeasure after the insertion prompt, reject changed file metadata
  (`--accept-folder-changes` instead takes each folder's contents at its insertion
  prompt as the reference; changes during the burn still stop it; the manifest
  is not updated), and stream the filesystem through growisofs with the same options/backend.
  Unknown capacity stops folder burns unless `--skip-fit-check` was explicit.
  ISO behavior, post-burn verification and two-press SIGINT handling remain.
- The post-burn check shows the same block counts and damage as `verify`.
  Within `--max-damage PERCENT` (default 10), `burn` keeps the disc and continues
  without asking. Above the limit it reports
  `Verification FAILED with damage above the 10% limit`
  (using the selected limit). For repairable damage it then asks
  `Keep this disc? (k = keep, r = retry verification, q = cancel)`
  with no default. The final summary names discs kept with damage either way.
  Unrepairable damage stays a failed burn.
- After burning, `archive/disc.py:wait_for_burned_disc` finds the burned disc by its
  volume label (folder manifest or ISO PVD) in any drive. The burner is checked
  directly: on each newly loaded disc its PVD label is read once, so a blank for
  the next burn is never verified. Other drives are watched only through the
  udev database (`tools/udev.py`, never a drive command until udev reports the
  label); drives that held that label before the burn are ignored until
  replaced. Verify and eject use the drive where the disc was found.
  `--no-close-tray` suppresses `eject -t` on the burner and is rejected with
  `--no-verify`. Behavior does not depend on the number of drives.
- For drive input, `DiscIO.mount` checks `/proc/self/mountinfo` by block device
  number. If the selected disc is mounted, `extract`, `verify` and the post-burn
  check first unmount it with `udisksctl` without prompting. On failure,
  `log_mount_error` reports the mount point and checks the UDisks error name.
  For `DeviceBusy`, `lsof +f` looks up open files and working directories on
  that filesystem with a two-second timeout. The message lists each program
  once, excluding the current PID. Authorization failures get a permission
  message. Other failures show the original diagnostic. Folder inputs and ISO
  loop mounts skip this check.
- `extract -i/--input` accepts individual raw or DAR folders, project folders
  or ISO files (`--iso` remains an alias). Only ISO inputs need `udisksctl`.
  `--pack-with` likewise accepts an individual DAR folder or ISO.
- `verify` and the post-burn check compare PAR2 block checksums themselves
  (`archive/par2_check.py`), because `par2 verify` drops a whole file at its first
  read error. All reads go through `archive/disc_reader.py`: unreadable data becomes
  zeros, is recorded and counts as damaged at its position. It skips one 64-KiB BD
  cluster per failing read; from 512 KiB lost in one damaged area on, the skip grows
  with a quarter of the loss (also into the next file), so an unreadable disc needs
  about 60 failing reads. Known bad areas are never requested again.
- `extract` detects raw discs (`archive/raw.py:find_raw_disc`, all layouts) and copies
  their payload with `commands/extract_raw.py`; a drive copies one disc per run, `-i`
  all given ones. Files are hashed against the SHA-512 manifest while copying. Damaged
  copies are repaired with `par2 repair -B<output>` and the index on the disc, then
  hashed again; only then is par2's `<file>.1` removed (never use par2's purge option,
  it deletes PAR2 files). If the recovery files have unreadable areas, par2 gets a
  temporary copy with gaps. Existing output files stop the copy before it starts.
  Its output is grouped into sections (`log.section`), agreed line by line and compared
  in full by `tests/test_damage.py`: `Copy raw disc N`, `Checking the recovery data`,
  `Repair`, `Verifying repaired files`, `Result`. Block counts come from `check_par2`.
- Incomplete folder sets cannot be burned. DAR creation refuses a workdir holding
  files of an interrupted run. Keep folders and their
  manifest together and preserve permissions/mtimes when copying the set.
- Review current workflow details in the wiki; statements below about mandatory
  ISO assembly, `images/` paths and no connecting manifest describe the original
  ISO workflow; ISOs now live in the project folder as well. The on-disc raw/DAR layouts are unchanged.

## Project

Python package (`bd_archive`, Python 3.11+ — uses `match`, `int | None`, etc.) that archives a directory tree onto one or more Blu-ray discs using `dar` (slicing/compression) and `par2` (forward error correction), or onto directly readable data discs (the default, `create -m raw`). Use `create -m dar` for DAR archives across multiple discs. Built with `hatchling`; recommended user install via `uv tool install --editable .`, exposes the globally available `bd-archive` console script in an isolated tool environment. Tests: `.venv/bin/python -m unittest discover -s tests` (external-tool integration tests skip when tools are absent).

## Running

```bash
# globally available editable tool for users (no venv activation required)
uv tool install --editable .
# refresh dependencies after pyproject.toml changes
uv tool upgrade bd-archive

# editable install in a project-local venv (.venv/ is gitignored)
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'

# or invoke as a module from the project-local venv
.venv/bin/python -m bd_archive ...
```

```bash
bd-archive create   [-m raw|dar] -s <source> -n <name> -o <output> [--label <label>] [-w <workdir>] [-D /dev/srN] [-b BYTES] [-r PERCENT|SIZE|none] [--fill-recovery] [-c zstd|lzma|...] [-l <level>] [--ratio <float> | --sample <path>] [--base <catalog.dar>] [--pack-with <disc.iso>] [--min-last-disc-fill PERCENT] [--group-by depth:N|depth:inf] [--order-by name|mtime|content-date] [--max-free PERCENT|SIZE] [--attach PATH]... [--show-all-discs] [-y]
bd-archive burn     -i <output>/discs_<date>_<time> [--label <label>] [-D /dev/srN] [--start N] [--no-verify] [--max-damage PERCENT] [--no-close-tray] [--skip-fit-check] [--accept-folder-changes] [-S <speed>]
bd-archive verify   [--max-damage PERCENT] [<mountpoint|dir|/dev/srN|*.iso>]
bd-archive extract  -o <output> [-D /dev/srN | -i <iso|dir>...] [-w <workdir>] [--catalog <catalog.dar>...]   # -w: DAR only
```

`-D/--device` is optional everywhere. Omitting it triggers auto-detection via `tools.optical.resolve_device`: scans `/sys/block/sr*`, uses the only drive if there's one, prompts the user if there are multiple, errors out if none. Same for the positional `target` of `verify` — leave it off and the disc in the auto-detected drive is verified.

`extract` takes `-i/--iso` as an alternative to `-D` (mutually exclusive): restore straight from ISO images, no drive and no burning involved. Arguments are ISO files and/or directories; a project folder expands to its sorted disc folders or `disc_*.iso`. Together with `verify <iso>` this makes a full create→restore dry run possible before any medium is written.

`-w/--workdir` is optional for `create` and `extract` — it defaults to `<output>/.bd-archive-work/` (hidden, auto-removed on success). Override only when you want scratch on tmpfs/RAM. `burn` reads the discs of the project folder given with `-i` and has no separate workdir.

External binaries required at runtime, enforced per-subcommand via `check_deps()`:
- `create -m dar`: `dar`, `par2`, `mkisofs`, `dvd+rw-mediainfo`, plus `udisksctl` when `--pack-with` is used (loop-mounts the leftover ISO)
- `create -m raw`: `par2`, `mkisofs`, plus `dvd+rw-mediainfo` only without `-b` and `exiftool` only with `--order-by content-date`; no dar dependency
- `create` and `burn`: `dvd+rw-format` only after the user agrees to format a blank BD-RE
- `burn`: `growisofs`, `dvd+rw-mediainfo`
- `verify`: none, PAR2 and SHA-512 checks run in Python. ISO files require `udisksctl` (loop-mount).
- `extract`: `dar`, `par2` for DAR; `par2` only to repair damage for raw; plus `udisksctl` when `-i/--iso` is used (loop-mounts each image)

`udisksctl` is also used as a Polkit-based mount fallback in `DiscIO.mount` when plain `mount` fails (no permission). `mount`, `umount`, `eject` are NOT enforced — assumed to be present as part of util-linux. `lsof` is optional, used by `tools.lsof.find_device_holders` for diagnostics when the burn device is busy; gracefully no-ops if missing. Python dep: `argcomplete>=3.0` (pulled via `pyproject.toml`, used for shell tab-completion).

`create -r 0` and `create -r none` skip PAR2 generation and its dependency in both modes, retaining SHA-512 checksums. The omitted-option default is 5% in both modes (set in `cmd_create`); `-r` is exact and the rest of each disc stays free. `--fill-recovery` (both modes) additionally fills each disc's free space with PAR2, skipped with a `fill_skipped_message` notice when it would add less than 0.5% of the disc's data (`share.fill_worthwhile`, `FILL_MIN_PERMILLE`). `-r 0 --fill-recovery` fills only free space; `-r none --fill-recovery` is rejected. Raw fills via `_plan_auto_recovery` (sparse placeholders measured with mkisofs, at least the `-r` blocks). DAR uses one rule for every slice, inside the `-E` hook right after the slice is written: `sizing.dar_recovery_bytes(actual slice size, slice_available(...), minimum, fill)` with `dar_fill_layout` counting 68-byte packet headers; the hook gets the per-disc budget through `BD_ARCHIVE_SLICE_AVAILABLE`/`BD_ARCHIVE_FIRST_SLICE_AVAILABLE`, so PAR2 is still computed once per slice from the page cache. The slice-sizing reserve (catalog estimate + `PAR2_AND_MISC_OVERHEAD`) stays unused; the final fit check remains the gate. `-r` accepts a whole percentage or a fixed size per disc (`500M`, `2G`); `archive/share.py` parses `-r` and `--max-free` alike, and DAR slices get fixed sizes through explicit PAR2 block counts in `_par2_helper`.

`verify` exits with 0 for intact data or repairable damage within the limit,
1 for repairable damage above the limit and 2 for unrepairable damage or a
failed check. `--max-damage` takes a whole percentage from 0 to 100. It defaults
to 10 for drives and 0 for folders and ISO files, which can still be replaced
before burning. Each checked PAR2 set shows `Recovery blocks needed` out of the
readable blocks, even for an intact set. If any blocks were lost, `Recovery
blocks lost` comes first and uses the original count. SHA-512 checks show
`No recovery data` instead. For damaged files, `Repair possible: yes` or
`Repair possible: no` precedes the verdict. The verdict names the limit only
when PAR2 damage alone decides the result. A failed SHA-512 or PAR2 check ends
with `Verification FAILED`.

Without PAR2, missing, empty or malformed checksums and missing or damaged
payloads are BROKEN (exit 2). A disc with nothing to verify must fail too,
for example when the wrong disc is mounted. SHA-512 cannot repair data.
`extract` exits with `1` for damaged raw files, DAR corruption
(`corrupted-files.txt`) or missing DAR content (`missing-files.txt`, see partial
restores below). A clean restore exits with `0`.

## Package layout

```
src/bd_archive/
├── __init__.py         # __version__ (from hatch-vcs git tags via _version.py, embedded in burned ISO publisher)
├── __main__.py         # entry point for `python -m bd_archive`
├── _par2_helper.py     # dar -E hook: invoked as `python -m bd_archive._par2_helper ...`
├── cli.py              # argparse + dispatch + top-level exception handling (uniform cancel/error output)
├── constants.py        # MiB, DISC_OVERSIZE_TOLERANCE, PAR2_AND_MISC_OVERHEAD, DISC_END_MARGIN, POST_BURN_MOUNT_TIMEOUT, ISO9660_VOLUME_LABEL_MAX, ISO9660_LABEL_NAME_MAX, ISO9660_LABEL_SUFFIX_LEN, PAR2_RECOVERY_RE, EXTRACT_MARKER_NAME, CORRUPTED_FILES_NAME, MISSING_FILES_NAME
├── ui/                 # logger, prompts (interactive), progress (byte-counted, TTY-aware), keypress (cbreak single-key reads)
├── shell/              # runner.py: run() (+ SIGINT handling); deps.py: check_deps(); format.py: human_bytes()
├── tools/              # one thin wrapper per external CLI
│   ├── dar.py          # dar create_sliced (incl. -A ref, -P excludes, -E hook, -S first-slice size for --pack-with) / isolate_catalog / compress / extract (sequential or random-access read, folder passes, ExtractResult with Bad-CRC/skipped/missing-slice parsing, Running for a run in another thread) / list_catalog_paths, list_entries (`dar -l` parse)
│   ├── par2.py         # par2 create/repair, verify of staged DAR slices (+ VerifyResult, is_par2_index)
│   ├── mkisofs.py      # ISO9660+UDF image build (`-iso-level 3 -udf -V -publisher -input-charset utf-8 -graft-points`); takes explicit (iso_relpath, source) graft entries
│   ├── growisofs.py    # burn (+ DeviceBusyError on sg lock, SIGINT double-press abort with BURN_ABORT_GRACE_S=5s)
│   ├── mount.py        # plain mount/umount (no sudo)
│   ├── udisks.py       # is_available, mount/unmount, loop_setup/loop_delete
│   ├── eject.py        # eject + close_tray + drive_status (CDROM ioctl, CDS_* constants)
│   ├── mediainfo.py    # detect_disc_capacity (Free Blocks for write-once, Track Size for rewritables; assumes growisofs spare=none — no format → no OSA)
│   ├── optical.py      # list_drives + resolve_device (sysfs sr* enum, interactive picker)
│   └── lsof.py         # find_device_holders, find_mount_users (optional)
├── archive/            # domain logic over tools/
│   ├── checksums.py    # sha512 verify (verify_slice per-file, used by extract on staging)
│   ├── config.py       # ArchiveConfig (incl. generation, dar_name), write_readme
│   ├── dar_archive.py  # DarArchive (slices, catalog, work-dir layout) + parse_dar_filename (chain/gen detection) + dar_basename + slice_number + find_disc_archives/DiscArchive (foldered vs legacy-flat disc discovery)
│   ├── disc.py         # DiscIO (mount/mount_with_retry/umount/eject/burn) + wait_for_burned_disc/iso_volume_label + find_sg_device + loop_mounted/LoopMountError (shared ISO loop-mount ctx used by create --pack-with, verify <iso>, extract --iso)
│   ├── labels.py       # --label patterns: Label.at(disc), parse_label, label_range
│   ├── plan.py         # raw units (make_units), fill orders, three-strategy planner (proposals/fill/improve), disorder score, disc_selection
│   ├── plan_sizing.py  # DiscLayout + measure(): sparse-tree size of one candidate raw disc in the v3 layout
│   ├── raw.py          # raw inventory (scan_raw_source/scan_attachment), checksum manifest, PAR2 sizing, reserved root names
│   ├── staging.py      # raw disc tree: reflink/hardlink/verified copy (stage), space check, remove_units
│   ├── sizing.py       # compute_slice_bytes, measure_compression_ratio
│   ├── unpack.py       # Unpacker: what is restored, dar runs in a second thread, moving; Record (marker)
│   ├── source_scan.py  # SourceScan + scan_source; SourceFile + list_source_files (auto-defer pool); scan_delta_bytes (incremental preview)
│   ├── disc_reader.py  # DiscReader/DiscFile: read past unreadable areas, zeros + recorded ranges, bounded failing reads
│   ├── par2_check.py   # check_par2(): PAR2 packet parser + block check → Par2Report (needed/available blocks, spots)
│   └── verify.py       # verify_disc(), _log_par2()
└── commands/           # one file per subcommand
    ├── create.py       # dispatch; DAR creation
    ├── create_raw.py   # raw planning preview, disc build, source cleanup prompt
    ├── burn.py
    ├── verify.py
    ├── extract.py      # disc sources (drive, inputs), raw/DAR dispatch
    ├── extract_dar.py  # DarRestore: copy and check discs, hints, keys, reports
    └── extract_raw.py  # copy raw discs, automatic repair
```

Layering: `commands/` → `archive/` → `tools/` → `shell/`. Lower layers never import from higher ones. `ui/` is cross-cutting and importable from every layer (it itself uses `shell.format` for byte formatting).

## Architecture (v5: build-then-burn separation)

**Raw mode (default):** `create` / `create -m raw` dispatches to `commands/create_raw.py` before dar dependency checks (planning: see the workflow section above). `archive/raw.py` inventories regular files/directories, rejecting links, special files and line-break filenames; stat signatures detect source changes before staging, and a tree signature of the staged payload detects changes during hashing, PAR2 and measurement. **On-disc layout v3:** `<name>/` (the `-n` value) holds the selected units with source-relative paths; attachments sit beside it; `README.txt` stays visible at the root with a `FILES` list of the disc root (payload folder, attachments, the hidden `.bd-archive/` folder); `.bd-archive/` holds `checksums.sha512`, `recovery.par2`, recovery volumes and the `raw-v3` marker. Attachment names must not collide (case-insensitive) with `-n`, `README.txt`, `.bd-archive` or the legacy v2 root metadata names (`is_reserved_root_name`). Checksums and PAR2 record disc-relative paths; `par2.create_disc` runs with `-B<disc-root>` over `<name>/*` and each attachment that holds data. The README is written after PAR2 and is covered by neither. `verify_disc` detects v3 by its marker first (payload = everything outside `.bd-archive/` except the root README), then legacy v2 (root `recovery.par2`/`checksums.sha512`, root metadata names excluded) and legacy v1 (`.bd-archive/` metadata, root payload); it verifies only the disc recovery index (payload `.par2` files are ordinary data). Without PAR2 it checks the complete payload against the SHA-512 manifest. Empty files/directories are preserved but not PAR2-protected. `mkisofs -print-size` after PAR2 and a post-build size check enforce a hard limit per disc; the manifest entry or ISO is published only after these checks. Compression, incrementals, packing and fill-level deferral require `-m dar`. `-m/--mode raw|dar` replaces the old `--raw` flag. Raw files open/copy directly; `extract` copies them with checks and automatic repair (READMEs contain no commands). `burn` permits unused space for any single-image set, while retaining the too-small check; the oversize-media guard still applies to sets of several discs, compared with the planned capacity.

Four subcommands form a pipeline. `create` previews disc count + last-disc fill before prompting for confirmation, so users can dry-run sizing without committing.

1. **`create -m dar`** (`commands/create.py`) reads disc capacity via `tools.mediainfo.detect_disc_capacity` (or `args.bytes`), scans the source, and computes slice sizing plus a disc-count estimate (optionally measuring the compression ratio via `--sample`). The internal dar archive name is `<-n value>-gen<N>` where N is 1 for a full archive and `base_gen + 1` for an incremental against `--base <catalog.dar>` (base gen parsed from the catalog filename via `archive.dar_archive.parse_dar_filename`, which also handles legacy pre-`-gen<N>` filenames as gen 1). Without `--label`, volume labels are `<truncated_name>_G<NN>_<NNNN>`, with a trailing `+` on a packed disc (`--pack-with`) — the name truncation budget is computed from the actual suffix length against `ISO9660_VOLUME_LABEL_MAX` (32); filenames inside the ISO keep the full name (a `--name` longer than 27 chars — `ISO9660_VOLUME_LABEL_MAX − 5` — is rejected outright). When `--base` is set, `tools.dar.list_catalog_paths` parses `dar -l` output to get the set of paths already in the predecessor, and `archive.source_scan.scan_delta_bytes` re-scans the source counting only new/modified files for the preview's archive-size estimate. The user confirms `Create N discs?` (default no) via `prompt_yn` before any heavy work begins (skip with `-y`). Then runs `tools.dar.create_sliced` with `--hash sha512 --min-digits 4 -Q` (plus `-z<algo>[:level] -am` when compression is enabled, `-A <ref_catalog>` for incrementals, `-P <path>` per excluded file from auto-defer) to slice the source into per-disc-sized `.dar` files in `<workdir>/tmp/`. par2 is generated **inline** via dar's `-E` hook (`bd_archive._par2_helper`) — the hook fires after each slice is fully written, so par2 reads the slice while it is still hot in the OS page cache, eliminating most SSD read traffic of the create phase. The helper receives the slice dir + basename via `BD_ARCHIVE_SLICE_DIR`/`BD_ARCHIVE_SLICE_BASENAME` environment variables (inherited through dar's `/bin/sh`) rather than `%p`/`%b` macros, which dar substitutes literally into the shell command where no quoting survives hostile paths; only `%N` (always digits) is passed inline. `-n` is validated up front (`_validate_name`: safe charset, no `-catalog` substring, no trailing `-gen<N>` — either would break the filename-based slice discovery), and create refuses to overwrite an existing catalog of the same name and generation. After dar completes, the catalog is isolated. For each slice in order: regenerate `README.txt` with the right disc number + generation and call `tools.mkisofs.build` (mkisofs `-iso-level 3 -udf -V <label> -publisher "bd-archive v<ver>" -input-charset utf-8 -graft-points`) to assemble `<project>/disc_NNNN.iso` directly from in-place files (no staging copies). **On-disc layout is foldered (v1.1+):** every file is grafted into a top-level folder named after the dar basename (`<name>-gen<N>/`) — slice, par2, sha512, and that archive's `README.txt`; there are no top-level files. extract/verify also still read pre-v1.1 flat discs (files at the root). **Catalog files go onto disc 1 and the last disc** — the discs between carry only their slice + par2 + README. Either one of the two is then enough to read any other disc; the master catalog that dar embeds at the end of the archive can start on an earlier disc than the last. Discs of older versions have the isolated catalog on disc 1 only. The slice size reserves `catalog_est` on every disc. After all ISOs are built, the isolated catalog is also copied to `<output>/<name>-gen<N>-catalog.*.dar` (plus its `.sha512` sidecar) so the user can keep it in their regular backup and use it as `--base` for future generations. The ISO file size is checked against the format-aware writable capacity as a hard limit; a missing par2 file (helper silently failed) hard-errors. After each ISO is built, the slice + par2 are deleted from `tmp/`; once all slices are processed, `tmp/` is wiped entirely. If `-w` was not supplied, the default `<output>/.bd-archive-work/` is also removed, so `<output>` ends up containing only the project folder and the persisted catalog.

   **Auto-defer** (`--min-last-disc-fill PERCENT`): when the projected last-disc fill is below PERCENT, the newest-by-mtime files are pushed to a future generation until either the threshold is met or the candidate pool is exhausted. For incrementals (`--base` given), the pool is "files whose relative path is not in the base catalog" — strictly conservative, so an already-archived file whose mtime has drifted on disk is never lost. For full archives (no `--base`), the pool is "all source files" with a loud warning that deferred files won't be archived anywhere until a later incremental picks them up. Deferred files become `-P <relpath>` flags on dar, glob-escaped by `tools.dar._glob_escape` — dar's `-P` masks are glob patterns, so an unescaped `[2024] trip/x.jpg` would exclude the wrong file. The preview block shows count, byte total, oldest mtime, and a sample of deferred paths before the confirm prompt.

   **Pack-with** (`--pack-with <disc.iso>`): packs the contents of a previous archive's **unburned** last-disc ISO onto this archive's disc 1, so a partial leftover disc gets filled instead of wasted. The leftover is loop-mounted via udisksctl (`_loop_mounted` in `commands/create.py`) twice: briefly at startup for inspection/validation (`_inspect_pack_iso` — must contain dar slices, must not contain this run's own `<name>-gen<N>` basename), and again only while disc 1's combined image is built. Sizing: the first slice gets its own budget `compute_slice_bytes(sizing_target − pack_iso_size, …)` fed to dar as `-S` (discs 2..N keep the full `-s` size); using the leftover *ISO's file size* over-counts its contents by the ISO metadata, which keeps the budget strictly conservative — the post-build hard fit check stays the real gate. `_pack_graft_entries` passes foldered-source folders through unchanged and re-folders legacy flat root files under their dar basename, so the combined disc is uniformly foldered (a previously-packed disc cascades). Same-chain packing works: a gen-N leftover + `--base` gen-N+1 yields one disc carrying both generations, and extract collects both in a single insertion. The summary warns that the original leftover ISO is **superseded** and must not be burned. `burn` is untouched — the combined image is an ordinary single-session ISO.
2. **`burn`** (`commands/burn.py`) iterates the discs of the project folder in order. `growisofs` streams disc folders through `mkisofs` or writes prebuilt ISO images byte for byte with `-use-the-force-luke=spare=none -dvd-compat -Z dev=image.iso`. The fit check rejects media too small for the padded write size. For multi-disc sets it also rejects media more than 5% larger than the **planned disc capacity** in the manifest (or the largest disc size when no capacity was recorded). `--skip-fit-check` disables both checks. SIGINT is trapped during the burn itself: a first `Ctrl+C` warns and is ignored (cancelling mid-burn coasters the disc), a second within `BURN_ABORT_GRACE_S` (= 5 s) terminates growisofs and bubbles up as `KeyboardInterrupt`. growisofs runs in its own session (`start_new_session=True`) so the tty's SIGINT does not reach it directly. growisofs's default post-burn tray eject is deliberately kept (we do **not** pass `notray`) — it's the only reliable way on Linux to invalidate the kernel's cached "Blank BD-R" view of the medium, without which `mount` keeps seeing the pre-burn blank state and udisks2 reports the disc as not-mountable. `wait_for_burned_disc` then waits for the burned disc in any drive (see above): unless `--no-close-tray`, tray-load burners get `eject -t` (close-tray) retried on the `_CLOSE_TRAY_SCHEDULE_S` schedule (`0, 5, 15, 30, 50` s — five attempts with 5/10/15/20s spacing); slim drives that can't motor the tray fall through to passive polling on `drive_status` (no prompt, no hard timeout — user pushes the disc in, Ctrl+C aborts). The post-burn verify mounts via `mount_with_retry` (polls up to `POST_BURN_MOUNT_TIMEOUT` = 60 s), then runs `verify_disc`. `VerifyResult.OK` continues, with `DiscVerification.accepted_damage` marking a disc kept within the limit for the summary. REPAIRABLE above the limit offers keep (`k`), retry (`r`) or cancel (`q`) without a default. A mount failure or BROKEN loops with a `Re-insert the disc … press Enter to retry` prompt as a last-resort safety net. Resumable via `--start N`; per-disc resume hints are logged on every cancel/error path. Catches `DeviceBusyError` from `tools/growisofs.py` (sg device locked) and offers an interactive retry — `tools.lsof.find_device_holders` is consulted to name the holding processes when available.
3. **`verify`** (`commands/verify.py`) dispatches on target type: block device → mount; directory → check directly; **`.iso` file → loop-mount via `tools.udisks.loop_setup` + check + tear down**. The ISO branch makes pre-burn dry-run trivial: run `create`, then `verify <project>/disc_0001.iso` to confirm the image is internally consistent before touching media. `verify_disc` checks the disc recovery index for raw discs and discovers DAR recovery indices recursively (`rglob`), so foldered discs, legacy flat discs, and packed discs (all archives checked in one pass) work alike.
4. **`extract`** (`commands/extract.py`) opens the first disc once. `find_raw_disc` selects the raw copy path (`_extract_raw_discs`, described above) or hands that disc to `commands/extract_dar.py:DarRestore`. `_DeviceSource` prompts for the first disc, with hints about disc 1 and the catalog, and then polls for further DAR discs and the keys `e` (finish), `c` (enter a catalog file) and `q` (quit). `_IsoSource` takes `-i/--input` folders and ISO images, mounting only the latter via `archive.disc.loop_mounted`. `_resolve_iso_paths` expands project folders to their sorted disc folders or `disc_*.iso` and de-duplicates.

   **Folders.** dar never writes to the output. `DarRestore` copies each disc to `<workdir>/incoming`, checks and repairs it there, and moves the slices to `<workdir>/slices`. `archive/unpack.py:Unpacker` unpacks them to `<output>/.bd-archive-work/unpack/<archive>/<run>` (always on the filesystem of the output, also with `-w`), every dar run into an empty folder of its own. At the end `Unpacker.move` renames the finished files into the output. An interrupted run folder ends in `.part`; only its files that are complete count later.

   **Two threads.** The main thread reads discs and keys, the `Unpacker` thread runs dar. A copied disc goes into `Generation.queue`; as soon as `Unpacker.open` finds a `Source` (catalog plus the slice with the layout), one dar run takes everything that is queued (`Generation.unpacking`). `Unpacker.lock` guards the shared state; errors of the thread are raised in the main thread by `check`. `Logger` writes each line in one call and clears a progress line first, so both threads can print.

   **What dar unpacks** follows from the catalog (`dar.list_entries`: size, mtime, and the slices of every entry): `Unpacker.wanted` lists the files that are neither in the output nor unpacked, and a run gets those whose slices are all there. Everything else goes into dar's `-]` exclude list, also recorded deletions. A copy is deleted once no wanted file needs it, except the slice dar opens the archive with. A file is complete if type, size and mtime match the catalog (`is_complete`): dar sets the mtime last, after the CRC check.

   **Known discs.** `Record` (the `.bd-archive-extract` marker, `EXTRACT_MARKER_NAME`) holds the chain name and, per generation, the discs of which nothing is missing (`discs`) and those that were inserted but are not completely restored (`incomplete`, only used for the lines at the end: `Disc 1-3: missing, files listed in missing-files.txt` names discs that were never inserted, `Disc 4: needed again, 1 file incomplete` those that were); markers of older versions have only the chain name. `Unpacker` keeps a second one in the unpack folder. A known disc is not copied (`DarRestore._use_without_copying`). If it is disc 1 or the last disc and others are queued for that, its slice and catalog are only linked into `slices`, and it is ejected as soon as dar has another slice open (`dar.Running.has_left` looks at `/proc/<pid>/fd`; dar has one slice open at a time and keeps layout and catalog in memory). With `-i` such inputs are read after all others.

   **Moving.** The newest generation that is in the output or has discs in this run decides what the output shall hold (`Unpacker.final`); an older one restores only what still matches it. Existing files are replaced only if a report lists them, or if they belong to an older generation and were not modified after the marker was written; anything else was changed by the user and stays. The same goes for recorded deletions. Without the catalog of the newest generation in the output, a run with older discs stops before it moves anything. Permissions come from the catalog. If a generation changed only the attributes of a file, dar applies them to an empty stand-in in the run folder, from which `move` copies them.

   **DAR chain restore.** The output dir must be empty (modulo workdir + the two report files) or a previous extract target: `_check_output_dir` refuses foreign content up front. The marker is written at chain adoption; on a re-run it must match the inserted discs' chain (mismatch aborts) and, on packed discs, short-circuits the chain picker. Each disc is resolved via `archive.dar_archive.find_disc_archives` — per-archive top-level folders on foldered (v1.1+) discs, root files on legacy flat discs, with chain/gen always parsed from the slice *filenames* (folder names are only a location hint). On the first disc, a single chain is adopted automatically; a packed disc carrying several chains triggers a numbered picker (`_prompt_chain`). Once the chain is adopted, foreign archives are ignored with a notice, and several generations of the wanted chain on one packed disc (gen-N tail + gen-N+1 head) all copied in a single insertion. Generations keep their basename, which covers legacy bare names (`<name>`) as well as `<name>-gen<N>`. For each disc: copy slice + sha512 sidecar (and that generation's catalog, until one is in `slices`) in a single disc-read pass — par2 is **not** copied — then eject. The par2 repair path re-resolves each slice's on-disc directory (`DiscArchive.rel_dir`) on the re-mount. A catalog that fails its SHA-512 is dropped, so the next disc carrying one is used. Slices are verified via SHA-512, with par2 fetch + repair on damage. Generations that were not collected cause a warning: their file contents are missing and their deletions are not applied.

   dar 2.7 can exit 0 on per-file CRC errors, so the wrapper parses `Error while restoring <path> : Bad CRC`. Such files are moved to the output if it has nothing better, and listed in `corrupted-files.txt`. Any other failure of dar stops the run with dar's output.

   **Partial disc sets.** dar asks for missing slices on `/dev/tty`. `tools.dar` runs it with `start_new_session=True` so it has no controlling terminal and declines these prompts automatically. `_kill_group` terminates the whole dar process group when a run is cancelled.

   `Unpacker.open` chooses how dar reads a generation:

   - **Random access** needs the slice layout and a catalog. The layout is on the first and the last slice. dar looks for the last one (`dar.has_last_slice`); if only slice 1 is there, `-affs` (`--alter=force-first-slice`, dar 2.8.0) makes it read that. The isolated catalog comes from disc 1 or the last disc, from `--catalog` or from `c` (`resolve_catalog` checks its name). If the last slice is there without an isolated catalog, the embedded one is isolated into `slices`, provided that every slice holding part of it is there. An isolated catalog of dar 2.9.0 or later (format 12) also holds the layout (`dar.catalog_has_layout`); this path is untested until that version is released.
   - **Sequential read** (`Unpacker.open_sequential`) is the last resort at the end, with slice 1 but an older dar or without a catalog. It restores up to the first missing slice.

   If neither is possible, `e` does not finish. After `q` or Ctrl+C the copies and unpacked files stay, and the next start with the same output continues with them.

   **Folders on missing slices.** dar stores a folder's EA and FSA in the slice holding the folder's entry, not in the catalog. In random access it creates the folder, fails to read them and leaves out everything below, even files on supplied slices. `tools.dar._create_folders` therefore runs folder-only passes (`-X '*' -X '.*'`) before the file pass: each pass enters the folders the previous one created, with the overwriting policy `{D&~D}[Op] Oo` keeping dar from reading their attributes again. `--fsa-scope extX` is needed as well, because on leaving a folder dar looks for an HFS+ creation date in its FSA. The passes use `--comparison-field=mtime`, so read-only folders stay writable until the file pass sets their permissions. Permissions and times come from the catalog; only the EA (including ACLs) and chattr flags of folders on missing slices are absent until their disc is supplied.

   `Unpacker.move` returns what is missing or damaged by comparing the output with the catalogs. `missing-files.txt` lists files and folders without their attributes, and disappears when nothing is missing. Files that are only partly on the supplied discs are not put into the output. `corrupted-files.txt` lists bad CRCs and unrepairable slices, and loses entries that were replaced. `_write_report` and `_remove_reports` only replace or remove regular files with the tool's report header. A name collision with restored data uses `<stem>.bd-archive.txt` when available.

**SSD-friendly tip:** pass `-w /dev/shm/bd-extract` (or any tmpfs path) to keep the staging copy in RAM. On a 25 GB-slice + 32 GB-RAM box this means **zero SSD writes for slice payload** during extract. Falls back to SSD staging automatically if `-w` is not given.

The build-then-burn separation makes mid-burn sizing failures **constructively impossible**: the ISO exists and is size-checked before any drive is touched. `burn` is a pure file-to-device copy.

`archive/verify.py:verify_disc` is shared between standalone `verify` (block device / dir / ISO file) and the post-burn check inside `burn`. PAR2 remains preferred for protected data: `check_par2` checks both data and recovery packets in one read, without an additional SHA-512 payload read. For repairable damage, `verify_disc` compares `100 * (needed + recovery_blocks - available)` with `max_damage * recovery_blocks` for each PAR2 set, counting lost recovery blocks too. Every set must be within the limit. The rounded display is independent of this comparison. Without the raw recovery index, verification reads `.bd-archive/checksums.sha512` relative to the disc root and requires coverage of every payload file. Unprotected DAR slices and catalogs use their sibling `.sha512` files; mixed protected/unprotected archives on packed or legacy flat discs are checked together. PAR2 failures never fall back to SHA-512 to mask recovery damage. The checksum reader supports GNU filename escapes, rejects paths outside its base directory, and reports byte progress. `extract` continues to use `archive/checksums.py:verify_slice` on staging and fetches PAR2 only when a slice fails.

### Slice sizing (`archive/sizing.py`)

Raw capacity from `tools.mediainfo.detect_disc_capacity` is `Free Blocks` for write-once media (BD-R, DVD-R — the per-burn writable remainder) and falls back to `Track Size` when `Free Blocks` is 0 (rewritable formatted media — DVD+RW, BD-RE, where `Free Blocks` doesn't apply). This assumes the burn step keeps BD-R unformatted via growisofs's `-use-the-force-luke=spare=none` (see `tools/growisofs.py`): without the implicit format step, no Outer Spare Area is reserved, so the nominal `Free Blocks` figure (~25.03 GB on a 25 GB SL BD-R, 12219392 blocks × 2048) is fully writable. If `spare=none` is ever removed, the drive will format with a default OSA (~256 MiB on SL BD-R) and `Free Blocks` will over-report; in that case capacity must instead come from the MMC-6 32h format-type descriptor in `READ FORMAT CAPACITIES`. The two changes are coupled — see commit 43fce62 for the descriptor-walk variant.

`archive.disc.prepare_disc_capacity` handles both `create` modes without `-b` and
every `burn`, including `--skip-fit-check`. It asks before formatting a blank,
unformatted BD-RE, even with `create -y`. Enter confirms and `n` cancels the command.
After confirmation it rechecks the selected drive for `Mounted Media: 43h, BD-RE`,
`Disc status: blank` and `unformatted:` before running `dvd+rw-format` with live
progress. It reads capacity again and stops on failure or missing capacity.
`tools.mediainfo.detect_disc_capacity` remains read-only.

`cmd_create` then subtracts `DISC_END_MARGIN = 1 MiB` from this raw capacity to derive `sizing_target` (absorbs ISO9660+UDF metadata growth that exceeds the slice estimate). `compute_slice_bytes(sizing_target, catalog_est, redundancy)` further subtracts `catalog_est + PAR2_AND_MISC_OVERHEAD` per disc (catalog scales with file count via `archive.source_scan.scan_source`; `PAR2_AND_MISC_OVERHEAD = 4 MiB` covers par2 index/packet/block-rounding overhead), divides by `(100 + redundancy)/100`, and floors to a MiB boundary. The post-build ISO size check against the full `raw_capacity` is the hard final gate.

### Output / workdir layout

- `<output>/discs_<date>_<time>/` — the project folder of one run with `disc_NNNN/` folders or `disc_NNNN.iso` images and `manifest.json`, the canonical "what gets burned" artifact. `cmd_burn` reads it as `-i`. Inside each ISO (v1.1+): one top-level folder per archive named `<name>-gen<N>` holding slice + par2 + sha512 + that archive's README (+ catalog on disc 1 and the last disc); a `--pack-with` disc 1 has two or more such folders.
- `<workdir>/tmp/` — ephemeral working dir for dar slices, par2 files, README during `cmd_create`. Wiped before `cmd_create` returns. `<workdir>` defaults to `<output>/.bd-archive-work/` and is also removed in that case; if the user supplied `-w` (e.g. a tmpfs path) it's left intact apart from the `tmp/` cleanup.
- For `cmd_extract`: `<workdir>/incoming/` holds the disc being copied (and lazy-fetched par2 during a repair), `<workdir>/slices/` the checked copies, `<output>/.bd-archive-work/unpack/` the unpacked files, also with `-w`. All of it is removed at the end; the folder given with `-w` itself stays.

`manifest.json` connects `create` to `burn` (`disc_folder.load_disc_set`). ISO sets also load without it, from their sorted `disc_*.iso` (zero-padded so lexical = numerical sort). Renaming disc folders or ISOs breaks `cmd_burn`.

### Subprocess wrapper

`shell/runner.py:run()` has three output modes. **Default** streams subprocess output line-by-line with a `[label]` prefix — fine for tools that emit `\n`-terminated lines. **`capture=True`** buffers stdout/stderr into the returned `CompletedProcess` so callers can parse it. **`passthrough=True`** lets the child inherit our stdout/stderr directly — needed for tools that paint progress via `\r` (par2 repair: "Scanning: X%" updates rewrite a single line, which the default streamer would buffer until the next `\n`). **`output_transform=`** streams `\r`- and `\n`-terminated records through a callable instead; `tools.par2.verify` (staged DAR slices) uses `ui.par2_progress.Par2ScanProgress` to turn par2's per-file `Opening:`/`Target:`/`Could not read` output into one live scan line (progress, throughput, ETA, file being read) plus permanent `[WARN]` lines for damaged, missing and unreadable files, and calls its `finish()` after par2 exits. `FileScanProgress` shows the same live line for files bd-archive reads itself (`check_par2`, raw copies). `Par2RepairProgress` groups the output of `par2 repair` for raw copies: it drops only lines that repeat bd-archive's own numbers, passes unknown lines through, and `tools.par2.repair` prints par2's complete output if it fails. `Par2CreateProgress` does the same for `par2 create` (`tools.par2.create_disc` and, via the `[par2]`-labelled hook output relayed inside DAR's output, `tools.dar.create_sliced`): one live line for Opening/Constructing/Processing, with throughput and ETA from block size × source block count; the default streaming mode flushes each line so relayed hook output arrives live. par2's exit codes are precise (0=OK, 1=REPAIRABLE, 2=BROKEN) so `tools.par2.verify` reads the result from the return code and doesn't need to capture stdout. `check=True` raises `CalledProcessError`; pass `check=False` when a non-zero exit is informational rather than fatal.

SIGINT handling: children share the parent's process group, so a tty Ctrl+C reaches them too. The wrapper waits up to 5 s for the child to exit, then escalates `terminate()` → wait 5 s → `kill()`. `_check_sigint` converts `returncode == -SIGINT` into `KeyboardInterrupt` on the way out, so the top-level handler in `cli.py` emits a single uniform cancel banner (exit 130) instead of a noisy `CalledProcessError`. `tools/growisofs.py` and `tools/dar.py` opt out of this default in different ways: growisofs runs in `start_new_session=True` and installs its own two-press SIGINT handler so a single accidental Ctrl+C does not coaster a BD-R; dar shares our group so it gets the user's SIGINT directly and we just join + escalate.

### CLI-level error handling

`cli.py:main()` catches `KeyboardInterrupt` (exit 130 with a newline-prefixed "Cancelled by user" banner — the newline matters because progress lines use bare `\r`), `EOFError` (treated same as Ctrl+C, e.g. Ctrl+D at a prompt), `subprocess.CalledProcessError` (prints `tool failed (exit N)` instead of a traceback, since the child's output has already streamed via `shell.runner`), `FileNotFoundError`, and `PermissionError`. Subcommand code can `sys.exit(N)` or raise — both paths produce a coherent terminal experience.

## Conventions

- **Deliberate strictness — do not re-flag these in reviews:**
  - `--name` rejects spaces, umlauts and anything outside `[A-Za-z0-9._+-]` **on purpose**. The name is baked into dar slice filenames, on-disc folder names, discovery globs and the volume label of media meant to be readable decades from now on unknown systems — maximum portability beats naming comfort. Relaxing the charset would be a policy change, not a bugfix.
  - With `--max-damage 0`, any damaged spot exceeds the limit, even if all recovery blocks are readable. Above the limit, keeping a repairable disc requires an explicit `k`. BROKEN discs can never be accepted, even with `--max-damage 100`.
- All user-facing output goes through `ui.logger.Logger` (`log.info/ok/warn/error/step/banner`). Don't `print()` directly for status messages — colors auto-disable on non-TTY via `_c()`.
- Status lines of the DAR restore start with what they are about, then a colon and a short state: `Disc 5: already restored, skipped`, with several generations `Gen 2, disc 3: ...` (`Unpacker.label`). Same fact, same words; no full sentences, no trailing period or dots. What the code calls a chain is called archive in everything shown to the user.
- Interactive prompts use `ui.prompts.prompt_disc()` (insert-disc gate, supports `q` to cancel; sleeps 3 s after Enter so the drive has time to spin up) and `prompt_yn()`. Keep them — the tool is interactive by design.
- Long-running file ops (slice copy, sha512) wrap themselves in `ui.progress.Progress` (≥ 50 MiB threshold; smaller files copy silently to avoid spam). TTY mode rewrites a single line via `\r`; non-TTY falls back to periodic full lines.
- The version comes from git tags via hatch-vcs (`[tool.hatch.version] source = "vcs"` in `pyproject.toml`; `src/bd_archive/_version.py` is generated, `__init__.py` falls back to importlib metadata). `bd_archive.__version__` is embedded in the burned ISO's publisher field. Tag a new version when changing on-disc layout.
- Tool wrappers in `tools/` should be thin: build the argv, call `run()`, parse minimally. Domain decisions belong in `archive/` or `commands/`.
- `cli.py` registers `argcomplete.autocomplete(parser)`; the `# PYTHON_ARGCOMPLETE_OK` marker on line 1 is required for the global-completion hook. README documents the user-side setup.

## Disc capacity changes and burn tests

- When changing the capacity calculation, check the reported writable size critically instead of
  trusting it, and consider how the burn options affect the usable space (see "Slice sizing").
- `DISC_END_MARGIN` (1 MiB) covers extra space needed while creating the disc contents. The
  finished ISO may use it: the final check compares the actual space needed, including rounding
  up to 32-KiB write blocks, with the full writable capacity. Do not subtract a second margin there.
- Before merging a change to the capacity calculation, also test it with a real, suitable test disc.
- Before any test that writes to a disc, check on the inserted disc itself that it is rewritable.
  Use BD-RE for Blu-ray burn tests. If the disc is a BD-R or it is unclear whether it is
  rewritable, stop before writing and ask for a suitable test disc. This applies to tests only;
  regular archive burns on BD-R remain possible. This rule does not allow overwriting or erasing data.

## Working on this project

Always use the project-local venv at `.venv/` for any Python invocation — `python`, `pip`, `ruff`, `bd-archive`, etc. Activate it (`source .venv/bin/activate`) or call the binary directly (`.venv/bin/python`, `.venv/bin/ruff`, `.venv/bin/bd-archive`). Never run `pip install` or `python3` against the system interpreter. If `.venv/` does not exist, create it per the "Running" section above before doing anything else.

Implementation plans under `docs/plans/` are local scratch — gitignored and never committed.
