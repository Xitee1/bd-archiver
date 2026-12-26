import re

MiB = 1024 * 1024

# growisofs pads both ISO input and streamed filesystems to full write blocks.
DISC_WRITE_BLOCK = 32 * 1024

# Refuse to burn if disc capacity exceeds staging size by more than this
# factor — guards against wasting a larger disc on a smaller archive
# (e.g. a 50 GB BD-DL when the archive was sized for 25 GB BD-R).
DISC_OVERSIZE_TOLERANCE = 1.05

# Per-disc overhead beyond slice + par2 recovery: par2 index file, par2
# packet headers, par2 block rounding, sha512 hash files, README. The
# isolated dar catalog (usually the dominant item) scales with file
# count and is computed separately by scan_source.
PAR2_AND_MISC_OVERHEAD = 4 * MiB

# Tiny extra margin between the sizing target and the format-aware
# writable capacity, to absorb ISO9660+UDF metadata growth that exceeds
# the slice estimate. The hard limit checks the final image size rounded
# to DISC_WRITE_BLOCK against raw_capacity.
DISC_END_MARGIN = 1 * MiB

# Seconds to wait for a freshly burned disc to become mountable before
# giving up (drive needs to finalise + re-read TOC).
POST_BURN_MOUNT_TIMEOUT = 60

# ISO9660 caps the Primary Volume Descriptor's Volume Identifier at 32
# bytes. mkisofs/growisofs reject longer labels outright. Volume labels
# here are "<archive_name>_G<NN>_<NNNN>" — 9 fixed chars for the gen +
# disc suffixes, leaving 23 chars for the (possibly truncated) name.
# Filenames *inside* the ISO keep the untruncated archive name, so the
# label is purely a human hint, not a technical identifier.
ISO9660_VOLUME_LABEL_MAX = 32
ISO9660_LABEL_SUFFIX_LEN = 9  # "_G<NN>_<NNNN>"
ISO9660_LABEL_NAME_MAX = ISO9660_VOLUME_LABEL_MAX - ISO9660_LABEL_SUFFIX_LEN  # 23

# PAR2 recovery volumes are named "<base>.volNNN+NN.par2"; the index file
# is plain "<base>.par2". This pattern matches recovery volumes only.
MAX_PAR2_BLOCKS = 32768  # par2cmdline's source block limit per recovery set
PAR2_RECOVERY_RE = re.compile(r"\.vol\d+\+(\d+)\.par2$")  # group 1: number of blocks

# Marker file extract drops into its output dir (content: the chain
# name). It identifies the dir as a bd-archive restore target so a
# re-run of the same chain (repair/resume) is allowed, while extraction
# into a dir holding foreign data — which dar's -wa would silently
# overwrite — is refused.
EXTRACT_MARKER_NAME = ".bd-archive-extract"

# Reports extract writes into its output dir when a restore was not
# clean: files present but unverifiable (bad CRC / unrepairable slice)
# and files that could not be restored at all because the slice holding
# them was not among the discs supplied. Both are extract's own output,
# so a re-run into that dir must not treat them as foreign data.
CORRUPTED_FILES_NAME = "corrupted-files.txt"
MISSING_FILES_NAME = "missing-files.txt"

# Raw discs v1 and v3 keep checksums and recovery files in this hidden folder.
# v1 (legacy): payload at the root. v3: the payload folder, attachments and
# README.txt at the root; the v3 marker excludes that README from the payload.
RAW_METADATA_DIR = ".bd-archive"
RAW_MARKER = "raw-v1"
RAW_V3_MARKER = "raw-v3"
RAW_README = "README.txt"
# Legacy raw-disc v2 kept metadata at the root. Its former marker name stays
# reserved so v2 detection cannot match a newer disc.
RAW_ROOT_MARKER = ".bd-archive-raw-v2"
RAW_PAR2_INDEX = "recovery.par2"
