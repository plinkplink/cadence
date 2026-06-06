"""R3 audition loop — the candidate generator.

Turns the user's liked tracks (👍/🔥) into new tracks to audition. v1 has a single candidate
source: Last.fm similar-artists. Per seed (a distinct cleaned `artist` from a `feedback IN (1,2)`
track, 🔥 first):

    seed → similar_artists (cached) → each new similar artist → top_tracks
         → resolve_youtube_id("artist title") → enqueue(source_kind='audition', discovered_via=…)

A **mainstream guard** drops blocklisted / downvoted / `too_poppy`-tagged artists before resolve,
and ids already in the library are skipped, so a refill only ever adds genuinely new auditions
(the download-archive + `dedup.py` are a second backstop). A run is bounded by
`[discovery].refill_batch`. Both triggers — `POST /api/discover/refill` and the worker's idle
low-water check — call `refill_auditions`; the network/DSP seams are injected so the default test
suite stays offline.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

from . import lastfm, pipeline
from .config import Config
from .db import Database
from .enqueue import enqueue

log = logging.getLogger("cadence.discover")


@dataclass
class RefillResult:
    """What one refill run did, surfaced by the API and logged by the worker."""
    seeds: int = 0          # liked artists used as expansion seeds
    candidates: int = 0     # (artist, title) candidates resolved after filtering
    enqueued: int = 0       # new audition rows created
    skipped: int = 0        # candidates dropped (unresolvable / already in library)

    def as_dict(self) -> dict:
        return asdict(self)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _norm(name: str | None) -> str:
    """Collapse whitespace + casefold — the form used for cache keys and set membership."""
    return " ".join((name or "").split()).casefold()


def refill_auditions(
    db: Database,
    cfg: Config,
    *,
    resolve=pipeline.resolve_youtube_id,
    similar=lastfm.similar_artists,
    top_tracks=lastfm.top_tracks,
) -> RefillResult:
    """Expand liked artists into fresh `source_kind='audition'` rows. Idempotent and bounded.

    No-ops (returns zeros) unless discovery is enabled *and* Last.fm is reachable — similar-artists
    is the only source, so a keyless install has nothing to discover from.
    """
    result = RefillResult()
    if not (cfg.discovery.enabled and cfg.lastfm.active):
        return result

    conn = db.conn()
    seeds = _liked_artists(conn)
    result.seeds = len(seeds)
    if not seeds:
        return result

    blocked = _blocked_artists(conn, cfg)
    existing_ids = {r["youtube_id"] for r in conn.execute("SELECT youtube_id FROM tracks")}
    batch = cfg.discovery.refill_batch
    seen_similar: set[str] = set()

    for seed in seeds:
        if result.enqueued >= batch:
            break
        for art in _cached_similar(conn, cfg, seed, similar):
            if result.enqueued >= batch:
                break
            key = _norm(art)
            if not key or key in seen_similar:
                continue
            seen_similar.add(key)
            if key in blocked:
                continue
            for title in top_tracks(art, cfg):
                if result.enqueued >= batch:
                    break
                result.candidates += 1
                vid = resolve(f"{art} {title}", cfg)
                if not vid or vid in existing_ids:
                    result.skipped += 1
                    continue
                url = f"https://www.youtube.com/watch?v={vid}"
                try:
                    enqueue(db, url, source_kind="audition",
                            discovered_via=f"lastfm:similar:{seed}")
                except ValueError:
                    result.skipped += 1
                    continue
                existing_ids.add(vid)
                result.enqueued += 1

    log.info("audition refill: %s", result.as_dict())
    return result


def count_unrated_auditions(db: Database) -> int:
    """Pending auditions awaiting a verdict — the worker's low-water gauge.

    Counts unrated `audition` rows in any live state (queued/in-flight/ready) so a refill isn't
    re-triggered while a previous batch is still downloading. Dead rows (duplicate/error) don't
    count — they'll never reach the audition tab."""
    row = db.conn().execute(
        "SELECT COUNT(*) AS n FROM tracks "
        "WHERE source_kind = 'audition' AND feedback IS NULL "
        "AND status NOT IN ('duplicate', 'error')"
    ).fetchone()
    return row["n"]


# ---- seeds / guard / cache helpers -----------------------------------------


def _liked_artists(conn) -> list[str]:
    """Distinct cleaned artists from up/banger-rated tracks, 🔥 (feedback=2) first."""
    rows = conn.execute(
        "SELECT artist, MAX(feedback) AS best FROM tracks "
        "WHERE feedback IN (1, 2) AND artist IS NOT NULL AND TRIM(artist) != '' "
        "GROUP BY artist ORDER BY best DESC, artist COLLATE NOCASE"
    ).fetchall()
    return [r["artist"] for r in rows]


def _blocked_artists(conn, cfg: Config) -> set[str]:
    """The mainstream guard: config blocklist ∪ downvoted artists ∪ `too_poppy`-tagged artists.

    All normalized for membership tests against similar-artist names. `too_poppy` is matched with a
    JSON `LIKE` on the `reason_tags` array — coarse but fine for a chip token, and it means a single
    'this is too poppy' rating teaches the guard to stop surfacing that artist's neighbours."""
    blocked = {_norm(a) for a in cfg.discovery.blocklist}
    rows = conn.execute(
        "SELECT DISTINCT artist FROM tracks WHERE artist IS NOT NULL AND ("
        "  feedback = -1 OR reason_tags LIKE '%too_poppy%')"
    ).fetchall()
    blocked.update(_norm(r["artist"]) for r in rows)
    blocked.discard("")
    return blocked


def _cached_similar(conn, cfg: Config, seed: str, similar) -> list[str]:
    """Similar artists for `seed`, served from `lastfm_similar_cache` within the TTL.

    On a cache miss/stale entry it queries Last.fm; a completed query (even an empty list) is cached
    with a fresh timestamp, but a transient failure (`similar` returns None) is NOT cached — we fall
    back to any stale entry rather than poisoning the cache with an empty result."""
    key = _norm(seed)
    row = conn.execute(
        "SELECT similar, fetched_at FROM lastfm_similar_cache WHERE artist = ?", (key,)
    ).fetchone()
    if row is not None and _fresh(row["fetched_at"], cfg.discovery.cache_ttl_days):
        return _decode(row["similar"])

    fetched = similar(seed, cfg)  # list | None
    if fetched is None:
        return _decode(row["similar"]) if row is not None else []

    conn.execute(
        "INSERT INTO lastfm_similar_cache (artist, similar, fetched_at) VALUES (?, ?, ?) "
        "ON CONFLICT(artist) DO UPDATE SET similar = excluded.similar, "
        "fetched_at = excluded.fetched_at",
        (key, json.dumps(fetched), _now_iso()),
    )
    conn.commit()
    return fetched


def _fresh(fetched_at: str, ttl_days: int) -> bool:
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(fetched_at)
    except (ValueError, TypeError):
        return False
    return age.days < ttl_days


def _decode(blob: str | None) -> list[str]:
    try:
        out = json.loads(blob) if blob else []
        return out if isinstance(out, list) else []
    except (ValueError, TypeError):
        return []
