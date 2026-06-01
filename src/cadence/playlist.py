"""BPM-band playlist builder (§8 Phase 4 dashboard).

A pure selection function over the DB — like `sync.select_tracks`, it's unit-testable without
HTTP or a real device. The dashboard previews the result; saving it persists the membership
snapshot in `saved_playlists`, and the device sync writes it as an `.m3u` (see sync.py).

The library is the source of truth here too: only `status='ready'` tracks with a measured BPM in
the band are eligible. Length budgeting uses the *played* (post-trim) duration so the running
total matches what the device copy will actually play (the trim is baked at export).
"""

from __future__ import annotations

from .db import Database


def played_seconds(track: dict) -> float:
    """A track's post-trim play length: `end-start` when both trim bounds are set, else duration.

    Mirrors `sync._est_bytes`'s duration logic so the playlist total matches the exported copy.
    """
    start, end = track.get("trim_start_sec"), track.get("trim_end_sec")
    if start is not None and end is not None and end > start:
        return end - start
    return track.get("duration_sec") or 0.0


def build_band_playlist(
    db: Database, bpm_min: float, bpm_max: float, target_seconds: float
) -> tuple[list[dict], float]:
    """Return `(tracks, total_seconds)`: ready tracks in [bpm_min, bpm_max] filling ~target_seconds.

    Eligible = `status='ready'` with a non-null `bpm` inside the band. Tracks are ordered by
    closeness to the band center (then newest-first) so the best-fitting tempos fill first, then
    greedily accumulated until the played-duration total reaches `target_seconds`. The track that
    crosses the target is included, so the total is the smallest length ≥ target (or the whole
    eligible set if it's shorter than the target).
    """
    rows = db.conn().execute(
        "SELECT id, youtube_id, artist, title, bpm, duration_sec, trim_start_sec, trim_end_sec, "
        "created_at FROM tracks "
        "WHERE status = 'ready' AND bpm IS NOT NULL AND bpm BETWEEN ? AND ?",
        (bpm_min, bpm_max),
    ).fetchall()

    center = (bpm_min + bpm_max) / 2
    tracks = sorted(
        (dict(r) for r in rows),
        key=lambda t: (abs(t["bpm"] - center), _neg_created(t), -t["id"]),
    )

    selected: list[dict] = []
    total = 0.0
    for track in tracks:
        if total >= target_seconds:
            break
        selected.append(track)
        total += played_seconds(track)
    return selected, total


def _neg_created(track: dict):
    """Sort key fragment for newest-first by `created_at` (ISO strings sort lexically)."""
    # Negate by reversing the comparison: wrap so larger (newer) timestamps sort first.
    return _Reversed(track.get("created_at") or "")


class _Reversed:
    """Wrap a value so it sorts in descending order inside a tuple sort key."""

    __slots__ = ("value",)

    def __init__(self, value):
        self.value = value

    def __lt__(self, other: "_Reversed") -> bool:
        return self.value > other.value

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Reversed) and self.value == other.value
