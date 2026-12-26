"""Read files from damaged media: unreadable areas are returned as zeros and recorded."""

import contextlib
import errno
import os
from collections.abc import Callable, Iterator
from pathlib import Path

from bd_archive.constants import MiB
from bd_archive.ui.progress import COPY_CHUNK

# A drive corrects errors per Blu-ray cluster, so data is lost in units of this size.
CLUSTER = 64 * 1024
# This much readable data after a read error ends a damaged area.
AREA_END = 16 * MiB


class DiscReader:
    """Open the files of one disc for reading one after another, in disc order.

    A drive may retry an unreadable cluster for seconds or minutes. After a read
    error, one cluster is skipped. From the ninth cluster of a damaged area on,
    the skipped length grows with a quarter of what the area already lost, across
    file boundaries too. A small spot is thus located exactly, while even a disc
    that is unreadable to its end needs only about 60 failing reads.

    ``on_error`` receives the path of each file once, when its first data is lost.
    """

    def __init__(self, on_error: Callable[[Path], None] | None = None):
        self.on_error = on_error
        self.careful = False  # inside or shortly after a damaged area
        self.lost = 0  # bytes skipped in the current damaged area
        self.readable = 0  # bytes read since the last error
        self.carry = 0  # part of a grown skip that belongs to the next file

    def open(self, path: Path) -> "DiscFile":
        return DiscFile(self, path)


class DiscFile:
    def __init__(self, reader: DiscReader, path: Path):
        self.reader = reader
        self.path = path
        self.unreadable: list[tuple[int, int]] = []  # sorted, separate (start, end) ranges
        self._fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
        self.size = os.fstat(self._fd).st_size
        self._advise()
        if reader.carry:
            carried = min(reader.carry, self.size)
            reader.carry -= carried
            self._mark(0, carried)

    def __enter__(self) -> "DiscFile":
        return self

    def __exit__(self, *_) -> None:
        os.close(self._fd)

    @property
    def unreadable_bytes(self) -> int:
        return sum(end - start for start, end in self.unreadable)

    def is_unreadable(self, start: int, end: int) -> bool:
        return any(a < end and start < b for a, b in self.unreadable)

    def chunks(self, start: int, end: int) -> Iterator[bytes]:
        """Yield the data from start to end, or to the end of the file if that is earlier.

        Areas already known as unreadable are not requested from the drive again.
        """
        reader = self.reader
        end = min(end, self.size)
        while start < end:
            limit = min(end, start + (CLUSTER if reader.careful else COPY_CHUNK))
            gap = next((gap for gap in self.unreadable if gap[1] > start), None)
            if gap is not None and gap[0] <= start:
                limit = min(end, gap[1], start + COPY_CHUNK)
                yield bytes(limit - start)
                start = limit
                continue
            if gap is not None:
                limit = min(limit, gap[0])
            try:
                data = os.pread(self._fd, limit - start, start)
            except OSError as exc:
                if exc.errno != errno.EIO:
                    raise
                self._skip(start)
                continue
            if not data:
                raise ValueError(f"File changed while reading: {self.path}")
            reader.readable += len(data)
            if len(data) < limit - start:
                # The kernel returns the data before an unreadable page first.
                self._set_careful(True)
            elif reader.careful and reader.readable >= AREA_END:
                reader.lost = 0
                self._set_careful(False)
            yield data
            start += len(data)

    def _skip(self, start: int) -> None:
        reader = self.reader
        length = max(1, reader.lost // 4 // CLUSTER) * CLUSTER
        reader.lost += length
        reader.readable = 0
        self._set_careful(True)
        end = min(start + length, self.size)
        # A single cluster belongs to this file alone; the next file is read normally.
        reader.carry = start + length - end if length > CLUSTER else 0
        self._mark(start, end)

    def _mark(self, start: int, end: int) -> None:
        if start >= end:
            return
        first = not self.unreadable
        merged: list[tuple[int, int]] = []
        for a, b in sorted([*self.unreadable, (start, end)]):
            if merged and a <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
            else:
                merged.append((a, b))
        self.unreadable = merged
        if first and self.reader.on_error is not None:
            self.reader.on_error(self.path)

    def _set_careful(self, careful: bool) -> None:
        if careful:
            self.reader.readable = 0
        if careful != self.reader.careful:
            self.reader.careful = careful
            self._advise()

    def _advise(self) -> None:
        # Readahead would make the drive retry the same bad clusters once more.
        advice = os.POSIX_FADV_RANDOM if self.reader.careful else os.POSIX_FADV_NORMAL
        with contextlib.suppress(OSError):
            os.posix_fadvise(self._fd, 0, 0, advice)
