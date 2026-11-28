"""Time/interval helpers.

The whole domain works on integer minutes since the Unix epoch.  Timestamps in
the API are ISO-8601 strings, but every interval boundary is converted to a
minute index so that the pay computation is exact (no floating point drift).
Intervals are half-open ``[start, end)`` everywhere; two intervals never share
the same minute unless they overlap.
"""

from __future__ import annotations

from datetime import datetime, timezone

MINUTE = 60


def parse_ts(value: str) -> datetime:
    """Parse an ISO-8601 timestamp and normalise it to UTC."""
    if not isinstance(value, str):
        raise ValueError("timestamp must be an ISO-8601 string")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:  # pragma: no cover - message clarity
        raise ValueError(f"invalid ISO-8601 timestamp: {value!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def to_minute(value: str) -> int:
    """Convert an ISO-8601 timestamp into an integer minute index.

    The timestamp must be aligned to a whole minute; seconds are allowed only
    when zero, which keeps the "integer minutes" rule unambiguous.
    """
    dt = parse_ts(value)
    if dt.second or dt.microsecond:
        raise ValueError("timestamps must be aligned to a whole minute")
    return int(dt.timestamp()) // MINUTE


def from_minute(minute: int) -> str:
    """Render a minute index back to an ISO-8601 UTC string."""
    return datetime.fromtimestamp(minute * MINUTE, tz=timezone.utc).isoformat().replace(
        "+00:00", "Z"
    )


Range = tuple[int, int]  # (start_inclusive, end_exclusive) in minutes


def normalise(ranges: list[Range]) -> list[Range]:
    """Merge touching/overlapping ranges; used for display only."""
    if not ranges:
        return []
    ordered = sorted(ranges)
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        last_start, last_end = merged[-1]
        if start <= last_end:
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


def intersect(a: list[Range], b: list[Range]) -> list[Range]:
    """Intersection of two sets of half-open ranges (already normalised)."""
    result: list[Range] = []
    i = j = 0
    while i < len(a) and j < len(b):
        start = max(a[i][0], b[j][0])
        end = min(a[i][1], b[j][1])
        if start < end:
            result.append((start, end))
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return result
