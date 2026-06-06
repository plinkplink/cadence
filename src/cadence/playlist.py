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

# Harmonic match factors (Part A1 of the plan): a track at `bpm` also "fits" a band if double-time
# (×2), halftime (÷2), or the 3:2 stride feel (×1.5) lands inside it. This both opens the techno /
# halftime tempo zones from a library measured at running tempo and cancels librosa's octave error
# (a 174 BPM track mis-tagged 87 still matches a 170–190 band via ×2).
_HARMONIC_FACTORS = (0.5, 1.0, 1.5, 2.0)


def played_seconds(track: dict) -> float:
    """A track's post-trim play length: `end-start` when both trim bounds are set, else duration.

    Mirrors `sync._est_bytes`'s duration logic so the playlist total matches the exported copy.
    """
    start, end = track.get("trim_start_sec"), track.get("trim_end_sec")
    if start is not None and end is not None and end > start:
        return end - start
    return track.get("duration_sec") or 0.0


def build_band_playlist(
    db: Database,
    bpm_min: float,
    bpm_max: float,
    target_seconds: float,
    *,
    harmonic: bool = False,
) -> tuple[list[dict], float]:
    """Return `(tracks, total_seconds)`: ready tracks fitting [bpm_min, bpm_max] filling ~target.

    Eligible = `status='ready'` with a non-null `bpm`. In the default (exact) mode the raw `bpm`
    must land in the band; with `harmonic=True` a track also qualifies if any harmonic multiple
    (×0.5/×1.5/×2 — see `_HARMONIC_FACTORS`) lands in it. Tracks are ordered by the closeness of
    their *best-fitting* multiple to the band center (then newest-first) so the tightest tempos
    fill first, then greedily accumulated until the played-duration total reaches `target_seconds`.
    The track that crosses the target is included, so the total is the smallest length ≥ target (or
    the whole eligible set if it's shorter than the target).
    """
    rows = db.conn().execute(
        "SELECT id, youtube_id, artist, title, bpm, duration_sec, trim_start_sec, trim_end_sec, "
        "created_at FROM tracks "
        "WHERE status = 'ready' AND bpm IS NOT NULL"
    ).fetchall()

    center = (bpm_min + bpm_max) / 2
    factors = _HARMONIC_FACTORS if harmonic else (1.0,)
    scored: list[tuple[float, dict]] = []
    for row in rows:
        track = dict(row)
        dist = _band_distance(track["bpm"], bpm_min, bpm_max, center, factors)
        if dist is not None:
            scored.append((dist, track))
    scored.sort(key=lambda pair: (pair[0], _neg_created(pair[1]), -pair[1]["id"]))

    selected: list[dict] = []
    total = 0.0
    for _, track in scored:
        if total >= target_seconds:
            break
        selected.append(track)
        total += played_seconds(track)
    return selected, total


def _band_distance(
    bpm: float, bpm_min: float, bpm_max: float, center: float, factors: tuple[float, ...]
) -> float | None:
    """Distance from `center` of the best multiple of `bpm` that lands in the band, or None.

    Returns the smallest `|bpm*f - center|` over `factors` whose `bpm*f` falls within the band;
    None when no multiple fits (the track is ineligible). With `factors=(1.0,)` this is exact-band
    matching; the harmonic factor set widens eligibility to the related tempo zones.
    """
    best: float | None = None
    for factor in factors:
        value = bpm * factor
        if bpm_min <= value <= bpm_max:
            dist = abs(value - center)
            if best is None or dist < best:
                best = dist
    return best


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
