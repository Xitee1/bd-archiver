import contextlib
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

from bd_archive.archive.dar_archive import find_disc_archives
from bd_archive.archive.disc import (
    DiscIO,
    LoopMountError,
    UnmountError,
    log_mount_error,
    loop_mounted,
)
from bd_archive.archive.raw import RawDisc, find_raw_disc
from bd_archive.commands.extract_dar import WORK_FOLDER, DarRestore, has_copies
from bd_archive.commands.extract_raw import extract_raw
from bd_archive.constants import (
    CORRUPTED_FILES_NAME,
    EXTRACT_MARKER_NAME,
    MISSING_FILES_NAME,
)
from bd_archive.shell.deps import check_deps
from bd_archive.tools import eject as eject_tool
from bd_archive.tools.optical import resolve_device
from bd_archive.ui.keypress import cbreak_stdin, read_keypress
from bd_archive.ui.logger import log
from bd_archive.ui.prompts import prompt_disc, prompt_yn

SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧"
FIRST_DISC_HINTS = (
    "If your disc is of archive type dar, insert disc 1 or the last disc first.",
    "With a catalog created with dar 2.9.0 or later, you can also pass it with --catalog.",
    "You can also provide the catalog later, but parallel unpacking won't be possible.",
)
POLL_INTERVAL_S = 0.3


def _mount_with_prompt(
    dio: DiscIO, mount_dir: Path, prompt_msg: str, hints: tuple[str, ...] = ()
) -> Path | None:
    while True:
        prompt_disc(prompt_msg, dio.device, hints)
        mounted, mount_err = dio.mount(mount_dir)
        if mounted is not None:
            return mounted
        log_mount_error("Could not mount disc", mount_err)
        if not prompt_yn("Retry?"):
            return None


def _wait_for_next_disc(
    dio: DiscIO, mount_dir: Path, progress: Callable[[], str] = str
) -> Path | str:
    """Poll drive + stdin until a disc is mountable or the user presses a key.

    Returns the mount path when a disc is detected and mounts cleanly, or
    the key: 'e' to finish, 'c' to enter the catalog, 'q' to quit.
    `progress` is shown next to the spinner.
    """
    is_stdout_tty = sys.stdout.isatty()
    log.info(
        "Waiting for the next disc... "
        "(press 'e' to extract all collected discs, 'c' to enter the catalog)"
    )
    if not sys.stdin.isatty():
        log.warn("stdin not a TTY — send 'e' followed by a newline to finish collecting")

    frame = 0
    last_error = None
    try:
        with cbreak_stdin():
            while True:
                extra = progress()
                if is_stdout_tty:
                    text = f"polling drive...{'  ' + extra if extra else ''}"
                    sys.stdout.write(f"\r\033[K  {SPINNER_FRAMES[frame]} {text}")
                    sys.stdout.flush()
                    frame = (frame + 1) % len(SPINNER_FRAMES)

                key = read_keypress(POLL_INTERVAL_S)
                if key in ("e", "c", "q"):
                    return key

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
    read the header first; all further ones auto-detect. The set is
    open-ended: open_next() returns the next disc or the key pressed.
    """

    item_label = "Disc"
    interactive = True

    def __init__(self, device: str):
        self.dio = DiscIO(device)
        self._mount_dir: Path | None = None
        self._mounted: Path | None = None

    def log_source(self):
        log.info(f"Device:   {self.dio.device}")

    def _remember(self, mount_dir: Path, mounted: Path | None) -> Path | None:
        if mounted is None:
            with contextlib.suppress(OSError):
                mount_dir.rmdir()
            return None
        self._mount_dir, self._mounted = mount_dir, mounted
        return mounted

    def open_first(self) -> Path:
        mount_dir = Path(tempfile.mkdtemp(prefix="bd-mount-"))
        mounted = _mount_with_prompt(self.dio, mount_dir, "Insert a disc", FIRST_DISC_HINTS)
        if self._remember(mount_dir, mounted) is None:
            # User gave up on mounting the very first disc — nothing
            # was collected, so this is a failure, not a clean stop.
            sys.exit(1)
        assert mounted is not None
        return mounted

    def open_next(self, status: Callable[[], str] = str) -> Path | str:
        mount_dir = Path(tempfile.mkdtemp(prefix="bd-mount-"))
        event = _wait_for_next_disc(self.dio, mount_dir, status)
        self._remember(mount_dir, None if isinstance(event, str) else event)
        return event

    def defer_current(self) -> bool:
        return False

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
    returns 'e' once the list is exhausted. A failed image is fatal —
    the user named it explicitly, so silently skipping it would hide a
    typo or a truncated download.
    """

    item_label = "Input"
    interactive = False

    def __init__(self, isos: list[Path]):
        self._isos = list(isos)
        self._deferred: set[Path] = set()
        self._cursor = 0
        self._current: Path | None = None
        self._stack: contextlib.ExitStack | None = None

    def log_source(self):
        log.info(f"Inputs:   {len(self._isos)} disc folder(s) / ISO file(s)")
        for iso in self._isos:
            log.info(f"            {iso}")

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

    def open_first(self) -> Path:
        return Path(self.open_next())

    def open_next(self, status: Callable[[], str] = str) -> Path | str:
        status()
        if self._cursor >= len(self._isos):
            return "e"
        iso = self._isos[self._cursor]
        self._cursor += 1
        self._current = iso
        if iso not in self._deferred:
            count = len(self._isos) - len(self._deferred)
            log.info(f"Input {self._cursor}/{count}: {iso.name}")
        return self._mount(iso)

    def defer_current(self) -> bool:
        """Hand out the current input once more after all others."""
        assert self._current is not None
        if self._current in self._deferred:
            return False
        self._deferred.add(self._current)
        self._isos.append(self._current)
        return True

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


def _check_output_dir(output_dir: Path, work_dir: Path):
    """Refuse to extract into a directory holding foreign data.

    The only non-empty dir that is safe to restore into is a previous
    extract of the same chain, identified by the marker file this tool
    writes. The chain match itself happens once the first disc reveals
    which chain this run restores.
    """
    if (output_dir / EXTRACT_MARKER_NAME).exists():
        return
    own = (CORRUPTED_FILES_NAME, MISSING_FILES_NAME, WORK_FOLDER)
    foreign = [
        e for e in output_dir.iterdir() if e.name not in own and e.resolve() != work_dir.resolve()
    ]
    if foreign:
        log.error(f"Output dir {output_dir} already contains data (e.g. '{foreign[0].name}').")
        log.info("Refusing to restore into a directory holding foreign data.")
        log.info("Choose an empty -o directory.")
        log.info(
            f"(To resume a pre-existing extract made with an older version, create "
            f"'{EXTRACT_MARKER_NAME}' in it containing the chain name.)"
        )
        sys.exit(1)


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
        mounted = source.open_next() if isinstance(source, _IsoSource) else "e"
        if isinstance(mounted, str):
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

    work_dir = Path(args.workdir) if args.workdir else output_dir / WORK_FOLDER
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

    # Copies of an earlier run belong to a DAR archive. Otherwise the first
    # disc decides between copying raw discs and restoring a DAR archive.
    first_disc = None
    if not source.interactive or not has_copies(output_dir, work_dir):
        first_disc = source.open_first()
    try:
        raw_disc = find_raw_disc(first_disc) if first_disc is not None else None
        if raw_disc is None:
            check_deps("dar", "par2")
            # Guard before anything is created in the output dir: a refused
            # run must not leave litter in a directory we don't own.
            _check_output_dir(output_dir, work_dir)
    except BaseException:
        source.close_current()
        raise
    if raw_disc is not None:
        _extract_raw_discs(source, raw_disc, output_dir)
        return
    if code := DarRestore(source, output_dir, work_dir, args.catalog or []).run(first_disc):
        sys.exit(code)
