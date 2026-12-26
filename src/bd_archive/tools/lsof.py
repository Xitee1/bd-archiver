import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

from bd_archive.shell.runner import run


def _holders(output: str) -> Iterator[tuple[str, str]]:
    """Read process IDs and command names from lsof -Fpc output."""
    pid = None
    for line in output.splitlines():
        if line.startswith("p"):
            pid = line[1:]
        elif line.startswith("c") and pid:
            yield pid, line[1:]
            pid = None


def find_device_holders(*devices: str) -> list[str]:
    """Return 'PID COMMAND' lines for processes holding any of the given
    devices open. Empty if lsof is unavailable or finds nothing."""
    if shutil.which("lsof") is None:
        return []
    paths = [d for d in devices if d and Path(d).exists()]
    if not paths:
        return []
    r = run(["lsof", "-Fpc", "--", *paths], capture=True, check=False)
    if r.returncode != 0 or not r.stdout:
        return []
    return [f"{pid} {name}" for pid, name in _holders(r.stdout)]


def find_mount_users(mountpoint: str) -> list[str]:
    """Find programs with open files or working directories on this filesystem."""
    try:
        # +f selects the whole mounted filesystem without walking the disc.
        result = subprocess.run(
            ["lsof", "-nP", "-Fpc", "+f", "--", mountpoint],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            errors="replace",
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    own_pid = str(os.getpid())
    return sorted({name for pid, name in _holders(result.stdout) if name and pid != own_pid})
