def human_bytes(n: int | float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024:
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} PiB"


def count_text(count: int, noun: str) -> str:
    """A count with its noun: ``1 disc``, ``3 discs``."""
    return f"{count} {noun}" + ("" if count == 1 else "s")
