"""Volume labels given with --label, optionally counting up from disc to disc."""

import re
from dataclasses import dataclass

from bd_archive.constants import ISO9660_VOLUME_LABEL_MAX

_COUNTER = re.compile(r"\{(\d+)\}")
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
_LAST_DISC = 9999  # disc folders and images are numbered with four digits


@dataclass(frozen=True)
class Label:
    """A volume label; ``{0123}`` in its text is the number of disc 1."""

    text: str

    def at(self, disc: int) -> str:
        """The label of a disc of the set, counting from 1; leading zeros are kept."""
        return _COUNTER.sub(
            lambda match: f"{int(match[1]) + disc - 1:0{len(match[1])}d}", self.text
        )


def parse_label(value: str) -> Label:
    label = Label(value)
    if len(_COUNTER.findall(value)) > 1:
        raise ValueError("expected at most one number in braces, e.g. BD_{0123}")
    if not _LABEL.fullmatch(label.at(1)):
        raise ValueError(
            "expected letters, digits, '.', '_', '+', '-' (starting with a letter or digit) "
            "and at most one number in braces, e.g. BD_{0123}"
        )
    if len(label.at(_LAST_DISC)) > ISO9660_VOLUME_LABEL_MAX:
        raise ValueError(
            f"expected at most {ISO9660_VOLUME_LABEL_MAX} characters, counted up to disc "
            f"{_LAST_DISC}"
        )
    return label


def label_range(labels: list[str]) -> str:
    """The labels of a set for display: the common one, or the first and the last."""
    return labels[0] if len(set(labels)) == 1 else f"{labels[0]} to {labels[-1]}"
