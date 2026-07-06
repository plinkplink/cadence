"""Roadmap #6 — implicit preview telemetry (the play/skip beacon + its derived signals).

The in-dashboard preview player was a data black hole: behaviour there was thrown away. This module
turns it into a (deliberately noisy) signal. The audition inline player fires `POST /api/tracks/
{id}/play` past a dwell threshold or on an early skip; `record_play` classifies the event and folds
it into the reserved `play_count` + additive `skip_count`/`listen_ms` columns. Three read seams sit
on top of that:

  * `record_play(...)` — the write seam behind the beacon. Classifies one preview session as a
    *play-through* (natural end, long dwell, or ≥90 % of the track) or an *early skip*, then bumps the
    counters. It writes ONLY those three columns — never `updated_at` — because a play bakes no audio
    (the no-re-bake invariant). Best-effort like `outcomes.record`: a beacon is fire-and-forget, so a
    missing row is a no-op rather than an error. Does NOT commit — the endpoint owns the transaction.

  * `implicit_term(play_count, skip_count)` — the pure, **separable, capped** scoring signal. A net
    play-vs-skip preference in [-1, 1], shrunk toward 0 for low event counts (one skip is not a
    verdict). `discover.score_candidate` scales it by `[discovery].implicit_bonus` (default 0 = OFF),
    so it is opt-in, bounded by that weight, and lives OUTSIDE the taste-profile weights. Single-user
    implicit signal can't average out (a tab-away or a wrong-YouTube-resolve both look like skips), so
    it must never swamp an explicit 🔥/👎 — the cap is the guard.

  * `play_metrics(conn)` — the play-through-rate-per-provenance read-out, merged into
    `GET /api/discover/metrics` beside the outcome-ledger keep-rate so exploration can be *measured*:
    are explore/LB-sourced auditions played through or skipped in two seconds?
"""

from __future__ import annotations

import logging

from . import outcomes

log = logging.getLogger("cadence.telemetry")

# How much of a preview counts as a "played through" without an explicit end-of-track: reaching this
# fraction of the (known) duration is treated as a full listen, so a short 90-second cut the user
# hears out doesn't need to run all the way to `ended` to register as a positive.
_PLAYTHROUGH_FRACTION = 0.9

# Confidence shrink for `implicit_term`: with `n` total preview events the raw preference is scaled by
# n / (n + K), so a single skip contributes only 1/(1+K) of its face value and the signal firms up as
# events accrue. K=2 means one event ≈ 0.33× weight, three ≈ 0.6× — conservative, matching the "never
# swamp an explicit rating" posture. It also keeps |implicit_term| < 1 (raw is already in [-1, 1]).
_CONFIDENCE_K = 2.0


def record_play(
    conn,
    *,
    track_id: int,
    position_ms: int | None,
    duration_ms: int | None,
    ended: bool,
    dwell_ms: int,
) -> dict | None:
    """Fold one preview session into the play/skip counters (best-effort, caller commits).

    The beacon reports how far the preview got (`position_ms`), the track length it saw
    (`duration_ms`, may be null before metadata loads), and whether it reached the natural end
    (`ended`). We classify server-side (so the threshold is one authoritative place):

      * **played through** — `ended`, OR `position_ms >= dwell_ms`, OR it reached
        `_PLAYTHROUGH_FRACTION` of a known duration → `play_count += 1`.
      * **early skip** — anything shorter → `skip_count += 1`.

    Either way the listened position is added to `listen_ms` (cumulative dwell; the why-panel's mean).
    `position_ms` is clamped to `[0, duration]` so a stray `timeupdate` past the end can't inflate the
    dwell. Writes only the three telemetry columns — never `updated_at` (a play changes no baked
    audio). Returns a small classification dict, or None when the row is gone (a beacon that races a
    delete is a harmless no-op)."""
    row = conn.execute(
        "SELECT play_count, skip_count, listen_ms, duration_sec FROM tracks WHERE id = ?",
        (track_id,),
    ).fetchone()
    if row is None:
        return None

    pos = max(0, int(position_ms or 0))
    # Prefer the client-reported duration; fall back to the stored one. Clamp the position to it so a
    # timeupdate that fires slightly past the end (or a bogus payload) can't skew `listen_ms`.
    dur_ms = int(duration_ms) if duration_ms and duration_ms > 0 else (
        int(row["duration_sec"] * 1000) if row["duration_sec"] else None
    )
    if dur_ms:
        pos = min(pos, dur_ms)

    played_through = bool(ended) or pos >= dwell_ms or (
        dur_ms is not None and pos >= _PLAYTHROUGH_FRACTION * dur_ms
    )

    play_count = (row["play_count"] or 0) + (1 if played_through else 0)
    skip_count = (row["skip_count"] or 0) + (0 if played_through else 1)
    listen_ms = (row["listen_ms"] or 0) + pos
    # No `updated_at` in this UPDATE — the no-re-bake invariant (a play produces no new device audio).
    conn.execute(
        "UPDATE tracks SET play_count = ?, skip_count = ?, listen_ms = ? WHERE id = ?",
        (play_count, skip_count, listen_ms, track_id),
    )
    return {
        "track_id": track_id,
        "event": "played" if played_through else "skipped",
        "position_ms": pos,
        "play_count": play_count,
        "skip_count": skip_count,
        "listen_ms": listen_ms,
    }


def implicit_term(play_count: int | None, skip_count: int | None) -> float:
    """Signed, capped implicit preference in (-1, 1) from a track's play/skip counts — pure/testable.

    `(plays - skips) / (plays + skips)` is the net preference (+1 all play-throughs, -1 all skips),
    shrunk by a confidence factor `n / (n + K)` so a lone event barely moves and the signal firms up
    with volume. Zero when there is no preview signal yet. The magnitude is < 1 by construction, so
    scaling it by `[discovery].implicit_bonus` in `score_candidate` caps the term at that weight — the
    guarantee that a noisy implicit nudge can never overpower an explicit rating's tag/artist weight."""
    plays = int(play_count or 0)
    skips = int(skip_count or 0)
    n = plays + skips
    if n <= 0:
        return 0.0
    raw = (plays - skips) / n
    confidence = n / (n + _CONFIDENCE_K)
    return round(raw * confidence, 4)


def _rate(plays: int, total: int) -> float | None:
    """plays / total, or None when there are no events (UI shows "—", not a fake 0%)."""
    return round(plays / total, 4) if total else None


def play_metrics(conn) -> dict:
    """Play-through rate over auditions, overall and per provenance source (for the metrics panel).

    Aggregates the play/skip counters across `source_kind='audition'` rows that carry any preview
    signal, grouped to the `<provider>:<kind>` head via `outcomes._source_group` (so it lines up with
    the keep-rate breakdown — you can put play-through rate next to keep-rate for the same source).
    Everything is derived; nothing is mutated. Empty when no preview has been beaconed yet."""
    rows = conn.execute(
        "SELECT discovered_via, play_count, skip_count FROM tracks "
        "WHERE source_kind = 'audition' AND (COALESCE(play_count, 0) > 0 OR COALESCE(skip_count, 0) > 0)"
    ).fetchall()

    total_plays = sum(r["play_count"] or 0 for r in rows)
    total_skips = sum(r["skip_count"] or 0 for r in rows)

    groups: dict[str, list[int]] = {}
    for r in rows:
        acc = groups.setdefault(outcomes._source_group(r["discovered_via"]), [0, 0])
        acc[0] += r["play_count"] or 0
        acc[1] += r["skip_count"] or 0
    by_source = [
        {"source": src, "plays": p, "skips": k, "play_through_rate": _rate(p, p + k)}
        for src, (p, k) in groups.items()
    ]
    by_source.sort(key=lambda s: (-(s["plays"] + s["skips"]), s["source"]))

    return {
        "tracks_with_signal": len(rows),
        "total_plays": total_plays,
        "total_skips": total_skips,
        "play_through_rate": _rate(total_plays, total_plays + total_skips),
        "by_source": by_source,
    }
