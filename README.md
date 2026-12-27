# bd-archiver

bd-archiver helps you archive folders to Blu-ray data discs, from a collection
of photos or videos to a larger backup spanning multiple discs. It combines
integrity checks and optional recovery data with a workflow that separates
archive preparation from burning.

For files you want to open directly, the default
[raw mode](https://github.com/Xitee1/bd-archiver/wiki/Raw-data-discs) puts the
original files on data discs. It
[plans](https://github.com/Xitee1/bd-archiver/wiki/Planning-raw-discs) a larger
incoming collection across discs, previews packing alternatives in name,
modification-time or content-date order and builds the discs you select, using
reflinks, hardlinks or verified copies. `--show-all-discs` lists what goes onto
every disc before you decide. Afterwards it offers to remove the archived files
from the source; the rest stays for later discs.
Content dates are read with ExifTool, falling back to file modification times;
folders are ordered by their size-weighted date median. `--attach` adds info
files to every disc. For compressed backups,
[DAR mode](https://github.com/Xitee1/bd-archiver/wiki/DAR-archives) supports
compression and splits data across multiple discs, even within large files,
with a dedicated restore command to put the files back together. The discs can be
inserted in any order and are unpacked while the next one is copied. An
incomplete set still restores the files stored on it, as long as it includes
disc 1 or the last disc, and a later run adds the missing ones. See the
[restoration guide](https://github.com/Xitee1/bd-archiver/wiki/Restoring).

Archives are prepared as self-contained disc folders by default; add `--iso`
to create ISO images instead. Each run keeps its discs in its own dated folder,
and `--label 'BD_{0123}'` numbers their volume labels. Exact filesystem sizing
checks capacity without writing an ISO. You can verify the folders and try a
restore before burning.
[Burning](https://github.com/Xitee1/bd-archiver/wiki/Burning) includes automatic
post-burn verification and can be resumed from a chosen disc in the set.
The burned disc is detected by its volume label in any drive, so it can be
verified in another drive; `burn --no-close-tray` keeps the burner's tray open.
Drive write commands have a minimum timeout of 180 seconds by default, adjustable
with `burn --write-timeout SECONDS`. A 512 MiB ring buffer keeps the drive fed
while reading the source pauses; raise it with `burn --buffer SIZE` for slow or
unreliable source storage such as a NAS with hard disks.

When `create` or `burn` detects a blank, unformatted BD-RE, it offers to format
it in the selected drive. Press Enter to format and continue, or answer `n` to
cancel. This prompt also appears with `create -y` and `burn --skip-fit-check`.

SHA-512 checksums help detect damaged data, while optional PAR2 recovery can
reconstruct missing or corrupted bytes within its recovery limits. With PAR2,
verification reads past unreadable places and reports whether damaged files
can be repaired. Without PAR2, the SHA-512 check skips the rest of an unreadable
file and checks the next file. It reports every unreadable file and checksum
mismatch in manifest order.
The final verdict says whether the disc passed. By default, `verify` and `burn`
pass a disc in a drive if repairable damage uses at most 10% of each PAR2 set's
recovery blocks, including lost blocks. Above that limit, verification fails.
If repair is possible, `burn` asks whether to keep the disc.
Use `--max-damage PERCENT` (0–100) to change the limit. Set it to
0 to require an intact disc, the default for `verify` on folders and ISO files.
`extract` copies raw discs as well as DAR archives and repairs
damage automatically. The
[verification](https://github.com/Xitee1/bd-archiver/wiki/Verification) and
[restoration](https://github.com/Xitee1/bd-archiver/wiki/Restoring) guides explain
what is checked and how recovery works with discs, prepared folders or saved ISO images.

If the desktop has already mounted a disc, `extract`, `verify` and the post-burn
check use `udisksctl` to unmount it in the selected drive before mounting it
again. If that fails, the message identifies programs using the disc when
possible, explains missing permissions or shows the original error.

DAR archives can grow through
[incremental generations](https://github.com/Xitee1/bd-archiver/wiki/Incrementals-and-packing),
saving new and changed files while retaining earlier generations for restoration.
The same guide covers deferring files to a later archive and combining an
unburned, partly filled disc with the next archive to make better use of disc
capacity. [Storage planning](https://github.com/Xitee1/bd-archiver/wiki/Storage-and-layout)
explains the disk space needed for creation and restoration.

Multisession is not supported and is not planned for the foreseeable future.
Files cannot be added to an already burned disc; collect them before burning or
use a new disc for later additions. See the
[multisession research](https://github.com/Xitee1/bd-archiver/wiki/Multisession)
for the reasons and alternatives considered.

## Getting started

bd-archiver runs on Linux. You can
[install it natively](https://github.com/Xitee1/bd-archiver/wiki/Installation)
with Python 3.11+, the required system tools and a C compiler for installation
from source, or use the
[prebuilt Docker image](https://github.com/Xitee1/bd-archiver/wiki/Docker) for
AMD64 or ARM64. The [quick start](https://github.com/Xitee1/bd-archiver/wiki/Quick-start)
walks through creating, checking and burning your first archive.

The [wiki](https://github.com/Xitee1/bd-archiver/wiki) contains the full documentation,
including the [CLI reference](https://github.com/Xitee1/bd-archiver/wiki/CLI-reference),
[troubleshooting](https://github.com/Xitee1/bd-archiver/wiki/Troubleshooting) and
[development guide](https://github.com/Xitee1/bd-archiver/wiki/Development).
