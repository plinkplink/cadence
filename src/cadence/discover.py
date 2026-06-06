"""R3 audition loop — the candidate generator.

Turns the user's liked tracks (👍/🔥) into new tracks to audition. Two Last.fm-backed candidate
sources, drained **round-robin** under one shared `[discovery].refill_batch` budget so neither
starves the other:

  1. **similar-artists** — per seed (a distinct cleaned `artist` from a `feedback IN (1,2)` track,
     🔥 first): `similar_artists` (cached) → each new similar artist → `top_tracks`.
  2. **tags** (R3 follow-up) — per liked sub-genre tag (aggregated from `lastfm_tags`/`subgenre`/
     `genre` of liked tracks, most-liked first): `tag_top_tracks` → `(artist, title)` pairs.

Each candidate then runs the same core: `resolve_youtube_id("artist title")` →
`enqueue(source_kind='audition', discovered_via=…)`. A **mainstream guard** drops blocklisted /
downvoted / `too_poppy`-tagged artists (and blocklisted tags) before resolve, and ids already in
the library are skipped, so a refill only ever adds genuinely new auditions (the download-archive
+ `dedup.py` are a second backstop). The network/DSP seams are injected so the default test suite
stays offline.

The deferred Bandcamp/RYM + 1001tracklists scrapers are **not** here: all three turned out to be
Cloudflare/JS-gated and unscrapeable from a headless server (see PASSDOWN). The tag source is the
robust, API-backed replacement for the "browse by micro-genre" intent; DJ-set tracklist mining is
deferred pending a headless-browser investigation.
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Iterator

from . import lastfm, pipeline
from .config import Config
from .db import Database
from .enqueue import enqueue

log = logging.getLogger("cadence.discover")


@dataclass
class RefillResult:
    """What one refill run did, surfaced by the API and logged by the worker."""
    seeds: int = 0          # liked artists used as similar-artist expansion seeds
    tag_seeds: int = 0      # liked tags used as tag-source seeds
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
    tag_tracks=lastfm.tag_top_tracks,
) -> RefillResult:
    """Expand liked artists + tags into fresh `source_kind='audition'` rows. Idempotent, bounded.

    No-ops (returns zeros) unless discovery is enabled *and* Last.fm is reachable — every source is
    Last.fm-backed, so a keyless install has nothing to discover from. The two sources are drained
    round-robin under the single `refill_batch` budget so neither starves the other.
    """
    result = RefillResult()
    if not (cfg.discovery.enabled and cfg.lastfm.active):
        return result

    conn = db.conn()
    seeds = _liked_artists(conn)
    result.seeds = len(seeds)
    tags = _liked_tags(conn, cfg) if cfg.discovery.tag_seeding else []
    result.tag_seeds = len(tags)
    if not (seeds or tags):
        return result

    blocked = _blocked_artists(conn, cfg)
    existing_ids = {r["youtube_id"] for r in conn.execute("SELECT youtube_id FROM tracks")}

    sources: list[Iterator[tuple[str, str, str]]] = []
    if seeds:
        sources.append(_similar_candidates(conn, cfg, seeds, blocked, similar, top_tracks))
    if tags:
        sources.append(_tag_candidates(tags, cfg, tag_tracks))

    _consume(db, cfg, sources, blocked=blocked, existing_ids=existing_ids,
             resolve=resolve, result=result)

    log.info("audition refill: %s", result.as_dict())
    return result


def _consume(
    db: Database,
    cfg: Config,
    sources: list[Iterator[tuple[str, str, str]]],
    *,
    blocked: set[str],
    existing_ids: set[str],
    resolve,
    result: RefillResult,
) -> None:
    """Drain candidate `sources` round-robin into audition rows, bounded by `refill_batch`.

    Each candidate is `(artist, title, discovered_via)`. The artist mainstream-guard and a
    per-run `(artist, title)` dedup apply uniformly here so every source is filtered the same way;
    a candidate whose `resolve` misses or whose id is already in the library is skipped."""
    batch = cfg.discovery.refill_batch
    seen_candidates: set[str] = set()
    active = list(sources)
    while active and result.enqueued < batch:
        for source in list(active):
            if result.enqueued >= batch:
                break
            try:
                art, title, via = next(source)
            except StopIteration:
                active.remove(source)
                continue
            akey = _norm(art)
            if not akey or not title or akey in blocked:
                continue
            ckey = f"{akey}\t{_norm(title)}"
            if ckey in seen_candidates:
                continue
            seen_candidates.add(ckey)
            result.candidates += 1
            vid = resolve(f"{art} {title}", cfg)
            if not vid or vid in existing_ids:
                result.skipped += 1
                continue
            url = f"https://www.youtube.com/watch?v={vid}"
            try:
                enqueue(db, url, source_kind="audition", discovered_via=via)
            except ValueError:
                result.skipped += 1
                continue
            existing_ids.add(vid)
            result.enqueued += 1


def _similar_candidates(
    conn, cfg: Config, seeds: list[str], blocked: set[str], similar, top_tracks
) -> Iterator[tuple[str, str, str]]:
    """Yield `(artist, title, provenance)` from similar-artists of each liked seed.

    Blocked similar artists are skipped *before* their top-tracks are fetched (don't waste a call),
    and an artist already expanded under an earlier seed isn't re-expanded — both lazily, so the
    round-robin consumer pulls only as many candidates as the batch budget needs."""
    seen_similar: set[str] = set()
    for seed in seeds:
        for art in _cached_similar(conn, cfg, seed, similar):
            key = _norm(art)
            if not key or key in seen_similar:
                continue
            seen_similar.add(key)
            if key in blocked:
                continue
            for title in top_tracks(art, cfg):
                yield art, title, f"lastfm:similar:{seed}"


def _tag_candidates(tags: list[str], cfg: Config, tag_tracks) -> Iterator[tuple[str, str, str]]:
    """Yield `(artist, title, provenance)` from the top tracks of each liked tag (lazily)."""
    for tag in tags:
        for art, title in tag_tracks(tag, cfg):
            yield art, title, f"lastfm:tag:{tag}"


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


def _liked_tags(conn, cfg: Config) -> list[str]:
    """The top liked sub-genre tags — seeds for the tag source, most-liked first.

    Aggregates tags from up/banger-rated tracks: the crowd `lastfm_tags` (R2) plus the LLM-inferred
    `subgenre`/`genre`. A 🔥 (feedback=2) contributes double an 👍 (feedback=1) so bangers steer the
    micro-genres browsed. Config `tag_blocklist` tags are dropped (the mainstream guard, tag side).
    Returns at most `cfg.discovery.num_tag_seeds`, ordered by weight (ties broken alphabetically)."""
    blocked = set(cfg.discovery.tag_blocklist)
    weights: Counter[str] = Counter()
    rows = conn.execute(
        "SELECT feedback, lastfm_tags, subgenre, genre FROM tracks WHERE feedback IN (1, 2)"
    ).fetchall()
    for r in rows:
        weight = 2 if r["feedback"] == 2 else 1
        for tag in _decode(r["lastfm_tags"]) + [r["subgenre"], r["genre"]]:
            norm = _norm(tag)
            if norm and norm not in blocked:
                weights[norm] += weight
    ranked = sorted(weights.items(), key=lambda kv: (-kv[1], kv[0]))
    return [tag for tag, _ in ranked[: cfg.discovery.num_tag_seeds]]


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
