"""R4b candidate-ranking unit tests (discover.py scorer + worker/API wiring).

Deterministic and offline: every test injects a fixed `taste_weights_json` blob — the exact shape
R4a stores — so the scoring formula, the harmonic-fit/novelty bonuses, the post-enrichment idle
pass, the pre-download filter, and the API ordering are all asserted independently of any LLM.
"""

from __future__ import annotations

import dataclasses
import json

from fastapi.testclient import TestClient

from cadence import discover, taste
from cadence.app import create_app
from cadence.discover import ScoringContext, score_candidate
from cadence.db import set_setting


def _set_profile(db, *, tag_weights=None, artist_weights=None):
    """Store an R4a-shaped taste profile so the scorer reads it via `taste.load_profile`."""
    conn = db.conn()
    set_setting(conn, taste.PROFILE_MD_KEY, "test profile")
    set_setting(conn, taste.WEIGHTS_KEY, json.dumps(
        {"tag_weights": tag_weights or {}, "artist_weights": artist_weights or {}}
    ))
    conn.commit()


def _ctx(*, tag_weights=None, artist_weights=None, bands=None, library_counts=None,
         harmonic_bonus=1.0, novelty_bonus=0.5):
    from collections import Counter
    return ScoringContext(
        tag_weights=tag_weights or {},
        artist_weights=artist_weights or {},
        bands=bands or [],
        library_counts=Counter(library_counts or {}),
        harmonic_bonus=harmonic_bonus,
        novelty_bonus=novelty_bonus,
    )


def _audition(db, *, youtube_id, artist=None, bpm=None, lastfm_tags=None, subgenre=None,
              genre=None, mood=None, status="ready", tags_cleaned=1, chars_done=1,
              candidate_score=None, feedback=None, source_kind="audition"):
    now = "2026-01-01T00:00:00+00:00"
    db.conn().execute(
        "INSERT INTO tracks (youtube_id, source_url, raw_title, artist, bpm, lastfm_tags, "
        "subgenre, genre, mood, status, tags_cleaned, chars_done, candidate_score, feedback, "
        "source_kind, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (youtube_id, f"https://y/{youtube_id}", "raw", artist, bpm,
         json.dumps(lastfm_tags) if lastfm_tags else None, subgenre, genre, mood,
         status, tags_cleaned, chars_done, candidate_score, feedback, source_kind, now, now),
    )
    db.conn().commit()


def _score_of(db, youtube_id):
    return db.conn().execute(
        "SELECT candidate_score FROM tracks WHERE youtube_id = ?", (youtube_id,)
    ).fetchone()["candidate_score"]


# ---- the pure scorer --------------------------------------------------------


def test_tag_and_artist_terms_are_signed():
    ctx = _ctx(tag_weights={"neurofunk": 1.0, "drum and bass": 0.5, "pop": -0.8},
               artist_weights={"noisia": 0.9, "popstar": -1.0}, novelty_bonus=0.0)
    liked = score_candidate(tags=["neurofunk", "drum and bass"], artist="Noisia", bpm=None, ctx=ctx)
    disliked = score_candidate(tags=["pop"], artist="Popstar", bpm=None, ctx=ctx)
    assert liked == 1.0 + 0.5 + 0.9            # Σ tag_weights + artist_weight, no bonuses
    assert disliked == -0.8 - 1.0              # "− disliked" is just the negative weights
    assert liked > disliked


def test_duplicate_tags_count_once():
    # "neurofunk" appearing in both lastfm_tags and subgenre must not be double-counted.
    ctx = _ctx(tag_weights={"neurofunk": 1.0}, novelty_bonus=0.0)
    assert score_candidate(tags=["neurofunk", "Neurofunk", " neurofunk "], artist=None,
                           bpm=None, ctx=ctx) == 1.0


def test_harmonic_fit_bonus_and_octave_recovery():
    ctx = _ctx(bands=[(170.0, 190.0, 1.0)], harmonic_bonus=2.0, novelty_bonus=0.0)
    assert score_candidate(tags=[], artist=None, bpm=174, ctx=ctx) == 2.0      # ×1 lands in band
    assert score_candidate(tags=[], artist=None, bpm=87, ctx=ctx) == 2.0       # ×2 recovers octave
    assert score_candidate(tags=[], artist=None, bpm=128, ctx=ctx) == 0.0      # fits no multiple
    assert score_candidate(tags=[], artist=None, bpm=None, ctx=ctx) == 0.0     # not-yet-enriched


def test_harmonic_fit_uses_best_band_weight():
    # A candidate fitting two bands takes the heavier (more-dominant) one.
    ctx = _ctx(bands=[(85.0, 95.0, 0.4), (170.0, 190.0, 1.0)], harmonic_bonus=1.0, novelty_bonus=0.0)
    assert score_candidate(tags=[], artist=None, bpm=174, ctx=ctx) == 1.0   # 174 fits ×1=174 & ×0.5=87


def test_novelty_rewards_underrepresented_liked_tags():
    # Same liked tag, but the rare one (library has none) beats the common one (library has 9).
    ctx = _ctx(tag_weights={"darkstep": 1.0}, library_counts={"darkstep": 9}, novelty_bonus=1.0)
    common = score_candidate(tags=["darkstep"], artist=None, bpm=None, ctx=ctx)
    ctx_rare = _ctx(tag_weights={"darkstep": 1.0}, novelty_bonus=1.0)
    rare = score_candidate(tags=["darkstep"], artist=None, bpm=None, ctx=ctx_rare)
    assert rare > common
    assert rare == 1.0 + 1.0 * (1.0 / 1)        # tag term + novelty(weight/(1+0))
    assert common == 1.0 + 1.0 * (1.0 / 10)     # novelty divided by 1+9


def test_novelty_ignores_disliked_tags():
    # A negatively-weighted tag contributes no novelty (exploration follows the taste, not noise).
    ctx = _ctx(tag_weights={"pop": -0.5}, novelty_bonus=1.0)
    assert score_candidate(tags=["pop"], artist=None, bpm=None, ctx=ctx) == -0.5


# ---- context built from the DB ----------------------------------------------


def test_dominant_bands_weighted_by_liked_tempo_share(db, cfg):
    # 3 liked tracks at 174 (the native DnB band) vs 1 at 130 (the techno band): the busy band
    # peak-normalizes to 1.0, the quiet one to 1/3.
    for i in range(3):
        _audition(db, youtube_id=f"dnb{i:08d}", bpm=174, feedback=2, source_kind="manual")
    _audition(db, youtube_id="tech0000000", bpm=130, feedback=1, source_kind="manual")
    bands = discover._dominant_bands(db.conn(), cfg)
    weights = {(lo, hi): w for lo, hi, w in bands}
    assert weights[(170.0, 190.0)] == 1.0
    assert weights[(128.0, 143.0)] == round(1 / 3, 3)


def test_library_counts_exclude_auditions(db):
    _audition(db, youtube_id="man00000000", subgenre="neurofunk", source_kind="manual")
    _audition(db, youtube_id="aud00000000", subgenre="neurofunk", source_kind="audition")
    counts = discover._library_tag_counts(db.conn())
    assert counts["neurofunk"] == 1     # the audition candidate is not "established" taste


# ---- the worker idle-pass scorer -------------------------------------------


def test_score_auditions_ranks_and_writes(db, cfg):
    _set_profile(db, tag_weights={"neurofunk": 1.0, "pop": -1.0}, artist_weights={"noisia": 0.8})
    _audition(db, youtube_id="good0000000", artist="Noisia", bpm=174, subgenre="neurofunk")
    _audition(db, youtube_id="bad00000000", artist="Nobody", bpm=128, subgenre="pop")
    n = discover.score_auditions(db, cfg)
    assert n == 2
    assert _score_of(db, "good0000000") > _score_of(db, "bad00000000")
    assert _score_of(db, "bad00000000") < 0     # disliked tag, unknown artist, no harmonic fit


def test_score_auditions_skips_unenriched_and_already_scored(db, cfg):
    _set_profile(db, tag_weights={"dnb": 1.0})
    _audition(db, youtube_id="nobpm000000", subgenre="dnb", bpm=None)            # not enriched
    _audition(db, youtube_id="nochar00000", subgenre="dnb", bpm=174, chars_done=0)  # not enriched
    _audition(db, youtube_id="done0000000", subgenre="dnb", bpm=174, candidate_score=5.0)  # scored
    _audition(db, youtube_id="ready0000000", subgenre="dnb", bpm=174)            # ← only this one
    n = discover.score_auditions(db, cfg)
    assert n == 1
    assert _score_of(db, "nobpm000000") is None
    assert _score_of(db, "done0000000") == 5.0          # untouched
    assert _score_of(db, "ready0000000") is not None


def test_score_auditions_ignores_manual_tracks(db, cfg):
    _set_profile(db, tag_weights={"dnb": 1.0})
    _audition(db, youtube_id="man00000000", subgenre="dnb", bpm=174, source_kind="manual")
    assert discover.score_auditions(db, cfg) == 0
    assert _score_of(db, "man00000000") is None


def test_clear_audition_scores(db):
    _audition(db, youtube_id="aud00000000", candidate_score=3.0, source_kind="audition")
    _audition(db, youtube_id="man00000000", candidate_score=2.0, source_kind="manual")
    discover.clear_audition_scores(db)
    assert _score_of(db, "aud00000000") is None
    assert _score_of(db, "man00000000") == 2.0    # only auditions are nulled


# ---- pre-download filter ----------------------------------------------------


def test_refill_drops_sub_threshold_candidates(db, cfg):
    # A disliked tag-source provenance scores negative → dropped before a download is spent.
    _add_seed(db)
    _set_profile(db, tag_weights={"neurofunk": 1.0, "pop": -1.0})
    cfg = _active(cfg, score_floor=0.0)

    def tag_tracks(tag, c):
        return {"neurofunk": [("Phace", "Imho")], "pop": [("Popstar", "Hit")]}.get(tag, [])

    # Seed both tags by giving the liked track both as lastfm_tags.
    db.conn().execute("UPDATE tracks SET lastfm_tags = ? WHERE youtube_id = 'seed0000000'",
                      (json.dumps(["neurofunk", "pop"]),))
    db.conn().commit()
    result = discover.refill_auditions(
        db, cfg, similar=lambda a, c: [], top_tracks=lambda a, c: [],
        tag_tracks=tag_tracks, resolve=_resolve(),
    )
    vias = [r["discovered_via"] for r in db.conn().execute(
        "SELECT discovered_via FROM tracks WHERE source_kind='audition'").fetchall()]
    assert "lastfm:tag:neurofunk" in vias       # liked tag survived
    assert "lastfm:tag:pop" not in vias         # disliked tag dropped pre-download
    assert result.skipped >= 1


def test_refill_prescore_applies_to_listenbrainz_tag_provenance(db, cfg):
    # The generalized _prescore extracts the tag from a `listenbrainz:tag:<tag>` provenance too, so a
    # disliked LB tag-radio candidate is dropped pre-download exactly like the Last.fm tag one.
    _add_seed(db)
    _set_profile(db, tag_weights={"neurofunk": 1.0, "pop": -1.0})
    cfg = dataclasses.replace(
        _active(cfg, score_floor=0.0),
        listenbrainz=dataclasses.replace(cfg.listenbrainz, enabled=True),
    )
    db.conn().execute("UPDATE tracks SET lastfm_tags = ? WHERE youtube_id = 'seed0000000'",
                      (json.dumps(["neurofunk", "pop"]),))
    db.conn().commit()

    def lb_tag(tag, c):
        return {"neurofunk": [("Phace", "Imho")], "pop": [("Popstar", "Hit")]}.get(tag, [])

    result = discover.refill_auditions(
        db, cfg, similar=lambda a, c: [], top_tracks=lambda a, c: [], tag_tracks=lambda t, c: [],
        lb_artist=lambda a, c: [], lb_tag=lb_tag, resolve=_resolve(),
    )
    vias = [r["discovered_via"] for r in db.conn().execute(
        "SELECT discovered_via FROM tracks WHERE source_kind='audition'").fetchall()]
    assert "listenbrainz:tag:neurofunk" in vias      # liked LB tag survived
    assert "listenbrainz:tag:pop" not in vias         # disliked LB tag dropped pre-download
    assert result.skipped >= 1


# ---- API ordering + why line ------------------------------------------------


def test_api_orders_auditions_by_score_with_why(db, cfg):
    _set_profile(db, tag_weights={"neurofunk": 1.0})
    _audition(db, youtube_id="lo0000000000", artist="A", subgenre="neurofunk", candidate_score=0.5)
    _audition(db, youtube_id="hi0000000000", artist="B", subgenre="neurofunk", candidate_score=4.2)
    _audition(db, youtube_id="unscored0000", artist="C", subgenre="neurofunk", candidate_score=None)
    app = create_app(cfg, worker=_NoopWorker())
    with TestClient(app) as c:
        data = c.get("/api/tracks?source_kind=audition").json()
    ids = [t["youtube_id"] for t in data["tracks"]]
    assert ids == ["hi0000000000", "lo0000000000", "unscored0000"]   # score DESC, NULL last
    top = data["tracks"][0]
    assert "neurofunk" in top["score_why"]                            # why line surfaced
    assert data["tracks"][2].get("score_why") is None                 # unscored row has no why


# ---- worker wiring ----------------------------------------------------------


def test_worker_scores_in_idle_tier(db, cfg):
    from cadence.worker import Worker
    cfg = dataclasses.replace(cfg, discovery=dataclasses.replace(cfg.discovery, enabled=True))
    _set_profile(db, tag_weights={"dnb": 1.0})
    _audition(db, youtube_id="aud00000000", subgenre="dnb", bpm=174)
    worker = Worker(db, cfg)
    assert worker._maybe_score_auditions() is True
    assert _score_of(db, "aud00000000") is not None
    assert worker._maybe_score_auditions() is False    # nothing left to score


def test_worker_scoring_off_when_discovery_disabled(db, cfg):
    from cadence.worker import Worker
    _set_profile(db, tag_weights={"dnb": 1.0})
    _audition(db, youtube_id="aud00000000", subgenre="dnb", bpm=174)
    worker = Worker(db, cfg)            # discovery disabled by default
    assert worker._maybe_score_auditions() is False
    assert _score_of(db, "aud00000000") is None


# ---- helpers shared with the discover suite's patterns ----------------------


class _NoopWorker:
    def start(self): ...
    def stop(self, timeout=10.0): ...
    def notify(self): ...


def _active(cfg, **disc_over):
    cfg = dataclasses.replace(cfg, lastfm=dataclasses.replace(cfg.lastfm, api_key="k", enabled=True))
    return dataclasses.replace(cfg, discovery=dataclasses.replace(cfg.discovery, enabled=True, **disc_over))


def _add_seed(db):
    db.conn().execute(
        "INSERT INTO tracks (youtube_id, source_url, raw_title, artist, feedback, status, "
        "source_kind, created_at, updated_at) "
        "VALUES ('seed0000000', 'https://y/seed', 'raw', 'Noisia', 2, 'ready', 'manual', "
        "'2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
    )
    db.conn().commit()


def _resolve():
    state = {"n": 0}
    def resolve(query, cfg):
        i = state["n"]
        state["n"] += 1
        return f"vid{i:08d}"
    return resolve
