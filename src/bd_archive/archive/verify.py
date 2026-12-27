import math
from dataclasses import dataclass
from pathlib import Path

from bd_archive.archive.checksums import ChecksumErrors, verify_manifest
from bd_archive.archive.dar_archive import parse_dar_filename
from bd_archive.archive.par2_check import Par2Report, check_par2
from bd_archive.archive.raw import find_raw_disc
from bd_archive.shell.format import count_text, human_bytes
from bd_archive.tools.par2 import VerifyResult, is_par2_index
from bd_archive.ui.logger import log

DEFAULT_MAX_DAMAGE = 10


@dataclass(frozen=True)
class DiscVerification:
    result: VerifyResult
    accepted_damage: bool = False


def _within_limit(report: Par2Report, max_damage: int) -> bool:
    # A spot can damage a repeated PAR2 packet without costing a recovery block.
    if max_damage == 0 or not report.recovery_blocks:
        return False
    used = report.needed + report.recovery_blocks - report.available
    return used * 100 <= max_damage * report.recovery_blocks


def _log_blocks(kind: str, count: int, total: int) -> None:
    blocks = f"Recovery blocks {kind}: {count} of {total}"
    if total:
        blocks += f" ({math.ceil(count * 100 / total)}%)"
    log.info(blocks)


def _log_par2(report: Par2Report, post_burn: bool) -> None:
    """Report one set's damage and repair needs independently of the disc verdict."""
    if report.spots:
        damage = count_text(report.spots, "damaged spot")
        if report.unreadable_bytes:
            damage += f" ({human_bytes(report.unreadable_bytes)} unreadable)"
        if not report.damaged:
            damage += " in the recovery data, all files intact"
        log.warn(damage)
    elif not post_burn:
        log.ok("PAR2: data intact")

    lost = report.recovery_blocks - report.available
    if lost > 0:
        _log_blocks("lost", lost, report.recovery_blocks)
    _log_blocks("needed", report.needed, report.available)
    if report.damaged:
        possible = "yes" if report.result == VerifyResult.REPAIRABLE else "no"
        log.info(f"Repair possible: {possible}")


def verify_disc(
    disc_path: Path, label: str = "", *, max_damage: int = 0, post_burn: bool = False
) -> DiscVerification:
    """Verify with PAR2 where available, otherwise with SHA-512 checksums.

    Post-burn checks suppress routine success messages but still report
    damage, including discs kept automatically.
    """
    if not post_burn:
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
        return DiscVerification(VerifyResult.BROKEN)

    check_failed = False
    worst = VerifyResult.OK
    within_limit = True
    for par2_index in par2_indices:
        if not post_burn:
            log.info(f"PAR2 check: {par2_index.relative_to(disc_path)}")
        try:
            report = check_par2(par2_index, disc_path if raw else par2_index.parent)
        except (OSError, ValueError) as exc:
            log.error(f"PAR2 verification failed: {exc}")
            check_failed = True
            continue
        _log_par2(report, post_burn)
        if report.result != VerifyResult.OK:
            within_limit = within_limit and _within_limit(report, max_damage)
        worst = max(worst, report.result, key=lambda result: result.value)

    for manifest, (base_dir, expected_files) in manifests.items():
        if not post_burn:
            log.info(f"SHA-512 check: {manifest.relative_to(disc_path)} (no PAR2 recovery)")
        try:
            verify_manifest(manifest, base_dir, disc_root=disc_path, expected_files=expected_files)
        except (OSError, ValueError) as exc:
            errors = exc.errors if isinstance(exc, ChecksumErrors) else [str(exc)]
            for error in errors:
                log.error(f"SHA-512 verification failed: {error}")
            log.info("No recovery data")
            log.info("Repair possible: no")
            check_failed = True
        else:
            if not post_burn:
                log.ok("SHA-512: data intact")
            log.info("No recovery data")

    if check_failed:
        log.error("Verification FAILED")
        return DiscVerification(VerifyResult.BROKEN)
    if worst == VerifyResult.OK:
        if not post_burn:
            log.ok("Verification passed")
    elif worst == VerifyResult.REPAIRABLE and within_limit:
        action = "Disc kept" if post_burn else "Verification passed"
        log.ok(f"{action} with damage within the {max_damage}% limit")
        return DiscVerification(VerifyResult.OK, accepted_damage=True)
    else:
        log.error(f"Verification FAILED with damage above the {max_damage}% limit")

    return DiscVerification(worst)
