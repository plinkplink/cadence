"""R3 audition loop — the candidate generator (+ R4b ranking).

Turns the user's liked tracks (👍/🔥) into new tracks to audition. Candidate sources are drained
**round-robin** under one shared `[discovery].refill_batch` budget so none starves the others. Two
are Last.fm-backed, two are ListenBrainz-backed (CC0, unkeyed — a different graph); each provider's
sources only join the round-robin when that provider is `active`:

  1. **similar-artists** (Last.fm) — per seed (a distinct cleaned `artist` from a `feedback IN (1,2)`
     track, 🔥 first): `similar_artists` (cached) → each new similar artist → `top_tracks`.
  2. **tags** (Last.fm, R3 follow-up) — per liked sub-genre tag (aggregated from `lastfm_tags`/
     `subgenre`/`genre` of liked tracks, most-liked first): `tag_top_tracks` → `(artist, title)`.
  3. **artist-radio** (ListenBrainz, post-R4) — per liked-artist seed: LB Radio `artist:(<seed>)` →
     `(artist, title)` pairs. Provenance `listenbrainz:artist:<seed>`.
  4. **tag-radio** (ListenBrainz, post-R4) — per liked tag: LB Radio `tag:(<tag>)` → `(artist,
     title)` pairs. Provenance `listenbrainz:tag:<tag>`.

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

**R4b ranking** scores the audition queue against the R4a taste profile so the best candidates
float to the top. `score_candidate` is the pure, deterministically-testable core:

    score = Σ tag_weight(candidate tags) + artist_weight(artist) + harmonic-fit + novelty

The taste terms are signed (a disliked tag/artist subtracts), so "− disliked" needs no separate
term — the profile's negative weights carry it. `harmonic-fit` rewards a candidate whose BPM (via
R5's `_HARMONIC_FACTORS`) lands in one of the user's *dominant* tempo bands; `novelty` rewards
liked tags the library under-represents (the counter-echo-chamber lever). Two seams use it: a
cheap pre-download filter in refill (drop sub-`score_floor` junk before spending a download) and a
worker idle pass (`score_auditions`) that writes the full post-enrichment score to `candidate_score`
— full because the BPM/tags it needs only exist after enrichment (see PASSDOWN's sequencing note).
"""

from __future__ import annotations

import json
import logging
import math
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Iterator

from . import lastfm, listenbrainz, pipeline, taste, telemetry
from .config import Config
from .db import Database
from .enqueue import enqueue
from .playlist import _HARMONIC_FACTORS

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


def sources_available(cfg: Config) -> bool:
    """Is at least one candidate provider reachable (Last.fm keyed, or ListenBrainz enabled)?

    The refill gate: discovery has nothing to draw from unless a provider is `active`. Last.fm needs
    a key (`cfg.lastfm.active`); ListenBrainz is CC0/unkeyed so it's active on its `enabled` flag
    alone. Callers still AND this with `cfg.discovery.enabled` — this only answers "is there a
    source", not "is discovery on"."""
    return cfg.lastfm.active or cfg.listenbrainz.active


def refill_auditions(
    db: Database,
    cfg: Config,
    *,
    resolve=pipeline.resolve_youtube_id,
    similar=lastfm.similar_artists,
    top_tracks=lastfm.top_tracks,
    tag_tracks=lastfm.tag_top_tracks,
    lb_artist=listenbrainz.artist_radio,
    lb_tag=listenbrainz.tag_radio,
) -> RefillResult:
    """Expand liked artists + tags into fresh `source_kind='audition'` rows. Idempotent, bounded.

    No-ops (returns zeros) unless discovery is enabled *and* at least one candidate provider is
    reachable (`sources_available`) — a keyless, ListenBrainz-off install has nothing to discover
    from. All active sources are drained round-robin under the single `refill_batch` budget so none
    starves the others; a provider's sources only join the round-robin when that provider is active,
    so the source set adapts to whichever of Last.fm / ListenBrainz is configured.
    """
    result = RefillResult()
    if not (cfg.discovery.enabled and sources_available(cfg)):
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
    if cfg.lastfm.active:
        if seeds:
            sources.append(_similar_candidates(conn, cfg, seeds, blocked, similar, top_tracks))
        if tags:
            sources.append(_tag_candidates(tags, cfg, tag_tracks))
    if cfg.listenbrainz.active:
        if seeds:
            sources.append(_lb_artist_candidates(seeds, cfg, lb_artist))
        if tags:
            sources.append(_lb_tag_candidates(tags, cfg, lb_tag))

    # R4b: the taste profile lets refill drop sub-threshold junk *before* it spends a download.
    ctx = build_scoring_context(conn, cfg)
    _consume(db, cfg, sources, blocked=blocked, existing_ids=existing_ids,
             resolve=resolve, result=result, ctx=ctx)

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
    ctx: "ScoringContext",
) -> None:
    """Drain candidate `sources` round-robin into audition rows, bounded by `refill_batch`.

    Each candidate is `(artist, title, discovered_via)`. The artist mainstream-guard and a
    per-run `(artist, title)` dedup apply uniformly here so every source is filtered the same way;
    a candidate whose `resolve` misses or whose id is already in the library is skipped. R4b adds a
    pre-download taste filter: a candidate whose *provisional* score (artist + provenance tag, no
    BPM yet) is below `score_floor` is dropped before resolve, so a download is never spent on a
    candidate the profile actively dislikes."""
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
            if _prescore(art, via, ctx) < cfg.discovery.score_floor:
                result.skipped += 1
                continue
            vid = resolve(f"{art} {title}", cfg)
            if not vid or vid in existing_ids:
                result.skipped += 1
                continue
            url = f"https://www.youtube.com/watch?v={vid}"
            try:
                # Seed the row with the Last.fm names we searched for — the worker uses them
                # directly instead of LLM-parsing the (often bare) YouTube title.
                enqueue(db, url, source_kind="audition", discovered_via=via,
                        artist=art, title=title)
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


def _lb_artist_candidates(
    seeds: list[str], cfg: Config, lb_artist
) -> Iterator[tuple[str, str, str]]:
    """Yield `(artist, title, provenance)` from ListenBrainz LB Radio seeded on each liked artist.

    Lazy, like the Last.fm generators — the round-robin pulls only as many as the batch needs, and
    the shared `_consume` handles the artist mainstream-guard + cross-source dedup, so this stays a
    thin per-seed radio call (no cache: LB Radio is a fresh generative playlist each time)."""
    for seed in seeds:
        for art, title in lb_artist(seed, cfg):
            yield art, title, f"listenbrainz:artist:{seed}"


def _lb_tag_candidates(tags: list[str], cfg: Config, lb_tag) -> Iterator[tuple[str, str, str]]:
    """Yield `(artist, title, provenance)` from ListenBrainz LB Radio seeded on each liked tag."""
    for tag in tags:
        for art, title in lb_tag(tag, cfg):
            yield art, title, f"listenbrainz:tag:{tag}"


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
    """Distinct cleaned artists from up/banger-rated tracks, 🔥 (feedback=2) first.

    The **only** source of similar-artist candidate expansion seeds (`_similar_candidates` /
    `_lb_artist_candidates` draw from this). Disliked artists are deliberately absent — their
    similar lists are cached for the *affinity map* (`fetch_disliked_similar`) but must never
    surface as auditions, so this liked-only query is what keeps the two roles separate."""
    rows = conn.execute(
        "SELECT artist, MAX(feedback) AS best FROM tracks "
        "WHERE feedback IN (1, 2) AND artist IS NOT NULL AND TRIM(artist) != '' "
        "GROUP BY artist ORDER BY best DESC, artist COLLATE NOCASE"
    ).fetchall()
    return [r["artist"] for r in rows]


def _disliked_artists(conn) -> list[str]:
    """Distinct cleaned artists from 👎-rated tracks — seeds for the affinity map's *negative* side.

    These feed `fetch_disliked_similar` (their similar lists are cached so `build_neighbor_affinity`
    can push a candidate *down* for sitting near a disliked artist). They are **not** returned by
    `_liked_artists`, so they can never become candidate-expansion seeds — a disliked artist's
    neighbourhood informs ranking but is never auditioned."""
    rows = conn.execute(
        "SELECT artist FROM tracks "
        "WHERE feedback = -1 AND artist IS NOT NULL AND TRIM(artist) != '' "
        "GROUP BY artist ORDER BY artist COLLATE NOCASE"
    ).fetchall()
    return [r["artist"] for r in rows]


def fetch_disliked_similar(
    db: Database, cfg: Config, *, similar=lastfm.similar_artists
) -> int:
    """Populate `lastfm_similar_cache` with the similar lists of distinct 👎 artists (idle pass).

    The graph-affinity unlock: the cache historically held only *liked* seeds' neighbourhoods, so
    the negative side of `build_neighbor_affinity` was empty and the term self-gated to 0. This pass
    seeds the disliked side. It shares every rule with `_cached_similar`:

      * **TTL** — a seed already cached fresh (within `cache_ttl_days`) is skipped.
      * **Empty-vs-failed** — a completed query (even an empty list) is cached with a fresh
        timestamp (terminal — a niche artist with no similars settles, never re-fetched each cycle);
        a transient failure (`similar` returns `None`) is NOT cached, so it retries on a later pass
        and never poisons the map with a fake empty.

    **Bounded per idle cycle** by `[discovery].disliked_seed_batch` (0 disables the pass) so it
    never monopolises the worker or hammers Last.fm — it drips coverage in over successive idle
    cycles. These seeds are *cache-only*: they never enter `_liked_artists`, so they never become
    audition candidates. Returns the number of seeds fetched this pass (0 when caught up)."""
    batch = cfg.discovery.disliked_seed_batch
    if batch <= 0 or not cfg.lastfm.active:
        return 0
    conn = db.conn()
    cached = {
        row["artist"]: row["fetched_at"]
        for row in conn.execute("SELECT artist, fetched_at FROM lastfm_similar_cache")
    }
    fetched = 0
    for seed in _disliked_artists(conn):
        if fetched >= batch:
            break
        key = _norm(seed)
        if not key:
            continue
        stamp = cached.get(key)
        if stamp is not None and _fresh(stamp, cfg.discovery.cache_ttl_days):
            continue  # already covered within the TTL
        result = similar(seed, cfg)  # list | None
        if result is None:
            continue  # transient failure — don't cache, retry next pass (never poison)
        conn.execute(
            "INSERT INTO lastfm_similar_cache (artist, similar, fetched_at) VALUES (?, ?, ?) "
            "ON CONFLICT(artist) DO UPDATE SET similar = excluded.similar, "
            "fetched_at = excluded.fetched_at",
            (key, json.dumps(result), _now_iso()),
        )
        conn.commit()
        fetched += 1
    if fetched:
        log.info("disliked-seed similar cache: fetched %d list(s)", fetched)
    return fetched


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


# ---- R4b candidate ranking -------------------------------------------------


@dataclass
class ScoringContext:
    """Everything the scorer needs, gathered once per pass so `score_candidate` stays pure.

    `tag_weights`/`artist_weights` are the R4a taste profile (signed, [-1, 1], normalized keys).
    `bands` are the user's dominant tempo bands `(min, max, weight)` with `weight` in [0, 1] (the
    band's share of liked-track tempos), and `library_counts` is how often each tag already appears
    in the established (non-audition) library — the denominator for the novelty term.
    `neighbor_affinity` (roadmap #4) is the signed, capped Last.fm graph-affinity of a candidate
    *artist* (normalized name → affinity): positive when the artist sits in liked artists' similar
    lists, negative when near disliked ones — the cold-start signal for the `artist_term=0` hole."""
    tag_weights: dict[str, float] = field(default_factory=dict)
    artist_weights: dict[str, float] = field(default_factory=dict)
    bands: list[tuple[float, float, float]] = field(default_factory=list)
    library_counts: Counter[str] = field(default_factory=Counter)
    neighbor_affinity: dict[str, float] = field(default_factory=dict)
    # Roadmap #8: the nearest-centroid acoustic model (None = no coverage yet → term inert).
    acoustic: "AcousticModel | None" = None
    harmonic_bonus: float = 1.0
    novelty_bonus: float = 0.5
    graph_bonus: float = 0.0
    acoustic_bonus: float = 0.0
    # Roadmap #6: weight on the separable, capped implicit play/skip term (0 = OFF). Kept on the
    # context beside the other bonuses; the per-candidate play/skip counts are passed to
    # `score_candidate` directly (they live on the row, not in the shared context).
    implicit_bonus: float = 0.0


def build_scoring_context(conn, cfg: Config) -> ScoringContext:
    """Assemble a `ScoringContext` from the stored taste profile + the live library/tempo stats."""
    profile = taste.load_profile(conn)
    return ScoringContext(
        tag_weights=profile["tag_weights"],
        artist_weights=profile["artist_weights"],
        bands=_dominant_bands(conn, cfg),
        library_counts=_library_tag_counts(conn),
        neighbor_affinity=build_neighbor_affinity(
            load_similar_cache(conn), profile["artist_weights"],
            min_disliked_seeds=cfg.discovery.graph_min_disliked_seeds,
        ),
        acoustic=load_acoustic_model(conn),
        harmonic_bonus=cfg.discovery.harmonic_bonus,
        novelty_bonus=cfg.discovery.novelty_bonus,
        graph_bonus=cfg.discovery.graph_bonus,
        acoustic_bonus=cfg.discovery.acoustic_bonus,
        implicit_bonus=cfg.discovery.implicit_bonus,
    )


# ---- Last.fm graph-affinity (roadmap #4) -----------------------------------
#
# The similar-artist graph already sitting in `lastfm_similar_cache` (from the R3 refill) is
# distilled collaborative filtering. `artist_weights` covers only the *rated* artists, so nearly
# every fresh audition scores `artist_term=0`; the graph fills that hole as a ranking signal — a
# candidate artist earns positive affinity for appearing in a *liked* artist's similar list and
# negative for a *disliked* one. Two hub-bias defences, tuned against `eval.py`'s LOO AUC:
#   * `_GRAPH_RANK_DECAY` — geometric decay by rank *within* each list, so a seed's marquee
#     neighbour counts far more than its long tail (the tail is where mega-hubs pile up), and
#   * `_GRAPH_AFFINITY_CAP` — a clamp on each candidate's summed affinity, so one artist that is
#     "similar to everything" can't dominate the ranking by sheer connectedness.
# Built ONLY from the cache (no network in the scoring path); an artist absent from every cached
# list simply gets 0 and the term degrades to today's `artist_term`-only behaviour.
_GRAPH_RANK_DECAY = 0.85    # neighbour at rank i contributes seed_weight * DECAY**i
_GRAPH_AFFINITY_CAP = 1.5   # |summed affinity| clamp per candidate artist (hub-bias guard)

# The self-gate that closes the hole PR #41's back-test found. That gate REJECTED the term because
# the cache held only *liked* seeds' neighbourhoods (11 lists; 2 disliked artists), so affinity was
# a one-sided "near a liked artist" signal — and the downvoted auditions were themselves drawn from
# those liked neighbourhoods, so negatives sat *closer* than positives (mean +0.093 vs +0.077). The
# fix is `fetch_disliked_similar` seeding the negative side; this constant makes the term REFUSE to
# fire until that coverage exists. Until at least this many cached seeds carry a *negative* profile
# weight, `build_neighbor_affinity` returns an empty map (term contributes 0), so a freshly-deployed
# instance behaves exactly like today (graph off) and the term can never regress to the rejected
# liked-only behaviour. Chosen at 10: the live DB has 139 distinct downvoted artists, so 10 is a few
# idle cycles of `disliked_seed_batch` fetching (real coverage, ~7% of the disliked set and 5× the
# accidental 2-seed overlap that the gate rejected) while still gating out any liked-only regime.
_GRAPH_MIN_DISLIKED_SEEDS = 10


def load_similar_cache(conn) -> dict[str, list[str]]:
    """Read `lastfm_similar_cache` into `{normalized seed artist → [similar names]}` (no network).

    Keys are already normalized (`_cached_similar` stores `_norm(seed)`); empties are dropped. This
    is the raw material for `build_neighbor_affinity` and the only cache read in the scoring path."""
    out: dict[str, list[str]] = {}
    for row in conn.execute("SELECT artist, similar FROM lastfm_similar_cache"):
        sims = _decode(row["similar"])
        if sims:
            out[row["artist"]] = sims
    return out


def build_neighbor_affinity(
    similar_cache: dict[str, list[str]],
    artist_weights: dict[str, float],
    *,
    rank_decay: float | None = None,
    cap: float | None = None,
    min_disliked_seeds: int | None = None,
) -> dict[str, float]:
    """Signed, rank-decayed, capped graph affinity per candidate artist — pure and testable.

    For every cached seed that the taste profile has a (signed) weight for, each similar artist at
    rank `i` accrues `seed_weight * rank_decay**i` (so a liked seed pushes its neighbours up, a
    disliked seed pushes its neighbours down, and later ranks matter less). The per-candidate sum is
    then clamped to `±cap` so no single over-connected artist dominates. Seeds the profile is
    neutral on (weight 0 — including, in the LOO world, the held-out row's own artist) contribute
    nothing, which is exactly the leakage guard the back-test relies on.

    **Self-gate (the PR #41 unlock).** The term only earns its keep when the *negative* side has
    real coverage — that was the failure PR #41's gate caught (liked-only cache → negatives sat
    closer than positives). If fewer than `min_disliked_seeds` cached seeds carry a negative profile
    weight, this returns an empty map, so the term contributes 0 and a freshly-deployed instance is
    identical to graph-off until `fetch_disliked_similar` has dripped in coverage. It can therefore
    never regress to the rejected liked-only behaviour, regardless of the configured `graph_bonus`."""
    decay = _GRAPH_RANK_DECAY if rank_decay is None else rank_decay
    limit = _GRAPH_AFFINITY_CAP if cap is None else cap
    floor = _GRAPH_MIN_DISLIKED_SEEDS if min_disliked_seeds is None else min_disliked_seeds
    disliked_seeds = sum(
        1 for seed_key in similar_cache if artist_weights.get(seed_key, 0.0) < 0
    )
    if disliked_seeds < floor:
        return {}   # negative side too thin — refuse to fire (never liked-only again)
    affinity: dict[str, float] = {}
    for seed_key, sims in similar_cache.items():
        w = artist_weights.get(seed_key, 0.0)
        if not w or not sims:
            continue
        for rank, name in enumerate(sims):
            nkey = _norm(name)
            if nkey:
                affinity[nkey] = affinity.get(nkey, 0.0) + w * (decay ** rank)
    return {k: round(max(-limit, min(limit, v)), 4) for k, v in affinity.items()}


def top_neighbour_seed(
    similar_cache: dict[str, list[str]],
    artist_weights: dict[str, float],
    artist: str | None,
    *,
    rank_decay: float | None = None,
) -> str | None:
    """The *liked* seed whose similar list contributes the most positive affinity to `artist`.

    Powers the "in the neighbourhood of <artist>" explain line — only positive-weight (liked) seeds
    are considered, so the line always names a liked artist. Returns the normalized seed key (the
    caller resolves it to a display name) or None when no liked seed lists this artist."""
    ckey = _norm(artist)
    if not ckey:
        return None
    decay = _GRAPH_RANK_DECAY if rank_decay is None else rank_decay
    best_seed, best_contrib = None, 0.0
    for seed_key, sims in similar_cache.items():
        w = artist_weights.get(seed_key, 0.0)
        if w <= 0:
            continue
        for rank, name in enumerate(sims):
            if _norm(name) == ckey:
                contrib = w * (decay ** rank)
                if contrib > best_contrib:
                    best_seed, best_contrib = seed_key, contrib
                break
    return best_seed


# ---- Roadmap #8: acoustic taste vector (nearest-centroid content term) ------
#
# `pipeline.extract_audio_features` gives every enriched track a compact librosa vector (MFCC +
# spectral contrast + chroma + tempo). This term scores a candidate by whether it *sounds like* the
# tracks the listener liked, minus how much it sounds like the ones they disliked — the content
# signal for crate-digger candidates with empty crowd metadata (`lastfm_tags=[]`, unrated artist),
# where the tag/artist/graph terms are all ~0. Nearest-centroid (two mean vectors, not hundreds of
# coefficients) is one of the few models statistically sound at this rating volume.
#
#   acoustic_term = cos(vec, liked_centroid) − cos(vec, disliked_centroid)
#
# **Two normalization guards** (the roadmap's "no feature family swamps the cosine" + "guard the
# disliked centroid against one axis"):
#   * *Per-dimension standardization.* Raw MFCCs are orders of magnitude larger than chroma, so an
#     un-standardized cosine would be dictated entirely by the MFCC family. We z-score every
#     dimension against the rated set (mean/std over ALL rated vectors) before forming centroids or
#     scoring, so each of the 33 dims contributes on equal footing. A zero-variance dim gets std=1
#     (it then contributes 0 after centering — never a divide-by-zero).
#   * *Centroid clamp.* Each centroid dimension is clipped to ±`_ACOUSTIC_CENTROID_CLIP` (in std
#     units) so a single axis on which the (smaller, tighter) disliked class clusters hard — e.g.
#     an all-"too-poppy" downvote block — can't dominate the direction the cosine measures against.
# Built ONLY from stored vectors (no librosa in the scoring path). Ships OFF (`acoustic_bonus=0.0`)
# until back-tested on the tag-poor subset — the graph-term precedent.
_ACOUSTIC_CENTROID_CLIP = 2.5   # per-dim centroid clamp in std units (disliked-axis-domination guard)
_ACOUSTIC_MIN_PER_SIDE = 3      # need ≥ this many liked AND disliked vectors to form a two-sided model


@dataclass
class AcousticModel:
    """The standardized liked/disliked centroids + the standardization basis — pure and testable.

    `means`/`stds` are the per-dimension standardization parameters fit over ALL rated vectors;
    `liked_centroid`/`disliked_centroid` are the class means in that standardized space (clamped).
    `signed_term` maps a raw candidate vector to `cos(vec, liked) − cos(vec, disliked)`; the caller
    (`score_candidate`) scales that by `[discovery].acoustic_bonus`."""
    means: list[float] = field(default_factory=list)
    stds: list[float] = field(default_factory=list)
    liked_centroid: list[float] = field(default_factory=list)
    disliked_centroid: list[float] = field(default_factory=list)

    def signed_term(self, features: list[float] | None) -> float:
        """`cos(vec, liked_centroid) − cos(vec, disliked_centroid)` for a raw candidate vector.

        Returns 0.0 when the candidate has no vector, its length doesn't match the model, or either
        cosine is undefined (a zero-norm standardized vector). So an un-featurized candidate simply
        gets no acoustic signal (the term degrades to today's behaviour), never an error."""
        if not features or len(features) != len(self.means):
            return 0.0
        z = _standardize(features, self.means, self.stds)
        return round(_cosine(z, self.liked_centroid) - _cosine(z, self.disliked_centroid), 4)


def _standardize(vec: list[float], means: list[float], stds: list[float]) -> list[float]:
    """Z-score a vector against the model's per-dimension mean/std (std already floored to ≥ tiny)."""
    return [(v - m) / s for v, m, s in zip(vec, means, stds)]


def _cosine(a: list[float], b: list[float]) -> float:
    """Cosine similarity of two equal-length vectors; 0.0 if either has zero magnitude (undefined)."""
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def build_acoustic_model(rated_rows: list[dict]) -> AcousticModel | None:
    """Fit liked/disliked centroids from rated tracks' stored vectors — pure, leakage-safe, testable.

    `rated_rows` are dicts carrying `feedback` (−1/1/2) and `audio_features` (the JSON string the DB
    stores, or None). Rows with no/short/malformed vector are skipped. Returns None — the "no model"
    sentinel that makes the term inert — unless there are at least `_ACOUSTIC_MIN_PER_SIDE` liked AND
    disliked vectors (a two-sided centroid needs real coverage on both sides; below that the signal
    is noise). The standardization basis (`means`/`stds`) is fit over *all* the supplied vectors, so
    in the eval LOO world — where the caller passes only the *other* rows — the held-out track's own
    vector enters neither the centroids nor the standardization, the same leakage discipline the
    profile weights follow."""
    vecs: list[tuple[int, list[float]]] = []
    dim = 0
    for row in rated_rows:
        v = _decode(row.get("audio_features"))
        if not v:
            continue
        if not dim:
            dim = len(v)
        if len(v) != dim or any(not isinstance(x, (int, float)) for x in v):
            continue
        vecs.append((row["feedback"], [float(x) for x in v]))
    liked = [v for fb, v in vecs if fb in (1, 2)]
    disliked = [v for fb, v in vecs if fb == -1]
    if len(liked) < _ACOUSTIC_MIN_PER_SIDE or len(disliked) < _ACOUSTIC_MIN_PER_SIDE:
        return None
    means = [sum(col) / len(col) for col in zip(*(v for _, v in vecs))]
    stds = []
    for i, m in enumerate(means):
        var = sum((v[i] - m) ** 2 for _, v in vecs) / len(vecs)
        stds.append(math.sqrt(var) or 1.0)   # a zero-variance dim → std 1 (contributes 0, never ÷0)
    return AcousticModel(
        means=[round(m, 6) for m in means],
        stds=[round(s, 6) for s in stds],
        liked_centroid=_centroid(liked, means, stds),
        disliked_centroid=_centroid(disliked, means, stds),
    )


def _centroid(vecs: list[list[float]], means: list[float], stds: list[float]) -> list[float]:
    """Mean of the standardized `vecs`, per dimension, clamped to ±`_ACOUSTIC_CENTROID_CLIP`."""
    n = len(vecs)
    std_vecs = [_standardize(v, means, stds) for v in vecs]
    clip = _ACOUSTIC_CENTROID_CLIP
    return [
        round(max(-clip, min(clip, sum(sv[i] for sv in std_vecs) / n)), 6)
        for i in range(len(means))
    ]


def load_acoustic_model(conn) -> AcousticModel | None:
    """Fit the acoustic model from the live DB's rated, featurized tracks (the scoring-path entry).

    Reads every rated track that already carries an `audio_features` vector and hands them to the
    pure `build_acoustic_model`. Returns None (term inert) until both classes have enough featurized
    coverage — new installs build it up as the worker's idle feature pass sweeps the library."""
    rows = conn.execute(
        "SELECT feedback, audio_features FROM tracks "
        "WHERE feedback IN (-1, 1, 2) AND audio_features IS NOT NULL"
    ).fetchall()
    return build_acoustic_model([dict(r) for r in rows])


def _candidate_tags(row) -> list[str]:
    """The tag tokens of a candidate row: crowd `lastfm_tags` + LLM `subgenre`/`genre`/`mood`.

    Mirrors `taste._track_tags` exactly, so a candidate is scored against the same token namespace
    the R4a weights were built from."""
    return _decode(row["lastfm_tags"]) + [row["subgenre"], row["genre"], row["mood"]]


def _unique_norm(tags) -> list[str]:
    """Normalize tag tokens (casefold + collapse ws) and de-dup, dropping empties — so a tag that
    appears in both `lastfm_tags` and `subgenre` is counted once."""
    out: list[str] = []
    seen: set[str] = set()
    for tag in tags:
        key = _norm(tag)
        if key and key not in seen:
            seen.add(key)
            out.append(key)
    return out


def score_candidate(
    *, tags, artist, bpm, ctx: ScoringContext, features=None, play_count=0, skip_count=0
) -> float:
    """The R4b ranking score for one candidate — pure, so it's deterministically testable.

        score = Σ tag_weight(tags) + artist_weight(artist) + graph-affinity + acoustic
                + harmonic-fit + novelty + implicit(play/skip)

    The tag/artist terms are signed (disliked tokens subtract — that's the "− disliked" term); the
    graph term is the signed Last.fm neighbour affinity of the *artist* (roadmap #4 — the cold-start
    fill for `artist_term=0`, itself signed and already capped) scaled by `graph_bonus`; the acoustic
    term is the signed nearest-centroid content similarity of the track's `features` vector (roadmap
    #8 — the content fill for candidates whose crowd metadata is empty) scaled by `acoustic_bonus`;
    harmonic-fit and novelty are non-negative bonuses scaled by their configured weights. A missing
    `bpm` (a not-yet-enriched candidate) zeroes the harmonic term; a missing `features` (or no
    acoustic model / bonus 0) zeroes the acoustic term.

    `implicit` (roadmap #6) is the signed play/skip preference of THIS track's own preview behaviour
    (`telemetry.implicit_term`, in (-1, 1)), scaled by `implicit_bonus` — a **separable** term (it
    reads the row's counters, never the taste-profile weights) that is **capped** at `implicit_bonus`
    by construction and defaults OFF (bonus 0). It contributes 0 for a candidate with no preview
    signal, so callers that don't pass counts (the pre-download `_prescore`, the LOO harness) are
    unaffected."""
    keys = _unique_norm(tags)
    tag_term = sum(ctx.tag_weights.get(k, 0.0) for k in keys)
    artist_term = ctx.artist_weights.get(_norm(artist), 0.0)
    graph = ctx.neighbor_affinity.get(_norm(artist), 0.0) * ctx.graph_bonus
    acoustic = (ctx.acoustic.signed_term(features) if ctx.acoustic else 0.0) * ctx.acoustic_bonus
    harmonic = _harmonic_fit(bpm, ctx.bands) * ctx.harmonic_bonus
    novelty = _novelty(keys, ctx) * ctx.novelty_bonus
    implicit = telemetry.implicit_term(play_count, skip_count) * ctx.implicit_bonus
    return round(tag_term + artist_term + graph + acoustic + harmonic + novelty + implicit, 4)


def _prescore(artist: str, via: str, ctx: ScoringContext) -> float:
    """A candidate's provisional score at refill time, from only what's known pre-download.

    The candidate has no row yet (no BPM, no crowd tags), but the provenance string of a tag-source
    candidate (`<provider>:tag:<tag>`, either `lastfm:` or `listenbrainz:`) carries the tag it came
    from, which is itself a scorable token. Used purely to drop sub-`score_floor` junk before a
    download is spent."""
    parts = via.split(":", 2)
    tags = [parts[2]] if len(parts) == 3 and parts[1] == "tag" else []
    return score_candidate(tags=tags, artist=artist, bpm=None, ctx=ctx)


def _harmonic_fit(bpm, bands: list[tuple[float, float, float]]) -> float:
    """The weight of the best dominant band the candidate's BPM harmonically fits, else 0.0.

    Reuses R5's `_HARMONIC_FACTORS` (×0.5/×1/×1.5/×2) so a 174-BPM track fits a 170–190 band and an
    octave-mis-tagged 87 still fits it via ×2 (same logic as the harmonic playlist builder)."""
    if not bpm or not bands:
        return 0.0
    best = 0.0
    for lo, hi, weight in bands:
        if any(lo <= bpm * f <= hi for f in _HARMONIC_FACTORS):
            best = max(best, weight)
    return best


def _dominant_bands(conn, cfg: Config) -> list[tuple[float, float, float]]:
    """The user's preferred tempo bands, each weighted by its share of liked-track tempos.

    For every configured `[bpm].presets` band, count how many liked (👍/🔥) tracks harmonically fit
    it; the busiest band gets weight 1.0 and the rest scale proportionally (peak-normalized). Empty
    bands are dropped, and an empty list (no liked tempos yet) makes harmonic-fit a no-op."""
    bpms = [
        r["bpm"] for r in conn.execute(
            "SELECT bpm FROM tracks WHERE feedback IN (1, 2) AND bpm IS NOT NULL"
        )
    ]
    return dominant_bands_from_bpms(bpms, cfg)


def dominant_bands_from_bpms(bpms, cfg: Config) -> list[tuple[float, float, float]]:
    """Pure peak-normalized dominant-band computation from a bag of liked-track tempos.

    Factored out of `_dominant_bands` so the offline back-test harness (`eval.py`) can build a
    leave-one-out `ScoringContext` from an in-memory row subset using the *exact* production band
    logic, without a DB round-trip. Empty input (no liked tempos) yields an empty list (harmonic
    fit becomes a no-op)."""
    if not bpms:
        return []
    counts: list[tuple[float, float, int]] = []
    for preset in cfg.bpm.presets:
        lo, hi = float(preset.bpm_min), float(preset.bpm_max)
        n = sum(1 for b in bpms if any(lo <= b * f <= hi for f in _HARMONIC_FACTORS))
        if n:
            counts.append((lo, hi, n))
    peak = max((n for _, _, n in counts), default=0)
    if not peak:
        return []
    return [(lo, hi, round(n / peak, 3)) for lo, hi, n in counts]


def _library_tag_counts(conn) -> Counter[str]:
    """How often each tag token appears in the established (non-audition) library.

    The novelty denominator: a liked tag the user already has a lot of is *not* novel, while a liked
    tag the library barely carries is the under-represented direction worth surfacing. Auditions
    are excluded — they're the unrated candidates we're ranking, not the established taste."""
    counts: Counter[str] = Counter()
    rows = conn.execute(
        "SELECT lastfm_tags, subgenre, genre, mood FROM tracks "
        "WHERE source_kind IS NULL OR source_kind != 'audition'"
    ).fetchall()
    for row in rows:
        for key in _unique_norm(_candidate_tags(row)):
            counts[key] += 1
    return counts


def _novelty(keys: list[str], ctx: ScoringContext) -> float:
    """Reward a candidate's *liked* tags in inverse proportion to how common they already are.

    Only positively-weighted tags contribute (novelty steers exploration toward the taste, not
    toward random noise): each adds `weight / (1 + library_count)`, so a loved tag the user owns
    none of contributes its full weight and one they already have plenty of barely moves the score.
    """
    total = 0.0
    for key in keys:
        weight = ctx.tag_weights.get(key, 0.0)
        if weight > 0:
            total += weight / (1 + ctx.library_counts.get(key, 0))
    return total


# Above this |acoustic_term| the "sounds like" line is worth showing — below it the content signal
# is too faint to be an honest human reason (cosine differences near 0 are noise at this data volume).
_ACOUSTIC_EXPLAIN_EPS = 0.05


def explain(
    *, tags, artist, profile: dict, neighbourhood: str | None = None, acoustic: float | None = None
) -> str:
    """A short human "why" line for an audition card, from the stored taste profile (no DB/bands).

    Surfaces the dominant interpretable signals — the top matching liked tags, the artist verdict,
    the graph neighbourhood, and the acoustic verdict — rather than the exact formula; harmonic/
    novelty are score-only nuances. When the graph term fired (roadmap #4), `neighbourhood` names the
    top-contributing liked artist so a cold artist with `artist_term=0` still gets a human reason.
    When the acoustic term fired (roadmap #8), `acoustic` is its signed value: a clearly-positive one
    adds "sounds like your likes" (the crate-digger payoff — a reason even when tags AND artist are
    unknown), a clearly-negative one warns it sounds like disliked tracks. Pure and cheap so the API
    can derive it per row without rebuilding a full `ScoringContext`."""
    tw, aw = profile.get("tag_weights", {}), profile.get("artist_weights", {})
    matched = sorted(
        ((tw.get(k, 0.0), k) for k in _unique_norm(tags) if tw.get(k, 0.0) > 0),
        reverse=True,
    )
    parts: list[str] = []
    if matched:
        parts.append("matches " + ", ".join(k for _, k in matched[:3]))
    artist_w = aw.get(_norm(artist), 0.0)
    if artist_w > 0:
        parts.append(f"liked artist {artist}")
    elif artist_w < 0:
        parts.append(f"⚠ disliked artist {artist}")
    if neighbourhood:
        parts.append(f"in the neighbourhood of {neighbourhood}")
    if acoustic is not None and acoustic >= _ACOUSTIC_EXPLAIN_EPS:
        parts.append("sounds like your likes")
    elif acoustic is not None and acoustic <= -_ACOUSTIC_EXPLAIN_EPS:
        parts.append("⚠ sounds like disliked tracks")
    if any(tw.get(k, 0.0) < 0 for k in _unique_norm(tags)):
        parts.append("has disliked tags")
    return "; ".join(parts) or "no strong taste signal yet"


def score_auditions(db: Database, cfg: Config) -> int:
    """Score every fully-enriched, unscored audition against the current taste profile (idle pass).

    Post-enrichment by design: a candidate has no BPM or crowd tags until the worker enriches it,
    so the harmonic-fit/tag terms only become real once enrichment is done. The gate requires the
    fields the scorer reads (BPM + cleaned artist + characterization, and Last.fm tags when a key is
    configured); `candidate_score IS NULL` is the done-flag, so a row is scored exactly once until
    the profile changes (the worker nulls audition scores on a rebuild to force a rescore). Does NOT
    bump `updated_at` — `candidate_score` is library metadata and auditions never reach the device.
    Returns the number of rows scored."""
    conn = db.conn()
    pending = [
        "source_kind = 'audition'", "status = 'ready'", "candidate_score IS NULL",
        "bpm IS NOT NULL", "tags_cleaned = 1", "chars_done = 1", "features_done = 1",
    ]
    if cfg.lastfm.active:
        pending.append("lastfm_done = 1")
    rows = conn.execute(
        "SELECT id, artist, bpm, lastfm_tags, subgenre, genre, mood, audio_features, "
        "play_count, skip_count FROM tracks WHERE " + " AND ".join(pending)
    ).fetchall()
    if not rows:
        return 0
    ctx = build_scoring_context(conn, cfg)
    for row in rows:
        # Roadmap #6: fold in this row's own preview play/skip behaviour (the implicit term is 0 when
        # `implicit_bonus` is 0 — the default — so this is a no-op until opted in). Because scoring is
        # gated on `candidate_score IS NULL`, a row already scored won't pick up preview signal that
        # accrues *after* it was scored until the next profile rebuild nulls scores and forces a
        # rescore — acceptable for a deliberately gentle nudge.
        score = score_candidate(
            tags=_candidate_tags(row), artist=row["artist"], bpm=row["bpm"], ctx=ctx,
            features=_decode(row["audio_features"]),
            play_count=row["play_count"], skip_count=row["skip_count"],
        )
        conn.execute("UPDATE tracks SET candidate_score = ? WHERE id = ?", (score, row["id"]))
    conn.commit()
    log.info("scored %d audition(s)", len(rows))
    return len(rows)


def clear_audition_scores(db: Database) -> None:
    """Null every audition's `candidate_score` so the next idle pass rescores against a new profile.

    Called by the worker right after a taste-profile rebuild — the weights changed, so every cached
    score is stale. No `updated_at` bump (auditions are off-device library metadata)."""
    conn = db.conn()
    conn.execute("UPDATE tracks SET candidate_score = NULL WHERE source_kind = 'audition'")
    conn.commit()
