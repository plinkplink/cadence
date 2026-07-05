"""Roadmap #2 — the audition outcome ledger + "is it working?" metrics.

Every audition verdict used to evaporate: promotion NULLs `candidate_score`, and a hard-delete
removes the row — so there was no way to know whether the recommender (or any individual source)
was converting. This module makes verdicts **durable and measurable** via the append-only
`audition_outcomes` table (see `db.SCHEMA`).

Two halves:

  * `record(...)` — the write seam. A plain insert on the request thread's connection, in the
    *same transaction* as the verdict itself (the caller commits once). Best-effort: it must never
    block the verdict, so a failed insert is swallowed with a warning. It writes only the ledger
    row — it does NOT touch `tracks`, so it can never bump `updated_at` / trigger a device re-bake.

  * `metrics(...)` — the read seam behind `GET /api/discover/metrics`. Pure aggregation over the
    ledger: overall keep-rate (with raw counts), a rolling window (last N days + last N verdicts,
    to see the trend), a per-provenance-source breakdown, and the score↔verdict relationship.

**Verdict vocabulary** (what the two write seams in `app.py` record):

  * ``kept``     — a 👍/🔥 rating **promotes** an audition to the device keep-set. The recommender
                   converted. Recorded with the `candidate_score` captured *before* promotion NULLs
                   it (the critical ordering the feedback endpoint honours).
  * ``rejected`` — a 👎 on an audition. It stays as negative signal, off the device — a miss.
  * ``deleted``  — a hard-delete of an *unrated* audition (the user threw it away without rating).
                   Also a miss.

Keep-rate = ``kept / total_verdicts`` (rejected + deleted are the non-keeps). **Append-only**: a
later verdict change appends a new row (a 👎'd audition the user later 👍s writes a second 'kept'
row). Promotion is terminal — a kept audition becomes `source_kind='manual'`, so a *subsequent*
library downvote on it is an ordinary library rating, not an audition verdict, and is not appended.
So in the common case each audition contributes exactly one ledger row.

**No backfill is possible.** Past verdicts are unrecoverable — promotions already nulled their
scores and deletions already removed their rows — so the ledger starts empty on first deploy. The
metrics `collecting_since` field (the earliest row's timestamp, or None) lets the dashboard say so.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

log = logging.getLogger("cadence.outcomes")

_VERDICTS = ("kept", "rejected", "deleted")

# Rolling-window defaults for the trend read-out: the calendar window and the "last N verdicts"
# window are shown alongside the all-time rate so the panel can answer "is it trending?".
_WINDOW_DAYS = 30
_RECENT_N = 20
# Below this many *scored* verdicts, keep-rate-by-score-tercile is statistically meaningless, so
# `metrics` returns just the mean-score comparison and leaves terciles empty (the honest choice).
_MIN_TERCILE_N = 6


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def record(
    conn,
    *,
    track_id: int | None,
    artist: str | None,
    title: str | None,
    discovered_via: str | None,
    candidate_score: float | None,
    verdict: str,
) -> None:
    """Append one verdict row to the ledger (best-effort, same transaction as the verdict).

    The caller has already read `candidate_score` *before* any promotion SQL nulled it and passes
    that snapshot here. We do NOT commit — the insert rides the caller's transaction so it's atomic
    with the verdict and commits alongside it. Best-effort by contract: a ledger failure must never
    sink the actual verdict, so any error is logged and swallowed (a plain in-process sqlite insert
    on the same connection shouldn't fail, but a durable-metrics side-table is not worth a 500)."""
    if verdict not in _VERDICTS:
        log.warning("refusing to record unknown verdict %r for track %s", verdict, track_id)
        return
    try:
        conn.execute(
            "INSERT INTO audition_outcomes "
            "(track_id, artist, title, discovered_via, candidate_score, verdict, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (track_id, artist, title, discovered_via, candidate_score, verdict, _now_iso()),
        )
    except Exception as e:  # noqa: BLE001 — the ledger is best-effort; never block the verdict
        log.warning("could not record audition outcome for track %s: %s", track_id, e)


def _source_group(discovered_via: str | None) -> str:
    """Group a provenance string to its source prefix, e.g. `lastfm:similar:Noisia` → `lastfm:similar`.

    Keeps the `<provider>:<kind>` head (the source that surfaced the candidate) and drops the
    per-seed tail, so the breakdown compares like sources (lastfm:similar / lastfm:tag /
    listenbrainz:artist / listenbrainz:tag) rather than fragmenting per seed artist/tag."""
    if not discovered_via:
        return "unknown"
    parts = discovered_via.split(":")
    return ":".join(parts[:2]) if len(parts) >= 2 else parts[0]


def _keep_rate(kept: int, total: int) -> float | None:
    """kept / total, or None when there are no verdicts (so the UI shows "—", not a fake 0%)."""
    return round(kept / total, 4) if total else None


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 4) if values else None


def _parse(ts: str | None) -> datetime | None:
    try:
        d = datetime.fromisoformat(ts) if ts else None
    except (ValueError, TypeError):
        return None
    if d is not None and d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d


def _tally(rows: list[dict]) -> dict:
    """Counts + keep-rate for a slice of ledger rows (all-time, a window, or one source)."""
    kept = sum(1 for r in rows if r["verdict"] == "kept")
    rejected = sum(1 for r in rows if r["verdict"] == "rejected")
    deleted = sum(1 for r in rows if r["verdict"] == "deleted")
    total = len(rows)
    return {"total": total, "kept": kept, "rejected": rejected, "deleted": deleted,
            "keep_rate": _keep_rate(kept, total)}


def _terciles(scored: list[dict]) -> list[dict]:
    """Keep-rate split into low/mid/high score terciles — does a higher score predict a keep?

    Over verdict rows that carry a `candidate_score` (kept + rejected; a 'deleted' unrated audition
    may still have been scored before deletion, and its throw-away counts as a non-keep). Sorted by
    score, split into three roughly-equal buckets. Empty below `_MIN_TERCILE_N` — terciles on a
    handful of rows are noise, and honesty at small n is the whole point of this panel."""
    if len(scored) < _MIN_TERCILE_N:
        return []
    ordered = sorted(scored, key=lambda r: r["candidate_score"])
    n = len(ordered)
    out = []
    for i, label in enumerate(("low", "mid", "high")):
        chunk = ordered[i * n // 3:(i + 1) * n // 3]
        if not chunk:
            continue
        kept = sum(1 for r in chunk if r["verdict"] == "kept")
        out.append({
            "label": label,
            "score_min": round(chunk[0]["candidate_score"], 4),
            "score_max": round(chunk[-1]["candidate_score"], 4),
            "total": len(chunk),
            "kept": kept,
            "keep_rate": _keep_rate(kept, len(chunk)),
        })
    return out


def metrics(conn, *, window_days: int = _WINDOW_DAYS, recent_n: int = _RECENT_N) -> dict:
    """Compute the "is discovery working?" read-out from the append-only ledger.

    Everything is derived — the ledger is never mutated here. Returns raw counts alongside every
    rate (12 verdicts is not statistical truth), so the dashboard can render the caveat itself. An
    empty ledger yields a fully-shaped zero response with `collecting_since=None`."""
    rows = [dict(r) for r in conn.execute(
        "SELECT track_id, discovered_via, candidate_score, verdict, created_at "
        "FROM audition_outcomes ORDER BY created_at ASC, id ASC"
    ).fetchall()]

    overall = _tally(rows)

    # Rolling window — a calendar window (last `window_days`) and the last `recent_n` verdicts, both
    # next to the all-time rate so the panel can show whether conversion is trending up or down.
    cutoff = datetime.now(timezone.utc) - timedelta(days=window_days)
    windowed = [r for r in rows if (_parse(r["created_at"]) or datetime.min.replace(
        tzinfo=timezone.utc)) >= cutoff]
    recent = rows[-recent_n:] if recent_n > 0 else []
    window = {
        "days": window_days,
        **{f"days_{k}": v for k, v in _tally(windowed).items()},
        "recent_n": recent_n,
        **{f"recent_{k}": v for k, v in _tally(recent).items()},
    }

    # Per-provenance-source breakdown (grouped to `<provider>:<kind>`), busiest source first.
    groups: dict[str, list[dict]] = {}
    for r in rows:
        groups.setdefault(_source_group(r["discovered_via"]), []).append(r)
    by_source = [{"source": src, **_tally(grp)} for src, grp in groups.items()]
    by_source.sort(key=lambda s: (-s["total"], s["source"]))

    # Score ↔ verdict: mean captured score of kept vs rejected (honest at small n) + terciles.
    kept_scores = [r["candidate_score"] for r in rows
                   if r["verdict"] == "kept" and r["candidate_score"] is not None]
    rejected_scores = [r["candidate_score"] for r in rows
                       if r["verdict"] == "rejected" and r["candidate_score"] is not None]
    scored = [r for r in rows if r["candidate_score"] is not None]
    score = {
        "kept": {"n": len(kept_scores), "mean": _mean(kept_scores)},
        "rejected": {"n": len(rejected_scores), "mean": _mean(rejected_scores)},
        "scored_n": len(scored),
        "terciles": _terciles(scored),
    }

    return {
        **overall,
        "window": window,
        "by_source": by_source,
        "score": score,
        "collecting_since": rows[0]["created_at"] if rows else None,
        "generated_at": _now_iso(),
    }
