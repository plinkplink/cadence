"""Offline back-test + calibration harness tests (eval.py).

Deterministic and offline: the harness always uses the deterministic taste floor (no LLM), so a
synthetic library with cleanly separable liked/disliked tags is enough to assert the whole chain —
the leave-one-out anti-leakage guard, the ranking AUC, calibration monotonicity, and the degenerate
edge cases. These are the permanent regression guards for every future scoring change.
"""

from __future__ import annotations

import dataclasses
import json

from fastapi.testclient import TestClient

from cadence import eval as backtest
from cadence.app import create_app


def _row(feedback, *, artist=None, bpm=None, lastfm_tags=None, subgenre=None, genre=None, mood=None,
         reason_tags=None):
    """A rated-track dict shaped exactly like eval._rated_rows yields (list cols are JSON strings)."""
    return {
        "feedback": feedback,
        "artist": artist,
        "bpm": bpm,
        "lastfm_tags": json.dumps(lastfm_tags) if lastfm_tags else None,
        "subgenre": subgenre,
        "genre": genre,
        "mood": mood,
        "reason_tags": json.dumps(reason_tags) if reason_tags else None,
    }


def _separable(n_each=6):
    """n_each liked (tag 'neurofunk') + n_each disliked (tag 'pop') — cleanly separable classes."""
    rows = [_row(2, artist=f"good{i}", subgenre="neurofunk") for i in range(n_each)]
    rows += [_row(-1, artist=f"bad{i}", subgenre="pop") for i in range(n_each)]
    return rows


# ---- ranking AUC ------------------------------------------------------------


def test_separable_library_scores_well_above_chance(cfg):
    # The permanent regression guard: when likes/dislikes carry clearly different tags, the LOO
    # ranking AUC must show real separation (> 0.5), not a coin flip.
    result = backtest.evaluate_rows(_separable(), cfg)
    assert result["n"] == 12
    assert result["n_pos"] == 6 and result["n_neg"] == 6
    assert result["auc"] is not None
    assert result["auc"] > 0.5          # separation exists
    assert result["auc"] == 1.0         # and here it's perfect (disjoint tags)


def test_auc_is_half_when_signal_is_pure_noise(cfg):
    # Both classes share the *same* tag → LOO gives every held-out row an identical score → the AUC
    # collapses to 0.5 (all ties). Proves the metric isn't silently biased upward.
    rows = [_row(2, subgenre="same") for _ in range(4)] + [_row(-1, subgenre="same") for _ in range(4)]
    assert backtest.evaluate_rows(rows, cfg)["auc"] == 0.5


# ---- leave-one-out leakage guard -------------------------------------------


def test_loo_excludes_held_out_row_from_profile_and_novelty(cfg):
    # Two 🔥 tracks with *disjoint* unique tags. Under honest LOO, each held-out row's own tag is
    # absent from the profile built on the other → its tag term AND novelty term are both zero, so
    # the row cannot inflate its own score. A leak would give each a positive self-score.
    rows = [_row(2, artist="a", subgenre="alpha"), _row(2, artist="b", subgenre="beta")]
    scored = backtest.score_loo(rows, cfg)
    assert [s for _, s in scored] == [0.0, 0.0]


def test_loo_profile_still_credits_shared_tags(cfg):
    # Sanity counterpart: when the held-out row's tag IS shared by the others, LOO legitimately
    # credits it (the signal is real, not self-referential) — so the guard above isn't just zeroing
    # everything.
    rows = [_row(2, subgenre="shared") for _ in range(3)]
    scored = backtest.score_loo(rows, cfg)
    assert all(s > 0 for _, s in scored)


def test_loo_tag_targeted_chip_generalizes_without_self_leak(cfg):
    # chip-vocab-v2 leakage guard. A's tag-targeted chip `tag:-beta` folds a NEGATIVE weight on the
    # `beta` token. Under honest LOO:
    #   - holding out B (subgenre `beta`): the profile is built from A, whose chip drags `beta`
    #     negative, so B scores below zero — the chip legitimately GENERALIZES across tracks (it's
    #     matchable by construction), which is the whole point.
    #   - holding out A: A is scored by its own candidate tags (`alpha`) against B's profile (`beta`),
    #     never by its own reason_tags — so its chip can't score itself. `alpha` isn't in B → 0.
    rows = [_row(1, artist="a", subgenre="alpha", reason_tags=["tag:-beta"]),
            _row(2, artist="b", subgenre="beta")]
    scored = backtest.score_loo(rows, cfg)
    assert scored[0][1] == 0.0     # A: own chip excluded, alpha absent from B's profile → no leak
    assert scored[1][1] < 0.0      # B: A's tag:-beta chip generalizes onto it


def test_loo_context_bands_exclude_held_out_bpm(cfg):
    # A held-out row's own BPM must not seed the dominant-band context that scores it. With a single
    # liked track, the LOO "others" set is empty → no bands → its harmonic term is zero.
    rows = [_row(2, subgenre="x", bpm=174)]
    _, score = backtest.score_loo(rows, cfg)[0]
    assert score == 0.0     # empty profile + empty bands + no novelty ⇒ nothing to score


def test_loo_excludes_held_out_row_from_graph_affinity(cfg):
    # Roadmap #4 leakage guard: the held-out row's own rating must not build the affinity map that
    # scores it. Noisia (a cache seed) is rated once; its neighbour "Neighbour X" is a second track.
    # Holding out Noisia leaves an "others" set with no Noisia weight, so its similar list propagates
    # *nothing* to Neighbour X — the held row can't seed its own neighbourhood.
    cfg = dataclasses.replace(cfg, discovery=dataclasses.replace(
        cfg.discovery, graph_bonus=1.0, graph_min_disliked_seeds=0))  # test the leakage guard, not the self-gate
    cache = {"noisia": ["Neighbour X"]}
    others_without_noisia = [_row(1, artist="Neighbour X", subgenre="dnb")]
    ctx_held = backtest._loo_context(others_without_noisia, cfg, cache)
    assert ctx_held.neighbor_affinity.get("neighbour x", 0.0) == 0.0   # no leak: Noisia excluded

    # Counterpart: with Noisia present in "others", its similar list legitimately lifts the neighbour.
    others_with_noisia = others_without_noisia + [_row(2, artist="Noisia", subgenre="dnb")]
    ctx_seen = backtest._loo_context(others_with_noisia, cfg, cache)
    assert ctx_seen.neighbor_affinity.get("neighbour x", 0.0) > 0.0


def test_loo_negative_seed_respects_leakage_guard(cfg):
    # The graph-affinity unlock's negative side obeys the same leakage guard: a held-out 👎 whose
    # artist no OTHER row downvotes carries no negative weight in the `others` profile, so its cached
    # similar list neither pushes candidates down nor counts toward the disliked-seed self-gate.
    cfg = dataclasses.replace(cfg, discovery=dataclasses.replace(
        cfg.discovery, graph_bonus=1.0, graph_min_disliked_seeds=0))
    cache = {"popstar": ["Clone A"]}
    # "others" with Popstar absent → Popstar has weight 0 → its neighbour gets nothing (no leak).
    others_without = [_row(1, artist="Clone A", subgenre="dnb")]
    assert backtest._loo_context(others_without, cfg, cache).neighbor_affinity.get("clone a", 0.0) == 0.0
    # With Popstar downvoted in "others", its similar list legitimately pushes the neighbour negative.
    others_with = others_without + [_row(-1, artist="Popstar", subgenre="pop")]
    assert backtest._loo_context(others_with, cfg, cache).neighbor_affinity.get("clone a", 0.0) < 0.0


def test_loo_excludes_held_out_row_own_chips(cfg):
    # Roadmap #7 leakage guard: a held-out row's OWN reason chips must not shape the profile that
    # scores it. A single 👎 pop track flagged too_poppy — holding it out leaves an empty "others"
    # set, so the too_poppy → `pop` down-weight it would earn is absent and the row scores exactly the
    # no-chip baseline. The chip only ever bites via *other* rows' ratings (see counterpart below).
    rows = [_row(-1, artist="a", subgenre="pop", lastfm_tags=["pop"], reason_tags=["too_poppy"])]
    scored = backtest.score_loo(rows, cfg)
    assert scored[0][1] == 0.0     # empty "others" profile ⇒ nothing scored (no self-leak)

    # Counterpart: with OTHER too_poppy rows in the set, the held-out pop track is legitimately
    # pushed down (a real, leak-free signal) — so the guard above isn't just zeroing everything.
    # A block of loved dnb bangers is the normalization peak, so the pop down-weight isn't pinned.
    likes = [_row(2, artist=f"b{i}", subgenre="dnb", lastfm_tags=["dnb"]) for i in range(5)]
    pop_with_chip = [_row(-1, artist=f"a{i}", subgenre="pop", lastfm_tags=["pop"],
                          reason_tags=["too_poppy"]) for i in range(3)]
    pop_plain = [_row(-1, artist=f"a{i}", subgenre="pop", lastfm_tags=["pop"]) for i in range(3)]
    with_chip = backtest.score_loo(likes + pop_with_chip, cfg)
    plain = backtest.score_loo(likes + pop_plain, cfg)
    pop_w = next(s for fb, s in with_chip if fb == -1)
    pop_p = next(s for fb, s in plain if fb == -1)
    assert pop_w < pop_p    # the chip sharpens the pop down-weight, leak-free


def test_chip_signal_holds_or_improves_auc_on_separable_set(cfg):
    # A separable set where the disliked class is pop AND flagged too_poppy. Chips on must not
    # regress the AUC vs chips off (the acceptance-gate invariant, in miniature).
    rows = [_row(2, artist=f"g{i}", subgenre="dnb", lastfm_tags=["dnb"]) for i in range(5)]
    rows += [_row(-1, artist=f"b{i}", subgenre="pop", lastfm_tags=["pop"], reason_tags=["too_poppy"])
             for i in range(5)]
    on = backtest.evaluate_rows(rows, cfg)["auc"]
    off_cfg = dataclasses.replace(cfg, discovery=dataclasses.replace(cfg.discovery, chip_weight=0.0))
    off = backtest.evaluate_rows(rows, off_cfg)["auc"]
    assert on >= off


# ---- calibration ------------------------------------------------------------


def test_calibration_deciles_are_monotone(cfg):
    cal = backtest.evaluate_rows(_separable(8), cfg)["calibration"]
    deciles = cal["deciles"]
    assert len(deciles) == 11
    assert deciles == sorted(deciles)               # non-decreasing by construction


def test_calibration_isotonic_plike_is_monotone(cfg):
    cal = backtest.evaluate_rows(_separable(8), cfg)["calibration"]
    ps = [p for _, p in cal["iso"]]
    assert ps == sorted(ps)                          # isotonic P(like) never decreases


def test_score_percentile_and_label_track_the_distribution(cfg):
    cal = backtest.evaluate_rows(_separable(8), cfg)["calibration"]
    lo, hi = cal["deciles"][0], cal["deciles"][-1]
    assert backtest.score_percentile(hi, cal) == 100.0
    assert backtest.score_percentile(lo, cal) == 0.0
    assert backtest.score_label(hi, cal) == "≈ top-decile match"
    assert backtest.score_label(lo, cal) == "≈ lower half"
    # Uncalibrated ⇒ no label (the API falls back to the raw score).
    assert backtest.score_label(1.0, {}) is None
    assert backtest.score_percentile(None, cal) is None


# ---- degenerate / empty cases ----------------------------------------------


def test_zero_ratings_returns_gracefully(cfg):
    result = backtest.evaluate_rows([], cfg)
    assert result["n"] == 0
    assert result["auc"] is None
    assert result["calibration"] == {}


def test_one_rating_has_no_auc_but_does_not_crash(cfg):
    result = backtest.evaluate_rows([_row(2, subgenre="x")], cfg)
    assert result["n"] == 1
    assert result["auc"] is None                     # no negative class to separate against
    assert result["calibration"]["deciles"]          # a trivial (flat) calibration still builds


def test_all_same_sign_has_no_auc(cfg):
    result = backtest.evaluate_rows([_row(2, subgenre="x"), _row(1, subgenre="y")], cfg)
    assert result["auc"] is None                     # positives only ⇒ nothing to rank against


# ---- persistence + API wiring ----------------------------------------------


def _insert(db, feedback, *, youtube_id, subgenre=None, artist=None, bpm=None):
    now = "2026-01-01T00:00:00+00:00"
    db.conn().execute(
        "INSERT INTO tracks (youtube_id, source_url, raw_title, artist, bpm, subgenre, "
        "feedback, status, source_kind, created_at, updated_at) "
        "VALUES (?, ?, 'raw', ?, ?, ?, ?, 'ready', 'manual', ?, ?)",
        (youtube_id, f"https://y/{youtube_id}", artist, bpm, subgenre, feedback, now, now),
    )
    db.conn().commit()


def test_recompute_and_store_persists_and_loads(db, cfg):
    for i in range(4):
        _insert(db, 2, youtube_id=f"good{i:07d}", subgenre="neurofunk")
        _insert(db, -1, youtube_id=f"bad{i:08d}", subgenre="pop")
    result = backtest.recompute_and_store(db, cfg)
    assert result["auc"] == 1.0

    loaded = backtest.load_eval(db.conn())
    assert loaded["has_eval"] is True
    assert loaded["auc"] == 1.0
    assert loaded["n"] == 8 and loaded["n_pos"] == 4 and loaded["n_neg"] == 4
    assert loaded["computed_at"]
    assert loaded["calibration"]["deciles"] == sorted(loaded["calibration"]["deciles"])


def test_empty_db_load_is_neutral(db):
    loaded = backtest.load_eval(db.conn())
    assert loaded["has_eval"] is False
    assert loaded["auc"] is None
    assert loaded["n"] == 0


def test_taste_profile_endpoint_surfaces_eval(db, cfg):
    cfg = dataclasses.replace(cfg, llm=dataclasses.replace(cfg.llm, base_url=""))  # floor only, no LLM
    for i in range(3):
        _insert(db, 2, youtube_id=f"good{i:07d}", subgenre="neurofunk")
        _insert(db, -1, youtube_id=f"bad{i:08d}", subgenre="pop")

    class _NoopWorker:
        def start(self): ...
        def stop(self, timeout=10.0): ...
        def notify(self): ...

    app = create_app(cfg, worker=_NoopWorker())
    with TestClient(app) as c:
        # A manual rebuild runs the back-test at the same seam the worker uses.
        rebuilt = c.post("/api/settings/taste-profile/rebuild").json()
        assert rebuilt["eval"]["has_eval"] is True
        assert rebuilt["eval"]["auc"] == 1.0
        got = c.get("/api/settings/taste-profile").json()
        assert got["eval"]["auc"] == 1.0 and got["eval"]["n"] == 6
