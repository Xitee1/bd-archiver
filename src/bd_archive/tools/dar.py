import contextlib
import os
import re
import signal
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from bd_archive.shell.runner import run
from bd_archive.ui.par2_progress import Par2CreateProgress

# dar 2.7 prints "Error while restoring <path> : Bad CRC, data corruption
# occurred" when a file's per-file CRC fails during extract. dar logs this
# and **continues**, writing the partial/corrupt bytes to disk and exiting
# with code 0 anyway — so we cannot rely on the exit code to detect
# corruption. We parse the message instead.
_BAD_CRC_RE = re.compile(r"Error while restoring (.+?) : Bad CRC")

# Printed per file when dar wanted a slice we don't have and the missing
# slice question was answered "no" (see the no-terminal note on extract()).
# dar still creates the entry, so these paths exist in the output as
# 0-byte placeholders — the caller has to deal with them.
_SKIPPED_RE = re.compile(r"^(.+) not restored \(user choice\)$")

# Follows the line above when the entry is a folder: dar leaves out
# everything below it, including files stored on the supplied slices.
_FOLDER_SKIPPED = "No file in this directory will be restored."

# An incremental deletes a file that is not in the output, because an
# earlier generation could not restore it. dar counts that as a failure
# and exits with 5, although nothing is left to do.
_ALREADY_ABSENT_RE = re.compile(r"^Error while restoring .+ : Cannot remove non-existent file")
_FAILED_COUNT_RE = re.compile(r"^(\d+) inode\(s\) failed to restore")
_EXIT_DATA_ERROR = 5

# Keeps dar from reading the attributes (EA and FSA) of folders that
# already exist in the output. The overwriting policy covers entering a
# folder; everything else is overwritten as with -wa alone. On leaving a
# folder dar reads its FSA again to look for an HFS+ creation date, which
# Linux cannot set anyway, so that family is left out.
_KEEP_FOLDER_ATTRIBUTES = ["-/", "{D&~D}[Op] Oo", "--fsa-scope", "extX"]

# Lines a folder pass prints without anything being wrong.
_FOLDER_PASS_ROUTINE_RE = re.compile(
    r"^(No terminal found .*|Auto detecting .*|.+ not restored \(user choice\)|"
    rf"{re.escape(_FOLDER_SKIPPED)}|)$"
)

# A slice dar cannot do without: sequential read stops at the first hole
# (first pattern), random access needs the final slice because the slice
# layout lives in its trailer (second pattern). Either way dar aborts the
# run with exit code 4 after restoring whatever came before.
_MISSING_SLICE_RE = re.compile(r"User refused to continue while asking: (\S+) is required")
_MISSING_LAST_RE = re.compile(r"The last file of the set is not present")

# Stands in for the final slice, whose name dar does not print (it does
# not know it either — that is the point).
LAST_SLICE = "the last slice of the set"

# First version with --alter=force-first-slice.
FORCE_FIRST_SLICE_VERSION = (2, 8, 0)

# dar's -P masks are glob patterns, not literal paths: an unescaped
# "photos/[2024] trip/x.jpg" would exclude a *different* file matching
# the bracket expression and keep the intended one. Wrapping each glob
# metacharacter in [] (like Python's glob.escape) makes the mask match
# the path literally — verified against dar 2.7.
_GLOB_META_RE = re.compile(r"[*?\[]")


def _glob_escape(path: str) -> str:
    return _GLOB_META_RE.sub(lambda m: f"[{m.group(0)}]", path)


def create_sliced(
    base_path: Path,
    source: Path,
    slice_bytes: int,
    compression: str,
    comp_level: str | None,
    execute_hook: str | None = None,
    ref_catalog: Path | None = None,
    excludes: list[str] | None = None,
    first_slice_bytes: int | None = None,
):
    """Create a sliced dar archive with sha512 hashes.

    If execute_hook is set, dar invokes it via -E once each slice has
    been completed (verified against dar 2.7.17). This is used by
    cmd_create to run par2 on each slice while its bytes are still in
    the OS page cache.

    If ref_catalog is set, dar runs in incremental mode (`-A <ref>`):
    only files new or changed relative to that reference catalog are
    archived. Pass the basename of the catalog without the
    ``.NNNN.dar`` suffix (dar accepts the catalog basename and finds
    the slice files itself).

    If excludes is set, each entry is passed to dar as ``-P <path>``,
    excluding that exact relative subpath from the archive. Entries are
    treated as literal paths: glob metacharacters are escaped before
    being handed to dar (whose -P masks are glob patterns). Used by
    auto-defer to push specific files to a later generation.

    If first_slice_bytes is set and differs from slice_bytes, dar
    produces a first slice of that size and subsequent slices of
    slice_bytes (``-S <first> -s <rest>``). Used by --pack-with so the
    first slice fits the space a packed leftover ISO leaves on disc 1.
    """
    cmd = [
        "dar",
        "-c",
        str(base_path),
        "-R",
        str(source),
    ]
    if first_slice_bytes is not None and first_slice_bytes != slice_bytes:
        cmd += ["-S", str(first_slice_bytes)]
    cmd += [
        "-s",
        str(slice_bytes),
        "--hash",
        "sha512",
        "--min-digits",
        "4",
        "-Q",
    ]
    if compression != "none":
        flag = f"-z{compression}"
        if comp_level:
            flag += f":{comp_level}"
        cmd += [flag, "-am"]
    if ref_catalog is not None:
        cmd += ["-A", str(ref_catalog)]
    if excludes:
        for path in excludes:
            cmd += ["-P", _glob_escape(path)]
    if execute_hook is None:
        run(cmd, label="dar")
        return
    cmd += ["-E", execute_hook]
    # The hook's PAR2 progress arrives inside DAR's output; show it on one live line.
    progress = Par2CreateProgress("  [dar] ")
    try:
        run(cmd, output_transform=progress)
    finally:
        print(progress.finish(), end="", flush=True)


def list_catalog_paths(catalog_base: Path) -> set[str]:
    """Return the set of relative paths stored in a dar catalog.

    Runs ``dar -l <catalog_base>`` and parses the listing. dar's
    entry lines use tab separators between the user, group, size, date,
    and filename columns — the filename is always the last tab-separated
    field. Header and separator lines lack tabs entirely, so the
    "contains a tab" filter is sufficient to discard them.

    Deliberately no ``-as`` filter: an incremental (gen ≥ 2) catalog
    records unchanged files as unsaved reference entries, and ``-as``
    would hide those — making every file archived in an earlier
    generation look "new" to the delta preview and the auto-defer pool.
    Directories are included; the consumer treats the set as "anything
    dar already knows about", which keeps the filter conservative.
    """
    r = run(["dar", "-l", str(catalog_base), "-Q"], capture=True, check=True)
    paths: set[str] = set()
    for line in r.stdout.splitlines():
        if "\t" not in line:
            continue
        path = line.split("\t")[-1].rstrip()
        if path:
            paths.add(path)
    return paths


# The first column group of a folder in dar's listing ends with its
# permissions and owner.
_LISTED_FOLDER_RE = re.compile(r"\]\s+d[-rwxsStT]{9}\s")


def list_saved_files(catalog_base: Path) -> list[str]:
    """Return the relative paths whose content this generation stores,
    without folders and without entries that are unchanged or removed."""
    r = run(["dar", "-l", str(catalog_base), "-as", "-Q"], capture=True, check=True)
    files: list[str] = []
    for line in r.stdout.splitlines():
        fields = line.split("\t", 4)
        if len(fields) == 5 and not _LISTED_FOLDER_RE.search(fields[0]):
            files.append(fields[4])
    return files


# Listing line of an entry: data status, other columns, "*" on hard links,
# permissions.
_LISTED_ENTRY_RE = re.compile(r"\[(.{5})\]\[.*\] ([ *])([a-z-][-rwxsStT]{9})\s")
_LISTED_REMOVED_RE = re.compile(r"\[--- REMOVED ENTRY ----\] \(.*?\) \[.\] (.+)")


@dataclass(frozen=True)
class CatalogEntry:
    """One path in a generation's catalog.

    An incremental's catalog describes every path of the source.
    `has_data` tells whether this generation stores the content.
    """

    mode: str = ""  # as in `ls -l`
    size: int = 0
    mtime: str = ""  # as from time.ctime()
    has_data: bool = False
    hard_link: bool = False
    removed: bool = False

    @property
    def is_folder(self) -> bool:
        return self.mode.startswith("d")


def list_entries(base: Path, sequential: bool = False) -> tuple[dict[str, CatalogEntry], bool]:
    """List an archive or isolated catalog; returns the entries and whether
    the listing is complete.

    `sequential` reads the slices themselves, which lists everything up to
    the first missing slice without needing a catalog. The new session
    makes dar decline missing slices, see extract().
    """
    cmd = ["dar", "-l", str(base), "-Q", "-ay"]  # -ay: sizes in bytes
    if sequential:
        cmd.append("--sequential-read")
    r = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        errors="surrogateescape",
        start_new_session=True,
    )
    entries: dict[str, CatalogEntry] = {}
    for line in r.stdout.split("\n"):
        if m := _LISTED_REMOVED_RE.fullmatch(line):
            entries[m[1]] = CatalogEntry(removed=True)
            continue
        fields = line.split("\t", 4)
        m = _LISTED_ENTRY_RE.match(fields[0])
        if m is None or len(fields) != 5:
            continue
        entries[fields[4]] = CatalogEntry(
            mode=m[3],
            size=int(fields[2]),
            mtime=fields[3],
            has_data=m[1] in ("Saved", "InRef"),
            hard_link=m[2] == "*",
        )
    return entries, r.returncode == 0


def installed_version() -> tuple[int, ...]:
    r = run(["dar", "-V"], capture=True, check=True)
    m = re.search(r"dar version (\d+(?:\.\d+)*)", r.stdout)
    return tuple(int(part) for part in m[1].split(".")) if m else (0,)


def has_last_slice(base_path: Path) -> bool:
    """True if the archive's last slice is among the supplied ones. Reads
    only the archive header; for the new session see extract()."""
    r = subprocess.run(
        ["dar", "-l", str(base_path), "-Q", "-aheader"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        start_new_session=True,
    )
    return _MISSING_LAST_RE.search(r.stdout) is None


def isolate_catalog(base_path: Path):
    """Isolate the catalog into a separate dar archive with sha512 hashes."""
    run(
        [
            "dar",
            "-C",
            str(base_path) + "-catalog",
            "-A",
            str(base_path),
            "--hash",
            "sha512",
            "--min-digits",
            "4",
            "-Q",
        ],
        label="dar",
        check=True,
    )


def compress(archive_path: Path, source: Path, compression: str, comp_level: str | None):
    """Create an unsliced dar archive (used for compression-ratio sampling)."""
    cmd = ["dar", "-c", str(archive_path), "-R", str(source), "-Q"]
    if compression != "none":
        flag = f"-z{compression}"
        if comp_level:
            flag += f":{comp_level}"
        cmd += [flag, "-am"]
    run(cmd, label="dar")


def _kill_group(proc: subprocess.Popen, grace_s: int = 5) -> None:
    """Terminate a start_new_session child and everything it spawned.

    proc.terminate() would only reach the child itself; dar shells out
    (e.g. for -E hooks), so we signal the process group it leads. Falls
    back to the plain child signals if the group is already gone.
    """
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(os.getpgid(proc.pid), sig)
        except (ProcessLookupError, PermissionError):
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        try:
            proc.wait(timeout=grace_s)
            return
        except subprocess.TimeoutExpired:
            continue
    proc.wait()


@dataclass
class ExtractResult:
    """Outcome of one `dar -x` run.

    `returncode` alone is not enough to judge a restore: dar exits 0
    even when per-file CRC errors occurred, and exits 4 when it gave up
    on a missing slice after already restoring part of the archive.

    What is missing because its slice is absent: `skipped` names files,
    `skipped_folders` folders left out with everything below them, and
    `bare_folders` folders restored without their attributes (EA and FSA).
    """

    returncode: int
    corrupted: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    skipped_folders: list[str] = field(default_factory=list)
    bare_folders: list[str] = field(default_factory=list)
    missing_slice: str | None = None


# Announces an entry with -vt, before dar restores it. By then the entry
# announced before is finished.
_RESTORING_RE = re.compile(r"^Restoring file's (data|EA|FSA): (.+)$")


def _run_extract(
    cmd: list[str], quiet: bool = False, on_restoring: Callable[[str], None] | None = None
) -> tuple[ExtractResult, list[str]]:
    """Run one `dar -x`; returns the parsed result and dar's output lines.

    `on_restoring` gets the path of every entry whose data dar is about to
    restore."""
    if on_restoring is not None:
        cmd = [*cmd, "-vt"]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="surrogateescape",
        start_new_session=True,
    )
    assert proc.stdout is not None

    result = ExtractResult(returncode=0)
    lines: list[str] = []
    already_absent = failed = 0
    try:
        with proc.stdout:
            for line in proc.stdout:
                if on_restoring is not None and (m := _RESTORING_RE.match(line.rstrip("\n"))):
                    if m[1] == "data":
                        on_restoring(m[2])
                    continue
                lines.append(line.strip())
                if not quiet:
                    print(f"  [dar] {line}", end="")
                if m := _BAD_CRC_RE.search(line):
                    result.corrupted.append(m.group(1).strip())
                elif m := _SKIPPED_RE.match(line.strip()):
                    result.skipped.append(m.group(1).strip())
                elif line.strip() == _FOLDER_SKIPPED and result.skipped:
                    result.skipped_folders.append(result.skipped.pop())
                elif m := _MISSING_SLICE_RE.search(line):
                    result.missing_slice = m.group(1).strip()
                elif _MISSING_LAST_RE.search(line):
                    result.missing_slice = LAST_SLICE
                elif _ALREADY_ABSENT_RE.match(line):
                    already_absent += 1
                elif m := _FAILED_COUNT_RE.match(line.strip()):
                    failed = int(m.group(1))
        proc.wait()
    except BaseException:
        # Own session → the tty's SIGINT never reached dar; kill it here.
        # Signal the whole process group (dar is its leader, see
        # start_new_session) so nothing it spawned outlives the cancel.
        _kill_group(proc)
        raise
    only_absent = already_absent > 0 and failed == already_absent
    if proc.returncode != _EXIT_DATA_ERROR or not only_absent:
        result.returncode = proc.returncode
    return result, lines


def _create_folders(cmd: list[str]) -> list[str]:
    """Create the archive's folders in the output before random access
    restores the files; returns those whose attributes were unreachable.

    dar reads a folder's EA and FSA right after creating it. They are
    stored in the slice holding the folder's entry. If that slice is
    absent, dar gives up on the folder and everything below it, although
    the files may be on supplied slices. The folder itself exists by then,
    so another pass with _KEEP_FOLDER_ATTRIBUTES enters it and gets to the
    folders below. Folders with reachable attributes get them here.

    `--comparison-field=mtime` leaves the permissions to the file pass: a
    read-only folder could not be filled otherwise.
    """
    cmd = [*cmd, "--comparison-field=mtime", "-q", "-X", "*", "-X", ".*"]
    bare: list[str] = []
    shown: set[str] = set()
    while True:
        result, lines = _run_extract(cmd + (_KEEP_FOLDER_ATTRIBUTES if bare else []), quiet=True)
        if result.missing_slice is not None:
            # The archive cannot be opened; the file pass reports it.
            return bare
        for line in lines:
            if line not in shown and not _FOLDER_PASS_ROUTINE_RE.match(line):
                shown.add(line)
                print(f"  [dar] {line}")
        new = [folder for folder in result.skipped_folders if folder not in bare]
        if not new:
            return bare
        bare += new


def extract(
    base_path: Path,
    output_dir: Path,
    catalog_base: Path | None = None,
    overwrite: bool = False,
    sequential: bool = True,
    force_first_slice: bool = False,
    only: Path | None = None,
    skip: Path | None = None,
    on_restoring: Callable[[str], None] | None = None,
) -> ExtractResult:
    """Extract a dar archive, skipping whatever slices are absent.

    dar asks the user to provide missing slices. It reads that answer
    from `/dev/tty`, **not** from stdin, so piping anything into the
    child cannot answer it — with a terminal attached dar simply blocks
    forever. Running it in its own session (`start_new_session=True`)
    removes the controlling terminal, which puts dar in its documented
    "No terminal found for user interaction" mode: every question is
    answered negatively, i.e. missing slices are skipped instead of
    waited for. That is what makes a partial slice set restorable
    unattended.

    Side effect of that isolation: dar no longer receives the tty's
    SIGINT, so KeyboardInterrupt has to terminate it explicitly.

    `sequential` picks the read mode:

    * True (default) — `--sequential-read`, the tape-like mode that
      works without a usable catalog but must start at slice 1 and
      cannot skip a gap: refusing a missing slice aborts the run
      (exit 4, `missing_slice` set) with whatever came before restored.
    * False — random-access mode, which needs a catalog (`catalog_base`
      or the one at the end of the last slice) plus the archive's final
      slice, whose trailer holds the slice layout. With
      `force_first_slice` and a `catalog_base`, the first slice takes
      its place (FORCE_FIRST_SLICE_VERSION). In exchange it
      restores from any subset of the remaining slices, reporting each
      unreachable file in `skipped` (dar leaves those behind as 0-byte
      placeholders). Folders are created first (see _create_folders);
      those whose attributes are on an absent slice are in
      `bare_folders`. Without the slice it needs, dar refuses to open
      the archive at all and `missing_slice` comes back as LAST_SLICE.

    Set overwrite=True to make dar replace existing files without
    prompting (`-wa`). Required when extracting an incremental on
    top of a previously-extracted generation, where later gens
    update files that earlier gens already restored. dar deletes the
    existing file before it looks for the slice with the new content.

    `only` and `skip` are files with one relative path per line: restore
    nothing else, or leave these out (a folder with everything below it).
    For `on_restoring` see _run_extract().
    """
    cmd = ["dar", "-x", str(base_path), "-R", str(output_dir)]
    if sequential:
        cmd.append("--sequential-read")
    if overwrite:
        cmd.append("-wa")
    if catalog_base is not None:
        # -A uses the isolated catalog as rescue source — handles
        # corruption of the in-archive catalog (PAR2 covers slice
        # bytes but the embedded catalog inside the slice can still
        # be lost past PAR2's repair threshold), and is what makes
        # random-access mode work on a partial slice set.
        cmd += ["-A", str(catalog_base)]
    if only is not None:
        cmd += ["-[", str(only)]
    if skip is not None:
        cmd += ["-]", str(skip)]
    if sequential:
        return _run_extract([*cmd, "-O"], on_restoring=on_restoring)[0]

    if force_first_slice:
        cmd.append("-affs")
    bare_folders = _create_folders(cmd)
    result, _ = _run_extract([*cmd, "-O", *_KEEP_FOLDER_ATTRIBUTES], on_restoring=on_restoring)
    result.bare_folders = bare_folders
    return result
