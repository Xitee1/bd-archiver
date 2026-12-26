import os
import re
import stat
from pathlib import Path

from bd_archive.shell.runner import run


def mountpoint(device: str) -> str | None:
    """Match the block device number in Linux mountinfo, regardless of aliases."""
    try:
        info = Path(device).stat()
        if not stat.S_ISBLK(info.st_mode):
            return None
        number = f"{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}"
        with Path("/proc/self/mountinfo").open(errors="surrogateescape") as mounts:
            for line in mounts:
                fields = line.split(" ", 5)
                if len(fields) == 6 and fields[2] == number:
                    # The kernel escapes whitespace and backslashes as octal.
                    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4])
    except OSError:
        # Leave diagnostics for an inaccessible device to the mount tools.
        return None
    return None


def mount(device: str, mount_dir: Path, readonly: bool = True) -> tuple[bool, str]:
    """Plain mount; never invokes sudo.

    Returns (success, error_message). error_message is empty on success
    and contains the captured stderr/stdout on failure — exposed so
    callers can log *why* the mount failed instead of just "no".
    """
    flags = ["-o", "ro"] if readonly else []
    r = run(["mount", *flags, device, str(mount_dir)], capture=True, check=False)
    if r.returncode == 0:
        return True, ""
    return False, (r.stderr or r.stdout or f"mount exited {r.returncode}").strip()


def umount(mount_path: Path) -> bool:
    """Plain umount; returns True on success."""
    return run(["umount", str(mount_path)], capture=True, check=False).returncode == 0
