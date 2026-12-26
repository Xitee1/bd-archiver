import math
from pathlib import Path

from bd_archive.archive.checksums import verify_manifest
from bd_archive.archive.dar_archive import parse_dar_filename
from bd_archive.archive.par2_check import Par2Report, check_par2
from bd_archive.archive.raw import find_raw_disc
from bd_archive.shell.format import count_text, human_bytes
from bd_archive.tools.par2 import VerifyResult, is_par2_index
from bd_archive.ui.logger import log


def log_damage(report: Par2Report) -> None:
    """Show how much is damaged and how much of the recovery data a repair needs."""
    damage = count_text(report.spots, "damaged spot")
    if report.unreadable_bytes:
        damage += f" ({human_bytes(report.unreadable_bytes)} unreadable)"
    if not report.damaged:
        log.warn(f"{damage} in the recovery data, all files intact")
        return
    if report.result == VerifyResult.REPAIRABLE:
        log.warn(f"{damage}, repair possible")
    else:
        log.error(f"{damage}, repair NOT possible")
    blocks = f"Recovery blocks needed: {report.needed} of {report.available}"
    if report.available:
        blocks += f" ({math.ceil(report.needed * 100 / report.available)}%)"
    log.info(blocks)


def verify_disc(disc_path: Path, label: str = "", quiet: bool = False) -> VerifyResult:
    """Verify with PAR2 where available, otherwise with SHA-512 checksums.

    `quiet` suppresses the success chatter (step header, per-index info,
    OK lines) for callers that report the outcome themselves (post-burn
    check inside `burn`); warnings and errors always print.
    """
    if not quiet:
        log.step(f"Verifying: {label or disc_path}")

    # PAR2 alone is sufficient: the block checksums cover all data and every
    # PAR2 packet has its own checksum, so one read of the disc finds damage
    # in both. The .sha512 sidecars on disc are still used by `extract`, where
    # they run against local staging and par2 is only fetched on mismatch.
    raw = find_raw_disc(disc_path)
    if raw:
        # Payload .par2 files are ordinary data, not additional archive indices.
        par2_indices = [raw.index] if raw.index else []
    else:
        # rglob, not glob: foldered discs keep each archive's files in a
        # top-level <name>-gen<N>/ directory (and a packed disc carries
        # several); legacy flat discs still match at the root.
        par2_indices = [p for p in sorted(disc_path.rglob("*.par2")) if is_par2_index(p)]
    manifests: dict[Path, tuple[Path, set[Path] | None]] = {}
    if raw and not par2_indices:
        manifests[raw.checksums] = (disc_path, {p for p in raw.payload() if p.is_file()})
    elif not raw:
        # Check each unprotected slice, including mixed packed discs. A
        # protected sibling must not hide an archive created with -r 0.
        protected = {p.with_suffix("") for p in par2_indices}
        protected_archives = {
            (p.parent, parsed[:2])
            for p in protected
            if (parsed := parse_dar_filename(p.name)) is not None
        }
        candidates = set(disc_path.rglob("*.sha512"))
        candidates.update(Path(str(p) + ".sha512") for p in disc_path.rglob("*.dar"))
        for manifest in sorted(candidates):
            target = manifest.with_suffix("")
            parsed = parse_dar_filename(target.name)
            if target in protected or (
                parsed is not None
                and parsed[2]
                and (target.parent, parsed[:2]) in protected_archives
            ):
                continue
            manifests[manifest] = (manifest.parent, {target} if parsed else None)

    if not par2_indices and not manifests:
        # Nothing verifiable is not "verified OK" — a wrong disc, an
        # empty mount, or a botched burn must not pass.
        log.error("No PAR2 files or SHA-512 checksums found — nothing could be verified")
        return VerifyResult.BROKEN

    worst = VerifyResult.OK
    for par2_index in par2_indices:
        if not quiet:
            log.info(f"PAR2 check: {par2_index.relative_to(disc_path)}")
        try:
            report = check_par2(par2_index, disc_path if raw else par2_index.parent)
        except (OSError, ValueError) as exc:
            log.error(f"PAR2 verification failed: {exc}")
            worst = VerifyResult.BROKEN
            continue
        if report.result != VerifyResult.OK:
            log_damage(report)
        elif not quiet:
            log.ok("PAR2: data intact")
        worst = max(worst, report.result, key=lambda result: result.value)

    for manifest, (base_dir, expected_files) in manifests.items():
        if not quiet:
            log.info(f"SHA-512 check: {manifest.relative_to(disc_path)} (no PAR2 recovery)")
        try:
            verify_manifest(manifest, base_dir, expected_files=expected_files)
        except (OSError, ValueError) as exc:
            log.error(f"SHA-512 verification failed: {exc}")
            worst = VerifyResult.BROKEN
        else:
            if not quiet:
                log.ok("SHA-512: data intact")

    if worst == VerifyResult.OK:
        if not quiet:
            log.ok("Verification passed")
    elif worst == VerifyResult.REPAIRABLE:
        if not quiet:
            log.warn("Verification found repairable damage")
    else:
        log.error("Verification FAILED")

    return worst
