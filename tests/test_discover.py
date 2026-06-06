"""Unit tests for the R3 candidate generator (discover.py). All network/DSP seams are injected
(fake `similar` / `top_tracks` / `resolve`), so these are deterministic and offline — they drive
the real DB through the real `enqueue` path and assert the audition rows that result.
"""

from __future__ import annotations

import dataclasses

from cadence import discover


def _active(cfg, **disc_over):
    """cfg with discovery enabled AND Last.fm active (both are required to discover anything)."""
    cfg = dataclasses.replace(cfg, lastfm=dataclasses.replace(cfg.lastfm, api_key="k", enabled=True))
    return dataclasses.replace(cfg, discovery=dataclasses.replace(cfg.discovery, enabled=True, **disc_over))


def _add(db, *, youtube_id, artist=None, title=None, feedback=None,
         source_kind="manual", status="ready", reason_tags=None):
    now = "2026-01-01T00:00:00+00:00"
    db.conn().execute(
        "INSERT INTO tracks (youtube_id, source_url, raw_title, artist, title, feedback, "
        "reason_tags, source_kind, status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (youtube_id, f"https://y/{youtube_id}", title or "", artist, title, feedback,
         reason_tags, source_kind, status, now, now),
    )
    db.conn().commit()


def _similar(mapping):
    """Fake `lastfm.similar_artists`: returns mapping[artist] (a list), [] otherwise; counts calls."""
    def similar(artist, cfg):
        similar.calls.append(artist)
        return list(mapping.get(artist, []))
    similar.calls = []
    return similar


def _top_tracks(default=("Hit",)):
    return lambda artist, cfg: list(default)


def _resolve(skip=()):
    """Fake yt-dlp resolve: hands out fresh valid 11-char ids, None for any `skip`-listed query."""
    state = {"n": 0}
    def resolve(query, cfg):
        if query in skip:
            return None
        i = state["n"]
        state["n"] += 1
        return f"vid{i:08d}"   # 11 chars, all valid youtube-id characters
    return resolve


def _auditions(db):
    return db.conn().execute(
        "SELECT youtube_id, artist, discovered_via, source_kind, status FROM tracks "
        "WHERE source_kind = 'audition' ORDER BY id"
    ).fetchall()


def test_refill_enqueues_auditions_from_liked_artist(db, cfg):
    _add(db, youtube_id="seed0000000", artist="Noisia", feedback=2)
    result = discover.refill_auditions(
        db, _active(cfg),
        similar=_similar({"Noisia": ["Phace", "Mefjus"]}),
        top_tracks=_top_tracks(),
        resolve=_resolve(),
    )
    rows = _auditions(db)
    assert result.seeds == 1
    assert result.enqueued == 2 and len(rows) == 2
    assert {r["status"] for r in rows} == {"queued"}             # fresh, undrained
    assert all(r["discovered_via"] == "lastfm:similar:Noisia" for r in rows)


def test_disabled_is_a_noop(db, cfg):
    _add(db, youtube_id="seed0000000", artist="Noisia", feedback=2)
    # discovery off (enabled defaults False) — must not enqueue or even call the seams.
    result = discover.refill_auditions(
        db, dataclasses.replace(cfg, lastfm=dataclasses.replace(cfg.lastfm, api_key="k", enabled=True)),
        similar=_similar({"Noisia": ["Phace"]}), top_tracks=_top_tracks(), resolve=_resolve(),
    )
    assert result.enqueued == 0 and _auditions(db) == []


def test_no_seeds_when_nothing_liked(db, cfg):
    _add(db, youtube_id="meh00000000", artist="Noisia", feedback=None)   # unrated, not a seed
    _add(db, youtube_id="bad00000000", artist="Skrillex", feedback=-1)   # downvoted, not a seed
    result = discover.refill_auditions(db, _active(cfg), similar=_similar({}),
                                       top_tracks=_top_tracks(), resolve=_resolve())
    assert result.seeds == 0 and result.enqueued == 0


def test_config_blocklist_filters_candidates(db, cfg):
    _add(db, youtube_id="seed0000000", artist="Noisia", feedback=2)
    result = discover.refill_auditions(
        db, _active(cfg, blocklist=("Phace",)),
        similar=_similar({"Noisia": ["Phace", "Mefjus"]}),
        top_tracks=_top_tracks(), resolve=_resolve(),
    )
    arts = {r["artist"] for r in _auditions(db)}   # artist is NULL until cleaned — assert via provenance instead
    assert result.enqueued == 1                    # only Mefjus survived the guard


def test_downvoted_and_too_poppy_artists_are_guarded(db, cfg):
    _add(db, youtube_id="seed0000000", artist="Noisia", feedback=2)
    _add(db, youtube_id="down0000000", artist="Phace", feedback=-1)                # downvoted → blocked
    _add(db, youtube_id="popp0000000", artist="Mefjus", reason_tags='["too_poppy"]')  # too_poppy → blocked
    result = discover.refill_auditions(
        db, _active(cfg),
        similar=_similar({"Noisia": ["Phace", "Mefjus", "Current Value"]}),
        top_tracks=_top_tracks(), resolve=_resolve(),
    )
    assert result.enqueued == 1   # only Current Value got through


def test_known_youtube_ids_are_skipped(db, cfg):
    _add(db, youtube_id="seed0000000", artist="Noisia", feedback=2)
    _add(db, youtube_id="dup00000000", artist="Phace", title="Old", status="ready")
    # resolve always points at an id we already have → nothing new enqueued.
    result = discover.refill_auditions(
        db, _active(cfg),
        similar=_similar({"Noisia": ["Phace"]}),
        top_tracks=_top_tracks(),
        resolve=lambda q, c: "dup00000000",
    )
    assert result.enqueued == 0 and result.skipped >= 1 and _auditions(db) == []


def test_refill_is_bounded_by_batch(db, cfg):
    _add(db, youtube_id="seed0000000", artist="Noisia", feedback=2)
    result = discover.refill_auditions(
        db, _active(cfg, refill_batch=2),
        similar=_similar({"Noisia": ["A", "B", "C", "D", "E"]}),
        top_tracks=_top_tracks(default=("One", "Two")),
        resolve=_resolve(),
    )
    assert result.enqueued == 2 and len(_auditions(db)) == 2


def test_similar_list_is_cached_across_runs(db, cfg):
    _add(db, youtube_id="seed0000000", artist="Noisia", feedback=2)
    sim = _similar({"Noisia": ["Phace"]})
    active = _active(cfg)
    discover.refill_auditions(db, active, similar=sim, top_tracks=_top_tracks(), resolve=_resolve())
    discover.refill_auditions(db, active, similar=sim, top_tracks=_top_tracks(), resolve=_resolve())
    assert sim.calls == ["Noisia"]   # second run served the similar list from the cache


def test_stale_cache_is_refetched(db, cfg):
    _add(db, youtube_id="seed0000000", artist="Noisia", feedback=2)
    # Seed a cache entry older than the TTL — must be re-queried, not served stale.
    db.conn().execute(
        "INSERT INTO lastfm_similar_cache (artist, similar, fetched_at) VALUES (?, ?, ?)",
        ("noisia", '["StaleOnly"]', "2000-01-01T00:00:00+00:00"),
    )
    db.conn().commit()
    sim = _similar({"Noisia": ["Phace"]})
    discover.refill_auditions(db, _active(cfg, cache_ttl_days=7),
                              similar=sim, top_tracks=_top_tracks(), resolve=_resolve())
    assert sim.calls == ["Noisia"]   # TTL expired → went back to Last.fm


def test_count_unrated_auditions(db, cfg):
    _add(db, youtube_id="aud00000001", source_kind="audition", status="ready", feedback=None)
    _add(db, youtube_id="aud00000002", source_kind="audition", status="queued", feedback=None)
    _add(db, youtube_id="aud00000003", source_kind="audition", status="ready", feedback=1)   # rated
    _add(db, youtube_id="aud00000004", source_kind="audition", status="error", feedback=None)  # dead
    _add(db, youtube_id="man00000001", source_kind="manual", status="ready", feedback=None)   # not audition
    assert discover.count_unrated_auditions(db) == 2
