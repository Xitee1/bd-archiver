import contextlib
import os
import shlex
import sys
import tempfile
import time
from pathlib import Path

from bd_archive.archive.disc import (
    DiscIO,
    drives_with_label,
    find_sg_device,
    iso_volume_label,
    prepare_disc_capacity,
    wait_for_burned_disc,
)
from bd_archive.archive.disc_folder import DiscFolder, load_disc_set
from bd_archive.archive.labels import label_range
from bd_archive.archive.sizing import disc_write_bytes
from bd_archive.archive.verify import verify_disc
from bd_archive.constants import DISC_OVERSIZE_TOLERANCE
from bd_archive.shell.deps import check_deps
from bd_archive.shell.format import human_bytes
from bd_archive.tools import udev
from bd_archive.tools.growisofs import DeviceBusyError
from bd_archive.tools.lsof import find_device_holders
from bd_archive.tools.optical import list_drives, resolve_device
from bd_archive.tools.par2 import VerifyResult
from bd_archive.ui.logger import log
from bd_archive.ui.prompts import prompt_disc, styled_input


def cmd_burn(args):
    check_deps("growisofs", "dvd+rw-mediainfo")

    project = Path(args.input)
    try:
        disc_set = load_disc_set(project)
    except ValueError as exc:
        log.error(str(exc))
        sys.exit(1)
    discs = disc_set.discs
    disc_count = len(discs)
    if disc_set.iso:
        if args.label is not None:
            log.error("--label cannot change ISO images: their labels are part of the image")
            sys.exit(1)
        labels = [iso_volume_label(iso) or iso.name for iso in discs]
    else:
        check_deps("mkisofs")
        if args.label is not None:
            # For this run only; the project keeps the labels from create.
            for number, folder in enumerate(discs, 1):
                folder.volume_label = args.label.at(number)
        labels = [folder.volume_label for folder in discs]

    start = args.start
    if start < 1 or start > disc_count:
        log.error(f"--start must be between 1 and {disc_count}")
        sys.exit(1)

    if args.no_verify and args.no_close_tray:
        log.error("--no-close-tray requires post-burn verification")
        sys.exit(1)

    device = resolve_device(args.device)
    dio = DiscIO(device)

    # The planned disc capacity is the media class the whole set was sized
    # for — the oversize fit check compares against it, so partly filled
    # discs are not refused on the same media as full ones. Sets created
    # without a recorded capacity use their largest disc instead.
    try:
        if args.accept_folder_changes and not disc_set.iso:
            for folder in discs:
                _accept_folder_changes(folder, "since creation")
        largest = max(
            disc_write_bytes(
                disc.measure() if isinstance(disc, DiscFolder) else disc.stat().st_size
            )
            for disc in discs
        )
        planned_bytes = disc_set.capacity or largest
    except ValueError as exc:
        log.error(str(exc))
        sys.exit(1)

    log.step("Burn prepared discs")
    log.info(f"Discs:    {disc_count}")
    log.info(f"Labels:   {label_range(labels)}")
    log.info(f"Device:   {device}")
    if not args.no_verify and not udev.is_available():
        log.info(
            f"Burned discs are detected in {device} only: other drives are watched "
            f"through the udev database ({udev.UDEV_DATA_DIR}), which is missing"
        )
    if start > 1:
        log.info(f"Resuming from disc {start}")

    kept_damaged = []
    for i in range(start, disc_count + 1):
        iso = discs[i - 1]
        try:
            if not _burn_one_disc(
                args, project, iso, labels[i - 1], i, disc_count, dio, planned_bytes
            ):
                kept_damaged.append(f"{i} ({labels[i - 1]})")
        except ValueError as exc:
            log.error(str(exc))
            log.info(f"Resume later with: {_resume_command(args, project, i)}")
            sys.exit(1)
        except KeyboardInterrupt:
            # Top-level handler will print the cancel banner + exit 130.
            # Print the resume hint here so the user sees exactly which
            # disc to resume from, without having to count by hand.
            log.info(f"Resume later with: {_resume_command(args, project, i)}")
            raise

        if i < disc_count:
            remaining = disc_count - i
            log.info(
                f"{remaining} disc(s) remaining. Resume: {_resume_command(args, project, i + 1)}"
            )

    log.step("All discs burned")
    log.info(f"Burned {disc_count} disc(s). The burned files remain in {project}.")
    if kept_damaged:
        log.warn(f"Kept with repairable damage: disc {', '.join(kept_damaged)}")


def _resume_command(args, project: Path, disc: int) -> str:
    """The command that continues at a disc, with the labels of this run."""
    command = ["bd-archive", "burn", "-i", str(project), "--start", str(disc)]
    if args.label is not None:
        command += ["--label", args.label.text]
    return shlex.join(command)


def _same_device(a: str, b: str) -> bool:
    return os.path.realpath(a) == os.path.realpath(b)


def _accept_folder_changes(folder: DiscFolder, reference: str) -> None:
    if folder.accept_current():
        log.warn(f"Disc folder changed {reference}: {folder.root}; burning its current contents")


def _other_drives(burn_device: str) -> list[str]:
    """Drives besides the burner that can be watched for the burned disc."""
    if not udev.is_available():
        return []
    return [d.path for d in list_drives() if not _same_device(d.path, burn_device)]


def _burn_one_disc(
    args,
    project: Path,
    iso: Path | DiscFolder,
    label: str,
    i: int,
    disc_count: int,
    dio: DiscIO,
    planned_bytes: int,
) -> bool:
    """Burn and verify one disc; False if it was kept with repairable damage."""
    log.step(f"Disc {i}/{disc_count}")
    folder = iso if isinstance(iso, DiscFolder) else None
    if folder is not None:
        log.info(f"Folder: {folder.root}")
        log.info("Keep the prepared disc folder unchanged until burning finishes.")
    else:
        log.info(f"ISO: {iso.name} ({human_bytes(iso.stat().st_size)})")

    prompt_disc(f"Insert blank disc {i}/{disc_count} ({label})", dio.device)
    # With --accept-folder-changes, the contents at this point are burned and
    # must remain unchanged until the burn finishes.
    if folder is not None and args.accept_folder_changes:
        _accept_folder_changes(folder, "since the burn started")
    # Measure after the potentially long insertion prompt. Folder burns use
    # the identical mkisofs options, without writing an intermediate ISO.
    iso_size = folder.measure() if folder is not None else iso.stat().st_size
    write_bytes = disc_write_bytes(iso_size)

    # A new BD-RE needs formatting even when the size checks are disabled.
    actual = prepare_disc_capacity(dio.device)

    # growisofs pads both input paths to full 32-KiB write blocks.
    # Include that padding in the hard fit gate. detect_disc_capacity returns the
    # writable extent. The too-small check is per disc; the oversize
    # check compares against the planned capacity of the set (a partly
    # filled disc is normal — only a wrong media class is not).
    # Single-image sets permit unused space, retaining the hard lower bound.
    if not args.skip_fit_check:
        if actual is None:
            if folder is not None:
                raise ValueError(
                    "Could not detect disc capacity; retry or explicitly use --skip-fit-check"
                )
            log.warn("Could not detect disc capacity — skipping fit check")
        elif actual < write_bytes:
            log.error(
                f"Disc too small: {actual} bytes available < {write_bytes} bytes required "
                "(including 32-KiB write padding)"
            )
            log.info(f"Resume later with: {_resume_command(args, project, i)}")
            sys.exit(1)
        elif disc_count > 1 and actual > planned_bytes * DISC_OVERSIZE_TOLERANCE:
            pct_over = int((DISC_OVERSIZE_TOLERANCE - 1) * 100)
            log.error(
                f"Disc too large: {human_bytes(actual)} exceeds the set's "
                f"planned disc size ({human_bytes(planned_bytes)}) by more than "
                f"{pct_over}% — refusing to waste space"
            )
            log.info("Insert a smaller disc, or pass --skip-fit-check to override.")
            log.info(f"Resume later with: {_resume_command(args, project, i)}")
            sys.exit(1)
        else:
            log.ok(
                f"Disc capacity {human_bytes(actual)} fits required write size "
                f"{human_bytes(write_bytes)} (including 32-KiB write padding)"
            )

    # The burned disc is identified by its volume label in whichever drive
    # it is loaded. Other drives that already hold a disc with that label
    # (e.g. an earlier attempt) are snapshotted now, before the burn, and
    # ignored until replaced.
    if not args.no_verify:
        verify_label = folder.volume_label if folder is not None else iso_volume_label(iso)
        if verify_label is None:
            raise ValueError(f"Could not read the volume label of {iso}")
        other_drives = _other_drives(dio.device)
        stale_drives = drives_with_label(other_drives, verify_label)

    # Burn (with sg-busy retry)
    log.info("Burning...")
    while True:
        try:
            if folder is not None:
                folder.check_unchanged()
                dio.burn_folder(
                    folder.entries,
                    folder.volume_label,
                    folder.publisher,
                    args.speed,
                    rock_ridge=folder.rock_ridge,
                    write_timeout=args.write_timeout,
                    ring_buffer=args.buffer,
                )
                folder.check_unchanged()
            else:
                dio.burn(iso, args.speed, write_timeout=args.write_timeout, ring_buffer=args.buffer)
            break
        except DeviceBusyError:
            log.error(
                f"Optical device {dio.device} is locked by "
                f"another process (growisofs couldn't grab "
                f"the associated sg device)."
            )
            sg = find_sg_device(dio.device)
            holders = find_device_holders(dio.device, sg)
            if holders:
                log.info("Holding processes:")
                for h in holders:
                    log.info(f"  {h}")
            else:
                log.info("Common culprits: MakeMKV, K3b, Brasero, or a desktop auto-mount probe.")
            resp = styled_input("Close the program, then press Enter to retry (q = cancel): ")
            if resp.strip().lower() == "q":
                log.warn("Cancelled by user")
                log.info(f"Resume later with: {_resume_command(args, project, i)}")
                sys.exit(1)
    log.ok(f"Disc {i} burned")

    # Post-burn verify. growisofs auto-ejects the tray on finish (we no
    # longer pass `notray`), which is what generates the kernel
    # media-change event that makes mount actually see the new
    # filesystem. We then wait for the burned disc in any drive: back in
    # the burner — via software close-tray (full-size drives, unless
    # --no-close-tray) or the user pushing it in (slim drives) — or moved
    # to another drive. The 10s pre-pause is on the long side, but slower
    # USB BD drives can take 5–8s just to extend the tray; closing it
    # before the eject motion finishes races the two motors and can
    # leave the drive in a confused state.
    verify_dio = dio
    intact = True
    if not args.no_verify:
        time.sleep(10)
        found = wait_for_burned_disc(
            dio.device,
            other_drives,
            verify_label,
            stale_drives,
            close_tray=not args.no_close_tray,
        )
        if found != dio.device:
            verify_dio = DiscIO(found)

        log.info("Post-burn verification...")
        while True:
            mount_dir = Path(tempfile.mkdtemp(prefix="bd-verify-"))
            result = None
            try:
                mounted, mount_err = verify_dio.mount_with_retry(mount_dir)
                if mounted is None:
                    log.error("Could not mount disc for verification")
                    if mount_err:
                        log.error(f"  {mount_err}")
                else:
                    try:
                        result = verify_disc(mounted, f"Disc {i} (post-burn)", quiet=True)
                        if result == VerifyResult.BROKEN:
                            log.error("Post-burn verification failed!")
                    finally:
                        verify_dio.umount(mounted)
            finally:
                with contextlib.suppress(OSError):
                    mount_dir.rmdir()
            if result == VerifyResult.OK:
                break
            if result == VerifyResult.REPAIRABLE:
                # The damage already uses part of the disc's recovery data, so
                # keeping it is the user's decision and never the default.
                resp = ""
                while resp not in ("k", "r", "q"):
                    resp = styled_input(
                        "Keep this disc? (k = keep, r = retry verification, q = cancel): "
                    )
                    resp = resp.strip().lower()
                if resp == "k":
                    intact = False
                    break
            else:
                resp = styled_input(
                    "Re-insert the disc if needed, then press Enter "
                    "to retry verification (q = cancel): "
                )
            if resp.strip().lower() == "q":
                log.warn("Cancelled by user")
                log.info(f"Resume later with: {_resume_command(args, project, i)}")
                sys.exit(1)

    verify_dio.eject()
    log.ok(f"Disc {i}/{disc_count} done")
    return intact
