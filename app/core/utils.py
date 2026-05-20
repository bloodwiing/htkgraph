from __future__ import annotations


def format_size(num_bytes: int) -> str:
    n = float(num_bytes)

    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024.0 or unit == "GB":
            if unit == "B":
                return f"{int(n)} {unit}"

            return f"{n:.1f} {unit}"

        n /= 1024.0

    return f"{n:.1f} GB"
