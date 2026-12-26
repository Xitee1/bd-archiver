import re
import shutil

from bd_archive.shell.runner import run


def is_available() -> bool:
    return shutil.which("udisksctl") is not None


def mount(device: str) -> tuple[str | None, str]:
    """Mount via udisksctl. Returns (mount_path, error_message).

    mount_path is None on failure (or if the success output couldn't be
    parsed); error_message carries the captured stderr/stdout so callers
    can log *why* — empty on clean success.

    udisksctl uses Polkit and works for the active desktop user without
    a password, but picks its own mount path under /run/media/...
    """
    r = run(
        ["udisksctl", "mount", "-b", device, "--no-user-interaction"], capture=True, check=False
    )
    if r.returncode != 0:
        return None, (r.stderr or r.stdout or f"udisksctl exited {r.returncode}").strip()
    # "Mounted /dev/sr0 at /run/media/.../LABEL."
    m = re.search(r"^Mounted .+? at (.+?)\.?\s*$", (r.stdout or "").strip(), re.MULTILINE)
    if m is None:
        return None, "udisksctl succeeded but mount path could not be parsed"
    return m.group(1), ""


def unmount(device: str) -> str | None:
    """Return the original diagnostic on failure, or None on success."""
    try:
        result = run(
            ["udisksctl", "unmount", "-b", device, "--no-user-interaction"],
            capture=True,
            check=False,
        )
    except OSError as exc:
        return str(exc)
    if result.returncode == 0:
        return None
    return (result.stderr or result.stdout or f"udisksctl exited {result.returncode}").strip()


def error_name(message: str) -> str | None:
    """Read the UDisks D-Bus error name independently of the translated text."""
    match = re.search(r"\borg\.freedesktop\.UDisks2\.Error\.(\w+)(?=:|\s|$)", message)
    return match[1] if match else None


def loop_setup(iso_path: str) -> tuple[bool, str | None, str]:
    """Set up a loop device for iso_path. Returns (ok, loop_dev, message)."""
    r = run(["udisksctl", "loop-setup", "-f", iso_path], capture=True, check=False)
    if r.returncode != 0:
        return False, None, (r.stdout or r.stderr or "").strip()
    m = re.search(r"as (/dev/loop\d+)", r.stdout or "")
    if not m:
        return False, None, "Could not parse loop device from udisksctl output"
    return True, m.group(1), ""


def loop_delete(loop_dev: str):
    run(["udisksctl", "loop-delete", "-b", loop_dev], capture=True, check=False)
