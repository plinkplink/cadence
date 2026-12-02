"""Roadmap #8 acoustic taste vector — nearest-centroid content term (discover.py + eval.py + worker).

Deterministic and offline: the pure model (`build_acoustic_model` / `AcousticModel.signed_term`),
its normalization guards, the scorer wiring, the worker idle-pass done-flag, and the eval tag-poor
subset gate are all asserted on synthetic float vectors — no librosa needed. One fast real-DSP test
runs the actual extractor on a synthesized WAV in the default gate (mirrors the BPM sanity test).
"""

from __future__ import annotations

import dataclasses
import json

from cadence import discover, pipeline
from cadence import eval as backtest
from cadence.discover import build_acoustic_model, score_candidate


def _rows(liked, disliked, feedback_liked=2):
    """Rated-row dicts shaped like the DB yields (`audio_features` a JSON string, or None)."""
    out = [{"feedback": feedback_liked, "audio_features": json.dumps(v)} for v in liked]
    out += [{"feedback": -1, "audio_features": json.dumps(v)} for v in disliked]
    return out


def _ctx(model, *, acoustic_bonus=1.0):
    return discover.ScoringContext(acoustic=model, acoustic_bonus=acoustic_bonus)


# ---- the pure model ---------------------------------------------------------


def test_model_needs_min_coverage_on_both_sides():
    # A two-sided centroid needs real coverage; below _ACOUSTIC_MIN_PER_SIDE either side → None (inert).
    assert build_acoustic_model(_rows([[1, 0]], [[0, 1], [0, 1], [0, 1]])) is None   # 1 liked
    assert build_acoustic_model(_rows([[1, 0]] * 3, [[0, 1], [0, 1]])) is None        # 2 disliked
    assert build_acoustic_model(_rows([[1, 0]] * 3, [[0, 1]] * 3)) is not None        # 3 + 3 → built


def test_model_skips_malformed_and_mismatched_vectors():
    # A None/short/wrong-length vector is skipped, not fatal — the model builds from the valid rest.
    rows = _rows([[1, 0], [1, 0], [1, 0], [1, 0]], [[0, 1], [0, 1], [0, 1]])
    rows.append({"feedback": 2, "audio_features": None})            # no vector
    rows.append({"feedback": 2, "audio_features": json.dumps([9])})  # wrong dim → skipped
    model = build_acoustic_model(rows)
    assert model is not None and len(model.means) == 2


def test_signed_term_separates_liked_from_disliked():
    # Clearly separated classes: a candidate near the liked cluster scores positive, near the
    # disliked cluster negative, and one equidistant is ~0.
    model = build_acoustic_model(_rows(
        [[10, 0, 5], [11, 0, 5], [9, 0, 5], [10, 1, 5]],
        [[0, 10, 5], [0, 11, 5], [0, 9, 5], [1, 10, 5]],
    ))
    assert model.signed_term([10, 0, 5]) > 0.1     # looks liked
    assert model.signed_term([0, 10, 5]) < -0.1    # looks disliked


def test_standardization_stops_one_family_swamping_the_cosine():
    # dim0 is huge-magnitude but IDENTICALLY distributed across both classes (pure noise); dim1 is
    # small-magnitude but perfectly class-separating. A raw cosine would be dictated by dim0 and see
    # no separation — per-dimension standardization rescues the small but real signal in dim1.
    liked = [[100, 1.0], [102, 1.1], [98, 0.9], [101, 1.05]]
    disliked = [[101, -1.0], [99, -1.1], [103, -0.9], [100, -1.05]]
    model = build_acoustic_model(_rows(liked, disliked))
    assert model.signed_term([100, 1.0]) > model.signed_term([100, -1.0])   # dim1 separates them


def test_signed_term_is_zero_without_vector_or_on_dim_mismatch():
    model = build_acoustic_model(_rows([[1, 0]] * 3, [[0, 1]] * 3))
    assert model.signed_term(None) == 0.0          # un-featurized candidate
    assert model.signed_term([]) == 0.0
    assert model.signed_term([1, 0, 0]) == 0.0     # wrong dimensionality → no signal, no crash


def test_centroid_dimensions_are_clamped():
    # A disliked class that clusters HARD on one standardized axis can't produce an unbounded
    # centroid coordinate — each dim is clipped to ±_ACOUSTIC_CENTROID_CLIP (the axis-domination guard).
    model = build_acoustic_model(_rows([[1, 0]] * 3, [[0, 1]] * 5))
    clip = discover._ACOUSTIC_CENTROID_CLIP
    assert all(abs(c) <= clip + 1e-9 for c in model.liked_centroid + model.disliked_centroid)


# ---- score_candidate wiring -------------------------------------------------


def test_acoustic_term_signed_and_scaled_by_bonus():
    model = build_acoustic_model(_rows(
        [[10, 0, 5], [11, 0, 5], [9, 0, 5]], [[0, 10, 5], [0, 11, 5], [0, 9, 5]]))
    liked_like = [10, 0, 5]
    at_bonus_1 = score_candidate(tags=[], artist=None, bpm=None, ctx=_ctx(model, acoustic_bonus=1.0),
                                 features=liked_like)
    at_bonus_2 = score_candidate(tags=[], artist=None, bpm=None, ctx=_ctx(model, acoustic_bonus=2.0),
                                 features=liked_like)
    assert at_bonus_1 > 0
    assert abs(at_bonus_2 - 2 * at_bonus_1) < 1e-9      # linear in acoustic_bonus


def test_acoustic_term_off_at_bonus_zero_and_without_model():
    model = build_acoustic_model(_rows([[1, 0]] * 3, [[0, 1]] * 3))
    assert score_candidate(tags=[], artist=None, bpm=None, ctx=_ctx(model, acoustic_bonus=0.0),
                           features=[1, 0]) == 0.0
    # No model in context (insufficient coverage) → term contributes nothing even at bonus > 0.
    assert score_candidate(tags=[], artist=None, bpm=None, ctx=_ctx(None, acoustic_bonus=2.0),
                           features=[1, 0]) == 0.0


def test_load_acoustic_model_reads_db(db):
    for i in range(3):
        db.conn().execute(
            "INSERT INTO tracks (youtube_id, source_url, raw_title, feedback, audio_features, "
            "status, source_kind, created_at, updated_at) VALUES (?, ?, 'raw', ?, ?, 'ready', "
            "'manual', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')",
            (f"lk{i:09d}", f"https://y/lk{i}", 2, json.dumps([10.0 + i, 0.0, 5.0])),
        )
        db.conn().execute(
            "INSERT INTO tracks (youtube_id, source_url, raw_title, feedback, audio_features, "
            "status, source_kind, created_at, updated_at) VALUES (?, ?, 'raw', ?, ?, 'ready', "
            "'manual', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')",
            (f"dk{i:09d}", f"https://y/dk{i}", -1, json.dumps([0.0, 10.0 + i, 5.0])),
        )
    db.conn().commit()
    model = discover.load_acoustic_model(db.conn())
    assert model is not None
    assert model.signed_term([10, 0, 5]) > model.signed_term([0, 10, 5])


# ---- eval: LOO leakage guard + tag-poor subset gate -------------------------


def _eval_row(feedback, vec, *, lastfm_tags=None, subgenre=None):
    """A rated row shaped like eval._rated_rows yields (audio_features a JSON string)."""
    return {
        "feedback": feedback, "artist": None, "bpm": None,
        "lastfm_tags": json.dumps(lastfm_tags) if lastfm_tags else None,
        "subgenre": subgenre, "genre": None, "mood": None, "reason_tags": None,
        "audio_features": json.dumps(vec),
    }


def _acoustic_cfg(cfg, bonus=1.0):
    return dataclasses.replace(cfg, discovery=dataclasses.replace(cfg.discovery, acoustic_bonus=bonus))


def test_loo_context_builds_acoustic_model_from_others_only(cfg):
    # The fold's model must be identical to one built from `others` alone — the held-out row's vector
    # enters neither the centroids nor the standardization basis (the roadmap #8 leakage discipline).
    others = _rows([[10, 0, 5], [11, 0, 5], [9, 0, 5]], [[0, 10, 5], [0, 11, 5], [0, 9, 5]])
    others_rows = [_eval_row(r["feedback"], json.loads(r["audio_features"])) for r in others]
    ctx = backtest._loo_context(others_rows, _acoustic_cfg(cfg))
    reference = build_acoustic_model(others_rows)
    assert ctx.acoustic.means == reference.means
    assert ctx.acoustic.liked_centroid == reference.liked_centroid
    assert ctx.acoustic.disliked_centroid == reference.disliked_centroid


def test_acoustic_term_lifts_tag_poor_auc_where_tags_are_absent(cfg):
    # The money gate, in miniature: a set with NO crowd tags and NO subgenre — separable ONLY by the
    # acoustic vector. With the term on, the tag-poor-subset AUC shows real separation; with it off
    # every row scores 0 and the AUC collapses to chance. This is exactly the signal the orchestrator
    # reads to decide whether to unlock acoustic_bonus on the live DB.
    rows = [_eval_row(2, [10 + i, 0, 5]) for i in range(4)]        # liked cluster, tag-poor
    rows += [_eval_row(-1, [0, 10 + i, 5]) for i in range(4)]      # disliked cluster, tag-poor

    on = backtest.evaluate_rows(rows, _acoustic_cfg(cfg, bonus=1.0))
    off = backtest.evaluate_rows(rows, _acoustic_cfg(cfg, bonus=0.0))

    assert on["n_tag_poor"] == 8                     # every row is tag-poor (no lastfm_tags)
    assert on["n_tag_poor_pos"] == 4 and on["n_tag_poor_neg"] == 4
    assert on["auc_tag_poor"] > 0.5                  # the acoustic term separates them
    assert off["auc_tag_poor"] == 0.5                # off → nothing to score → pure ties


def test_tag_poor_subset_counts_only_thin_tag_rows(cfg):
    # A row with real crowd tags is NOT tag-poor; the subset AUC/counts cover only the thin-tag rows.
    rows = [_eval_row(2, [10 + i, 0, 5], subgenre="dnb") for i in range(3)]          # tag-poor
    rows += [_eval_row(-1, [0, 10 + i, 5], subgenre="pop") for i in range(3)]        # tag-poor
    rows += [_eval_row(2, [10, 0, 5], lastfm_tags=["dnb", "neurofunk"])]             # tag-RICH
    result = backtest.evaluate_rows(rows, _acoustic_cfg(cfg))
    assert result["n"] == 7
    assert result["n_tag_poor"] == 6                 # the 2-tag row is excluded from the subset


def test_recompute_and_store_persists_tag_poor_auc(db, cfg):
    for i in range(4):
        db.conn().execute(
            "INSERT INTO tracks (youtube_id, source_url, raw_title, feedback, audio_features, "
            "subgenre, status, source_kind, created_at, updated_at) VALUES (?, ?, 'raw', ?, ?, ?, "
            "'ready', 'manual', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')",
            (f"g{i:010d}", f"https://y/g{i}", 2, json.dumps([10.0 + i, 0.0, 5.0]), "dnb"),
        )
        db.conn().execute(
            "INSERT INTO tracks (youtube_id, source_url, raw_title, feedback, audio_features, "
            "subgenre, status, source_kind, created_at, updated_at) VALUES (?, ?, 'raw', ?, ?, ?, "
            "'ready', 'manual', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')",
            (f"b{i:010d}", f"https://y/b{i}", -1, json.dumps([0.0, 10.0 + i, 5.0]), "pop"),
        )
    db.conn().commit()
    result = backtest.recompute_and_store(db, _acoustic_cfg(cfg))
    assert "auc_tag_poor" in result and result["n_tag_poor"] == 8
    loaded = backtest.load_eval(db.conn())
    assert loaded["n_tag_poor"] == 8
    assert loaded["auc_tag_poor"] == result["auc_tag_poor"]


# ---- explain line -----------------------------------------------------------


def test_explain_adds_acoustic_line_by_sign():
    profile = {"tag_weights": {}, "artist_weights": {}}
    assert "sounds like your likes" in discover.explain(
        tags=[], artist=None, profile=profile, acoustic=0.4)
    assert "⚠ sounds like disliked tracks" in discover.explain(
        tags=[], artist=None, profile=profile, acoustic=-0.4)
    # A near-zero term is too faint to be an honest reason — no line (unchanged behaviour).
    assert "sounds like" not in discover.explain(tags=[], artist=None, profile=profile, acoustic=0.01)
    assert "sounds like" not in discover.explain(tags=[], artist=None, profile=profile)


# ---- API why-line wiring ----------------------------------------------------


def test_api_why_line_names_acoustic_match_when_enabled(cfg, db):
    # With acoustic_bonus > 0, a cold audition (no tags, unrated artist) whose vector sits near the
    # liked cluster gets the human "sounds like your likes" reason — the crate-digger payoff.
    from fastapi.testclient import TestClient

    from cadence.app import create_app

    cfg = _acoustic_cfg(cfg, bonus=1.0)
    # Rated, featurized library forming the centroids (manual, so they're not in the audition list).
    for i in range(3):
        db.conn().execute(
            "INSERT INTO tracks (youtube_id, source_url, raw_title, feedback, audio_features, status, "
            "source_kind, created_at, updated_at) VALUES (?, ?, 'raw', ?, ?, 'ready', 'manual', "
            "'2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')",
            (f"lk{i:09d}", f"https://y/lk{i}", 2, json.dumps([10.0 + i, 0.0, 5.0])),
        )
        db.conn().execute(
            "INSERT INTO tracks (youtube_id, source_url, raw_title, feedback, audio_features, status, "
            "source_kind, created_at, updated_at) VALUES (?, ?, 'raw', ?, ?, 'ready', 'manual', "
            "'2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')",
            (f"dk{i:09d}", f"https://y/dk{i}", -1, json.dumps([0.0, 10.0 + i, 5.0])),
        )
    # A scored audition with a liked-like vector but no tags/artist signal.
    db.conn().execute(
        "INSERT INTO tracks (youtube_id, source_url, raw_title, audio_features, candidate_score, "
        "status, source_kind, created_at, updated_at) VALUES ('cold0000000', 'https://y/cold', "
        "'raw', ?, 2.0, 'ready', 'audition', '2026-01-01T00:00:00+00:00', "
        "'2026-01-01T00:00:00+00:00')",
        (json.dumps([10.0, 0.0, 5.0]),),
    )
    db.conn().commit()

    class _NoopWorker:
        def start(self): ...
        def stop(self, timeout=10.0): ...
        def notify(self): ...

    app = create_app(cfg, worker=_NoopWorker())
    with TestClient(app) as c:
        data = c.get("/api/tracks?source_kind=audition").json()
    why = next(t["score_why"] for t in data["tracks"] if t["youtube_id"] == "cold0000000")
    assert "sounds like your likes" in why


# ---- worker idle pass -------------------------------------------------------


def test_worker_extracts_features_and_sets_done_flag(db, cfg):
    from cadence.worker import Worker

    fake_vec = [float(i) for i in range(pipeline._FEATURE_DIM)]
    calls = []

    def fake_extract(path):
        calls.append(path)
        return fake_vec

    # A ready track with every OTHER enrichment already done, so only the features branch runs.
    db.conn().execute(
        "INSERT INTO tracks (youtube_id, source_url, raw_title, filepath, artist, title, "
        "duration_sec, loudness_done, bpm, tags_cleaned, art_done, fingerprint, trim_start_sec, "
        "trim_end_sec, preview_start_sec, chars_done, lastfm_done, features_done, status, "
        "source_kind, created_at, updated_at) VALUES ('yt00000000a', 'https://y/a', 'raw', "
        "'/tmp/a.opus', 'A', 'T', 180, 1, 120, 1, 1, 'fp', 0.0, 180.0, 0.0, 1, 1, 0, 'ready', "
        "'audition', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
    )
    db.conn().commit()

    worker = Worker(db, cfg, extract_features=fake_extract)
    row = dict(worker._claim_enrichable())
    assert worker._enrich(row) is True
    assert calls == ["/tmp/a.opus"]
    stored = db.conn().execute(
        "SELECT audio_features, features_done FROM tracks WHERE youtube_id = 'yt00000000a'"
    ).fetchone()
    assert stored["features_done"] == 1
    assert json.loads(stored["audio_features"]) == fake_vec
    # Once done, the track is no longer claimed for the features pass.
    assert worker._claim_enrichable() is None


def test_worker_feature_failure_leaves_flag_unset_for_retry(db, cfg):
    from cadence.pipeline import PipelineError
    from cadence.worker import Worker

    def boom(path):
        raise PipelineError("decode blew up")

    db.conn().execute(
        "INSERT INTO tracks (youtube_id, source_url, raw_title, filepath, artist, title, "
        "duration_sec, loudness_done, bpm, tags_cleaned, art_done, fingerprint, trim_start_sec, "
        "trim_end_sec, preview_start_sec, chars_done, lastfm_done, features_done, status, "
        "source_kind, created_at, updated_at) VALUES ('yt00000000b', 'https://y/b', 'raw', "
        "'/tmp/b.opus', 'A', 'T', 180, 1, 120, 1, 1, 'fp', 0.0, 180.0, 0.0, 1, 1, 0, 'ready', "
        "'audition', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
    )
    db.conn().commit()
    worker = Worker(db, cfg, extract_features=boom)
    row = dict(worker._claim_enrichable())
    # Best-effort: the failure is isolated (no crash), the flag stays 0 so a later pass retries.
    assert worker._enrich(row) is False
    stored = db.conn().execute(
        "SELECT audio_features, features_done FROM tracks WHERE youtube_id = 'yt00000000b'"
    ).fetchone()
    assert stored["features_done"] == 0 and stored["audio_features"] is None


# ---- real-DSP extraction sanity (default gate, fast) ------------------------


def test_extract_audio_features_on_synthesized_wav(tmp_path):
    import numpy as np
    import soundfile as sf

    sr, dur = 22050, 3
    t = np.linspace(0, dur, int(sr * dur), endpoint=False)
    # A tone plus a little noise → a well-defined, decodable signal for every feature family.
    y = (0.4 * np.sin(2 * np.pi * 220 * t) + 0.05 * np.random.default_rng(0).standard_normal(t.size))
    wav = tmp_path / "tone.wav"
    sf.write(str(wav), y.astype("float32"), sr)

    vec = pipeline.extract_audio_features(wav)
    assert len(vec) == pipeline._FEATURE_DIM
    assert all(isinstance(x, float) for x in vec)
    import math
    assert all(math.isfinite(x) for x in vec)
