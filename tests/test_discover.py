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
         source_kind="manual", status="ready", reason_tags=None,
         lastfm_tags=None, subgenre=None, genre=None):
    now = "2026-01-01T00:00:00+00:00"
    db.conn().execute(
        "INSERT INTO tracks (youtube_id, source_url, raw_title, artist, title, feedback, "
        "reason_tags, lastfm_tags, subgenre, genre, source_kind, status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (youtube_id, f"https://y/{youtube_id}", title or "", artist, title, feedback,
         reason_tags, lastfm_tags, subgenre, genre, source_kind, status, now, now),
    )
    db.conn().commit()


def _tag_tracks(mapping):
    """Fake `lastfm.tag_top_tracks`: returns mapping[tag] ([(artist,title),…]); counts calls."""
    def tag_tracks(tag, cfg):
        tag_tracks.calls.append(tag)
        return list(mapping.get(tag, []))
    tag_tracks.calls = []
    return tag_tracks


def _none_tag_tracks():
    """A tag fake that must never be called (used to prove the tag source stays dormant)."""
    def tag_tracks(tag, cfg):
        raise AssertionError(f"tag source must not run; called for {tag!r}")
    return tag_tracks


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


def test_auditions_are_seeded_with_known_artist_and_title(db, cfg):
    # The candidate (artist, title) we searched YouTube for is stored on the row, so the worker
    # uses the canonical Last.fm names instead of LLM-parsing the (often bare) YouTube title.
    _add(db, youtube_id="seed0000000", artist="Noisia", feedback=2)
    discover.refill_auditions(
        db, _active(cfg),
        similar=_similar({"Noisia": ["Phace"]}),
        top_tracks=lambda artist, cfg: ["Imho"],
        resolve=_resolve(),
    )
    row = _auditions(db)[0]
    assert row["artist"] == "Phace"
    seeded = db.conn().execute(
        "SELECT title FROM tracks WHERE youtube_id = ?", (row["youtube_id"],)
    ).fetchone()
    assert seeded["title"] == "Imho"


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


# --- R3 follow-up: tag source --------------------------------------------------


def test_tag_source_enqueues_from_liked_tags(db, cfg):
    _add(db, youtube_id="seed0000000", artist="Noisia", feedback=2, lastfm_tags='["neurofunk"]')
    result = discover.refill_auditions(
        db, _active(cfg),
        similar=_similar({}),                       # no similar-artist candidates — isolate the tag source
        top_tracks=_top_tracks(),
        tag_tracks=_tag_tracks({"neurofunk": [("Phace", "Imho")]}),
        resolve=_resolve(),
    )
    rows = _auditions(db)
    assert result.tag_seeds == 1 and result.enqueued == 1 and len(rows) == 1
    assert rows[0]["discovered_via"] == "lastfm:tag:neurofunk"


def test_tag_blocklist_filters_a_tag(db, cfg):
    _add(db, youtube_id="seed0000000", artist="Noisia", feedback=2,
         lastfm_tags='["pop", "neurofunk"]')
    tags = _tag_tracks({"neurofunk": [("Phace", "Imho")], "pop": [("Someone", "Hit")]})
    result = discover.refill_auditions(
        db, _active(cfg, tag_blocklist=("pop",)),
        similar=_similar({}), top_tracks=_top_tracks(), tag_tracks=tags, resolve=_resolve(),
    )
    assert tags.calls == ["neurofunk"]              # "pop" was guarded out before any query
    assert result.enqueued == 1


def test_artist_guard_applies_to_tag_candidates(db, cfg):
    _add(db, youtube_id="seed0000000", artist="Noisia", feedback=2, lastfm_tags='["neurofunk"]')
    _add(db, youtube_id="down0000000", artist="Skrillex", feedback=-1)   # downvoted → blocked
    result = discover.refill_auditions(
        db, _active(cfg),
        similar=_similar({}), top_tracks=_top_tracks(),
        tag_tracks=_tag_tracks({"neurofunk": [("Skrillex", "Bangarang"), ("Mefjus", "Blade")]}),
        resolve=_resolve(),
    )
    assert result.enqueued == 1                      # only Mefjus survived; Skrillex guarded


def test_sources_share_batch_round_robin(db, cfg):
    _add(db, youtube_id="seed0000000", artist="Noisia", feedback=2, lastfm_tags='["neurofunk"]')
    result = discover.refill_auditions(
        db, _active(cfg, refill_batch=4),
        similar=_similar({"Noisia": ["A", "B", "C", "D"]}),
        top_tracks=_top_tracks(),
        tag_tracks=_tag_tracks({"neurofunk": [("T1", "x"), ("T2", "y"), ("T3", "z"), ("T4", "w")]}),
        resolve=_resolve(),
    )
    vias = [r["discovered_via"] for r in _auditions(db)]
    assert result.enqueued == 4
    # round-robin → neither source starves: each contributes 2 of the 4 slots.
    assert sum(v == "lastfm:similar:Noisia" for v in vias) == 2
    assert sum(v == "lastfm:tag:neurofunk" for v in vias) == 2


def test_liked_tags_ranked_by_weight(db, cfg):
    # banger (feedback=2) tag outweighs an up-rated (feedback=1) tag; only the top seed is queried.
    _add(db, youtube_id="bang0000000", artist="A", feedback=2, lastfm_tags='["darkstep"]')
    _add(db, youtube_id="up000000000", artist="B", feedback=1, lastfm_tags='["jungle"]')
    tags = _tag_tracks({"darkstep": [("Current Value", "Hz")], "jungle": [("X", "Y")]})
    discover.refill_auditions(
        db, _active(cfg, num_tag_seeds=1),
        similar=_similar({}), top_tracks=_top_tracks(), tag_tracks=tags, resolve=_resolve(),
    )
    assert tags.calls == ["darkstep"]               # heavier-weighted tag wins the single seed slot


def test_num_tag_seeds_bounds_tags_queried(db, cfg):
    _add(db, youtube_id="seed0000000", artist="A", feedback=2, lastfm_tags='["a","b","c","d"]')
    tags = _tag_tracks({})                            # all empty — we only care which tags are queried
    discover.refill_auditions(
        db, _active(cfg, num_tag_seeds=2),
        similar=_similar({}), top_tracks=_top_tracks(), tag_tracks=tags, resolve=_resolve(),
    )
    assert tags.calls == ["a", "b"]                  # ties broken alphabetically, capped at 2


def test_tag_seeding_disabled_keeps_tag_source_dormant(db, cfg):
    _add(db, youtube_id="seed0000000", artist="Noisia", feedback=2, lastfm_tags='["neurofunk"]')
    result = discover.refill_auditions(
        db, _active(cfg, tag_seeding=False),
        similar=_similar({"Noisia": ["Phace"]}), top_tracks=_top_tracks(),
        tag_tracks=_none_tag_tracks(),               # asserts it is never called
        resolve=_resolve(),
    )
    assert result.tag_seeds == 0 and result.enqueued == 1   # only the similar source ran


# --- post-R4: ListenBrainz source ---------------------------------------------


def _lb_active(cfg, **disc_over):
    """cfg with discovery enabled AND ListenBrainz active — but Last.fm left INACTIVE (no key), so
    these tests exercise a ListenBrainz-only install where LB is the sole candidate provider."""
    cfg = dataclasses.replace(cfg, listenbrainz=dataclasses.replace(cfg.listenbrainz, enabled=True))
    return dataclasses.replace(cfg, discovery=dataclasses.replace(cfg.discovery, enabled=True, **disc_over))


def _lb(mapping):
    """Fake LB Radio source (artist_radio / tag_radio): mapping[seed] → [(artist,title),…]."""
    def lb(seed, cfg):
        lb.calls.append(seed)
        return list(mapping.get(seed, []))
    lb.calls = []
    return lb


def test_sources_available_reflects_either_provider(cfg):
    assert discover.sources_available(cfg) is False        # default: no Last.fm key, LB off
    lb_on = dataclasses.replace(cfg, listenbrainz=dataclasses.replace(cfg.listenbrainz, enabled=True))
    assert discover.sources_available(lb_on) is True       # unkeyed LB is active on `enabled` alone
    lfm_on = dataclasses.replace(cfg, lastfm=dataclasses.replace(cfg.lastfm, api_key="k", enabled=True))
    assert discover.sources_available(lfm_on) is True


def test_no_source_is_a_noop_even_when_discovery_enabled(db, cfg):
    _add(db, youtube_id="seed0000000", artist="Noisia", feedback=2)
    only_disc = dataclasses.replace(cfg, discovery=dataclasses.replace(cfg.discovery, enabled=True))
    result = discover.refill_auditions(db, only_disc, resolve=_resolve())   # neither provider active
    assert result.enqueued == 0 and _auditions(db) == []


def test_listenbrainz_artist_source_enqueues(db, cfg):
    # A Last.fm-less install still discovers: LB Radio artist-seeded on a liked artist.
    _add(db, youtube_id="seed0000000", artist="Noisia", feedback=2)
    result = discover.refill_auditions(
        db, _lb_active(cfg),
        lb_artist=_lb({"Noisia": [("Phace", "Imho"), ("Mefjus", "Blade")]}),
        resolve=_resolve(),
    )
    rows = _auditions(db)
    assert result.seeds == 1 and result.enqueued == 2 and len(rows) == 2
    assert all(r["discovered_via"] == "listenbrainz:artist:Noisia" for r in rows)


def test_listenbrainz_artist_source_seeds_known_artist_and_title(db, cfg):
    # Same seeded-enqueue contract as the Last.fm sources: canonical (artist, title) on the row.
    _add(db, youtube_id="seed0000000", artist="Noisia", feedback=2)
    discover.refill_auditions(
        db, _lb_active(cfg),
        lb_artist=_lb({"Noisia": [("Phace", "Imho")]}), resolve=_resolve(),
    )
    row = _auditions(db)[0]
    seeded = db.conn().execute(
        "SELECT artist, title FROM tracks WHERE youtube_id = ?", (row["youtube_id"],)
    ).fetchone()
    assert seeded["artist"] == "Phace" and seeded["title"] == "Imho"


def test_listenbrainz_tag_source_enqueues(db, cfg):
    _add(db, youtube_id="seed0000000", artist="Noisia", feedback=2, lastfm_tags='["neurofunk"]')
    result = discover.refill_auditions(
        db, _lb_active(cfg),
        lb_artist=_lb({}),                                  # no artist-radio candidates — isolate tags
        lb_tag=_lb({"neurofunk": [("Current Value", "Hz")]}),
        resolve=_resolve(),
    )
    rows = _auditions(db)
    assert result.tag_seeds == 1 and result.enqueued == 1 and len(rows) == 1
    assert rows[0]["discovered_via"] == "listenbrainz:tag:neurofunk"


def test_artist_guard_applies_to_listenbrainz_candidates(db, cfg):
    _add(db, youtube_id="seed0000000", artist="Noisia", feedback=2)
    _add(db, youtube_id="down0000000", artist="Skrillex", feedback=-1)   # downvoted → blocked
    result = discover.refill_auditions(
        db, _lb_active(cfg),
        lb_artist=_lb({"Noisia": [("Skrillex", "Bangarang"), ("Mefjus", "Blade")]}),
        resolve=_resolve(),
    )
    assert result.enqueued == 1   # only Mefjus survived the mainstream guard


def test_listenbrainz_disabled_keeps_lb_sources_dormant(db, cfg):
    # Last.fm active, ListenBrainz off → LB fakes must never be called.
    _add(db, youtube_id="seed0000000", artist="Noisia", feedback=2)
    def boom(seed, cfg):
        raise AssertionError(f"LB source must not run when disabled; called for {seed!r}")
    result = discover.refill_auditions(
        db, _active(cfg),
        similar=_similar({"Noisia": ["Phace"]}), top_tracks=_top_tracks(),
        lb_artist=boom, lb_tag=boom, resolve=_resolve(),
    )
    assert result.enqueued == 1   # only the Last.fm similar source ran


def test_lastfm_and_listenbrainz_share_the_round_robin(db, cfg):
    # Both providers active → all four sources drain round-robin under one batch, none starves.
    _add(db, youtube_id="seed0000000", artist="Noisia", feedback=2, lastfm_tags='["neurofunk"]')
    both = dataclasses.replace(
        _active(cfg, refill_batch=4),
        listenbrainz=dataclasses.replace(cfg.listenbrainz, enabled=True),
    )
    result = discover.refill_auditions(
        db, both,
        similar=_similar({"Noisia": ["LfmSim"]}), top_tracks=_top_tracks(default=("A",)),
        tag_tracks=_tag_tracks({"neurofunk": [("LfmTag", "B")]}),
        lb_artist=_lb({"Noisia": [("LbArt", "C")]}),
        lb_tag=_lb({"neurofunk": [("LbTag", "D")]}),
        resolve=_resolve(),
    )
    vias = {r["discovered_via"] for r in _auditions(db)}
    assert result.enqueued == 4
    assert vias == {
        "lastfm:similar:Noisia", "lastfm:tag:neurofunk",
        "listenbrainz:artist:Noisia", "listenbrainz:tag:neurofunk",
    }


def test_count_unrated_auditions(db, cfg):
    _add(db, youtube_id="aud00000001", source_kind="audition", status="ready", feedback=None)
    _add(db, youtube_id="aud00000002", source_kind="audition", status="queued", feedback=None)
    _add(db, youtube_id="aud00000003", source_kind="audition", status="ready", feedback=1)   # rated
    _add(db, youtube_id="aud00000004", source_kind="audition", status="error", feedback=None)  # dead
    _add(db, youtube_id="man00000001", source_kind="manual", status="ready", feedback=None)   # not audition
    assert discover.count_unrated_auditions(db) == 2
