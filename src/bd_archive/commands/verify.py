import contextlib
import sys
import tempfile
from pathlib import Path

from bd_archive.archive.disc import DiscIO, LoopMountError, log_mount_error, loop_mounted
from bd_archive.archive.verify import DEFAULT_MAX_DAMAGE, verify_disc
from bd_archive.shell.deps import check_deps
from bd_archive.tools.optical import resolve_device
from bd_archive.ui.logger import log


def cmd_verify(args):
    target = Path(resolve_device(None)) if args.target is None else Path(args.target)
    is_drive = target.is_block_device()
    max_damage = args.max_damage
    if max_damage is None:
        max_damage = DEFAULT_MAX_DAMAGE if is_drive else 0

    if target.is_file() and target.suffix.lower() == ".iso":
        # Loop-mount the ISO via udisksctl (no privileges needed),
        # run the same verify_disc on the mount, then tear down.
        # Lets users verify pre-built images before burning.
        check_deps("udisksctl")
        try:
            with loop_mounted(target, prefix="bd-verify-") as mounted:
                check = verify_disc(mounted, f"ISO {target.name}", max_damage=max_damage)
        except LoopMountError as e:
            log.error(str(e))
            sys.exit(1)

    elif is_drive:
        dio = DiscIO(str(target))
        mount_dir = Path(tempfile.mkdtemp(prefix="bd-verify-"))
        mounted, mount_err = dio.mount(mount_dir)
        if mounted is None:
            log_mount_error(f"Could not mount {target}", mount_err)
            mount_dir.rmdir()
            sys.exit(1)
        try:
            check = verify_disc(mounted, f"Disc at {target}", max_damage=max_damage)
        finally:
            dio.umount(mounted)
            with contextlib.suppress(OSError):
                mount_dir.rmdir()

    elif target.is_dir():
        check = verify_disc(target, max_damage=max_damage)

    else:
        log.error(f"Path does not exist: {target}")
        sys.exit(1)

    sys.exit(check.result.value)
