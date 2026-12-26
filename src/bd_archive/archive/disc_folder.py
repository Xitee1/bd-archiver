"""Project folders of create runs: disc folders or images and their off-disc burn manifest."""

import errno
import json
import os
import shutil
import stat
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from bd_archive.archive.sizing import disc_write_bytes
from bd_archive.shell.format import human_bytes
from bd_archive.tools import mkisofs, reflink
from bd_archive.ui.logger import log
from bd_archive.ui.progress import copy_with_progress

MANIFEST = "manifest.json"


def disc_name(number: int, iso: bool = False) -> str:
    return f"disc_{number:04d}" + (".iso" if iso else "")


def project_dir(output: Path) -> Path:
    """The folder one create run writes its discs to; runs in one output never mix."""
    project = output / f"discs_{datetime.now():%Y-%m-%d_%H%M}"
    if os.path.lexists(project):
        raise ValueError(f"{project} already exists; wait a minute or choose another output")
    return project


def tree_signature(root: Path) -> dict[str, list[int]]:
    """Fast metadata guard, not a replacement for checksum verification.

    Relative paths and preserved mtimes allow moving/copying the complete
    output tree. Directory sizes/mtimes vary when copying and are excluded.
    Links and special files are never valid prepared disc contents.
    """
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"Not a regular disc directory: {root}")
    result = {}
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise ValueError(f"Unsupported entry in disc folder: {path}")
        result[path.relative_to(root).as_posix()] = (
            [info.st_mode, info.st_size, info.st_mtime_ns]
            if stat.S_ISREG(info.st_mode)
            else [info.st_mode]
        )
    if not result:
        raise ValueError(f"Disc folder is empty: {root}")
    return result


@dataclass
class DiscFolder:
    root: Path
    volume_label: str
    publisher: str
    rock_ridge: bool
    image_bytes: int
    signature: dict[str, list[int]]
    changes_accepted: bool = False

    @property
    def entries(self) -> list[tuple[str, Path]]:
        return [("", self.root)]

    def accept_current(self) -> bool:
        """Use the current contents as the reference; return whether they changed.

        The contents must then remain unchanged until the burn finishes.
        """
        current = tree_signature(self.root)
        changed = current != self.signature
        self.signature = current
        self.changes_accepted = True
        return changed

    def check_unchanged(self) -> None:
        if tree_signature(self.root) != self.signature:
            if self.changes_accepted:
                raise ValueError(f"Disc folder changed during the burn: {self.root}")
            raise ValueError(f"Disc folder changed since creation: {self.root}; recreate the set")

    def measure(self) -> int:
        self.check_unchanged()
        size = mkisofs.estimate_size(
            self.entries, self.volume_label, self.publisher, rock_ridge=self.rock_ridge
        )
        self.check_unchanged()
        # A changed mkisofs version may have different filesystem overhead.
        # The current calculation is authoritative for the upcoming burn.
        return size


def prepare_folder(
    destination: Path,
    entries: list[tuple[str, Path]],
    volume_label: str,
    publisher: str,
    capacity: int,
    *,
    rock_ridge: bool = False,
    move_sources: set[Path] | None = None,
) -> DiscFolder:
    """Materialize a self-contained disc, moving our scratch files when possible.

    Source payloads and packed archives use reflinks when supported, otherwise
    normal copies. They are never hard-linked or moved.
    A cross-filesystem workdir requires a copy of generated files as well.
    Failed preparations remain available for inspection, without a ready manifest.
    """
    destination.mkdir(parents=True, exist_ok=False)
    move_sources = move_sources or set()
    transferred = {"reflinked": 0, "copied": 0, "moved": 0}

    def transfer(source: Path, target: Path) -> None:
        info = source.lstat()
        if stat.S_ISDIR(info.st_mode):
            target.mkdir(parents=True, exist_ok=True)
            for child in sorted(source.iterdir()):
                transfer(child, target / child.name)
            # The grafted root is a merge of metadata and payload directories.
            if target != destination:
                shutil.copystat(source, target)
        elif stat.S_ISREG(info.st_mode):
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                raise ValueError(f"Conflicting disc file: {target}")
            if source in move_sources:
                try:
                    source.rename(target)
                    transferred["moved"] += info.st_size
                    return
                except OSError as exc:
                    if exc.errno != errno.EXDEV:
                        raise
            if reflink.try_clone(source, target):
                transferred["reflinked"] += info.st_size
            else:
                copy_with_progress(source, target)
                transferred["copied"] += info.st_size
        else:
            raise ValueError(f"Unsupported disc source: {source}")

    for rel, source in entries:
        if Path(rel).is_absolute() or ".." in Path(rel).parts:
            raise ValueError(f"Invalid disc path: {rel}")
        transfer(source, destination / rel)
    folder = DiscFolder(
        destination, volume_label, publisher, rock_ridge, 0, tree_signature(destination)
    )
    folder.image_bytes = folder.measure()
    write_bytes = disc_write_bytes(folder.image_bytes)
    if write_bytes > capacity:
        raise ValueError(
            f"Disc requires {write_bytes} bytes including 32-KiB write padding, "
            f"exceeding writable capacity {capacity}"
        )
    log.info(
        "File transfer: "
        + "; ".join(f"{kind} {human_bytes(size)}" for kind, size in transferred.items())
    )
    return folder


def _write_manifest(project: Path, capacity: int, discs: list[dict]) -> None:
    """Replace the manifest atomically, so an interrupted run keeps its finished discs."""
    data = {"version": 1, "capacity_bytes": capacity, "discs": discs}
    pending = project / f"{MANIFEST}.tmp"
    with pending.open("w", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=True, indent=2)
        stream.write("\n")
    pending.replace(project / MANIFEST)


def save_disc_set(
    project: Path, discs: list[DiscFolder] | list[Path], capacity: int, *, saved: int = 0
) -> None:
    """Publish the discs that passed their size check, numbered consecutively from 1.

    ``capacity`` is the planned writable capacity of each disc. ``saved`` discs
    are already part of the manifest and are not checked for changes again.
    """
    entries = []
    for number, disc in enumerate(discs, 1):
        iso = not isinstance(disc, DiscFolder)
        path = disc if iso else disc.root
        if path != project / disc_name(number, iso):
            raise ValueError("Discs must be numbered consecutively from 1")
        if iso:
            entries.append({"image": path.name, "image_bytes": path.stat().st_size})
            continue
        if number > saved:
            disc.check_unchanged()
        entries.append(
            {
                "directory": path.name,
                "volume_label": disc.volume_label,
                "publisher": disc.publisher,
                "rock_ridge": disc.rock_ridge,
                "image_bytes": disc.image_bytes,
                "signature": disc.signature,
            }
        )
    _write_manifest(project, capacity, entries)


@dataclass
class DiscSet:
    discs: list[DiscFolder] | list[Path]  # disc folders or ISO images
    capacity: int | None  # planned capacity; None for sets created without it

    @property
    def iso(self) -> bool:
        return not isinstance(self.discs[0], DiscFolder)


def load_disc_set(project: Path) -> DiscSet:
    """Read the discs of one create run; ISO images need no manifest."""
    if not project.is_dir():
        raise ValueError(f"Not a directory: {project}")
    images = sorted(project.glob("disc_*.iso"))
    others = [path for path in project.glob("disc_*") if path not in images]
    manifest = project / MANIFEST
    if images and others:
        raise ValueError(f"Both disc folders and ISO images found in {project}")
    if not images and not others and not manifest.exists():
        raise ValueError(
            f"No prepared discs in {project}; use the discs_... folder that create reported"
        )
    if not images and not manifest.is_file():
        raise ValueError(f"Incomplete disc set: missing {manifest}; finish/recreate the archive")
    try:
        data = json.loads(manifest.read_text(encoding="utf-8")) if manifest.is_file() else {}
        capacity = data.get("capacity_bytes")
        if capacity is not None and (type(capacity) is not int or capacity <= 0):
            raise ValueError("invalid disc capacity")
        if images:
            for number, image in enumerate(images, 1):
                if image.name != disc_name(number, True):
                    raise ValueError(f"missing {disc_name(number, True)}")
            return DiscSet(images, capacity)
        if data["version"] != 1 or not isinstance(data["discs"], list) or not data["discs"]:
            raise ValueError("unsupported version or empty disc list")
        folders = []
        for number, item in enumerate(data["discs"], 1):
            if item["directory"] != disc_name(number):
                raise ValueError("invalid disc sequence")
            if (
                not isinstance(item["volume_label"], str)
                or not isinstance(item["publisher"], str)
                or type(item["rock_ridge"]) is not bool
                or type(item["image_bytes"]) is not int
                or item["image_bytes"] <= 0
                or not isinstance(item["signature"], dict)
            ):
                raise ValueError("invalid disc metadata")
            folders.append(
                DiscFolder(
                    project / item["directory"],
                    item["volume_label"],
                    item["publisher"],
                    item["rock_ridge"],
                    item["image_bytes"],
                    item["signature"],
                )
            )
        if set(others) != {folder.root for folder in folders}:
            raise ValueError("missing or unexpected disc folders")
        return DiscSet(folders, capacity)
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise ValueError(f"Invalid disc set {project}: {exc}") from exc
