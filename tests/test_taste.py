"""R4a taste-profile unit tests (taste.py + the worker/feedback wiring).

Deterministic and offline: the LLM seam (`librarian.summarize_taste`) is injected as a fake, so
these assert the build orchestration, the deterministic floor, the LLM-fallback discipline, and
the rating counter — never a live Ollama. The frozen design keeps scoring (R4b) testable by
storing a concrete `taste_weights_json` blob here that R4b can later assert ranking against.
"""

from __future__ import annotations

import dataclasses
import json

import pytest
from fastapi.testclient import TestClient

from cadence import taste
from cadence.app import create_app
from cadence.db import get_setting
from cadence.librarian import LLMError, TagValidationError, TasteProfile
from cadence.worker import Worker


def _rate(db, *, youtube_id, feedback, artist=None, genre=None, subgenre=None,
          mood=None, lastfm_tags=None, notes=None, reason_tags=None, feedback_at=None):
    now = "2026-01-01T00:00:00+00:00"
    db.conn().execute(
        "INSERT INTO tracks (youtube_id, source_url, raw_title, artist, feedback, feedback_at, genre, "
        "subgenre, mood, lastfm_tags, notes, reason_tags, status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ready', ?, ?)",
        (youtube_id, f"https://y/{youtube_id}", "raw", artist, feedback, feedback_at, genre,
         subgenre, mood, json.dumps(lastfm_tags) if lastfm_tags else None, notes,
         json.dumps(reason_tags) if reason_tags else None, now, now),
    )
    db.conn().commit()


def _raises(exc):
    def summarize(digest, cfg):
        raise exc
    return summarize


# ---- deterministic floor ----------------------------------------------------


def test_floor_signs_and_normalizes_weights(db, cfg):
    # Two liked DnB tracks and one disliked pop track. The LLM is "down" (raises), so the
    # deterministic floor must produce the stored profile.
    _rate(db, youtube_id="a", feedback=2, artist="Noisia", subgenre="neurofunk",
          lastfm_tags=["drum and bass"])
    _rate(db, youtube_id="b", feedback=1, artist="Noisia", subgenre="neurofunk")
    _rate(db, youtube_id="c", feedback=-1, artist="Popstar", subgenre="pop",
          lastfm_tags=["pop"])

    profile = taste.build_profile(db, cfg, summarize=_raises(LLMError("ollama down")))

    # neurofunk: 🔥(2)+👍(1)=3 is the peak → normalizes to 1.0; pop: 👎 → negative.
    assert profile.tag_weights["neurofunk"] == 1.0
    assert profile.tag_weights["pop"] < 0
    assert profile.artist_weights["noisia"] == pytest.approx(1.0)
    assert profile.artist_weights["popstar"] < 0
    assert "auto-generated" in profile.profile_md  # the templated floor prose
    # Stored to settings (the R4b scorer reads this blob).
    blob = json.loads(get_setting(db.conn(), taste.WEIGHTS_KEY))
    assert blob["tag_weights"]["neurofunk"] == 1.0


def test_llm_output_is_stored_and_sanitized(db, cfg):
    _rate(db, youtube_id="a", feedback=1, artist="X", subgenre="techno")
    fake = TasteProfile(
        profile_md="  You love driving techno.  ",
        tag_weights={"Techno": 5.0, "Ambient": -3.0, "": 0.4},  # out-of-range + empty key
        artist_weights={"Surgeon": 0.8},
    )
    profile = taste.build_profile(db, cfg, summarize=lambda digest, cfg: fake)

    assert profile.profile_md == "You love driving techno."        # stripped
    assert profile.tag_weights["techno"] == 1.0                    # clamped to 1.0, key lowercased
    assert profile.tag_weights["ambient"] == -1.0                  # clamped to -1.0
    assert "" not in profile.tag_weights                           # empty key dropped
    assert profile.artist_weights["surgeon"] == 0.8


def test_terminal_validation_failure_falls_back_to_floor(db, cfg):
    _rate(db, youtube_id="a", feedback=2, artist="X", subgenre="dnb")
    profile = taste.build_profile(db, cfg, summarize=_raises(TagValidationError("bad json")))
    assert profile.tag_weights["dnb"] == 1.0          # floor, not the (failed) LLM
    assert "auto-generated" in profile.profile_md


def test_no_ratings_yields_empty_neutral_profile(db, cfg):
    profile = taste.build_profile(db, cfg, summarize=_raises(AssertionError("LLM must not run")))
    assert profile.tag_weights == {} and profile.artist_weights == {}
    loaded = taste.load_profile(db.conn())
    assert loaded["tag_weights"] == {} and loaded["artist_weights"] == {}


def test_skips_llm_when_no_llm_configured(db, cfg):
    # A keyless/LLM-less install (base_url empty) must not even attempt the call — floor only.
    cfg = dataclasses.replace(cfg, llm=dataclasses.replace(cfg.llm, base_url=""))
    _rate(db, youtube_id="a", feedback=1, artist="X", subgenre="house")
    profile = taste.build_profile(db, cfg, summarize=_raises(AssertionError("LLM must not run")))
    assert profile.tag_weights["house"] == 1.0


def test_load_profile_defaults_on_fresh_db(db):
    loaded = taste.load_profile(db.conn())
    assert loaded["has_profile"] is False
    assert loaded["tag_weights"] == {} and loaded["ratings_since_profile"] == 0


# ---- roadmap #3: rating recency decay ---------------------------------------

from datetime import datetime, timedelta, timezone


def _iso(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()


def test_decay_weight_halflife_and_floor():
    now = datetime.now(timezone.utc)
    fresh = now.isoformat()
    # A fresh rating is undecayed; one half-life old is ~0.5; a very old one is pinned to the floor.
    assert taste._decay_weight(fresh, now, 180) == pytest.approx(1.0, abs=1e-6)
    assert taste._decay_weight(_iso(180), now, 180) == pytest.approx(0.5, abs=1e-3)
    assert taste._decay_weight(_iso(3650), now, 180) == taste._DECAY_FLOOR  # floored, never zero
    # halflife 0/None disables decay entirely (weight 1.0 regardless of age).
    assert taste._decay_weight(_iso(3650), now, 0) == 1.0
    assert taste._decay_weight(_iso(3650), now, None) == 1.0


def test_decay_weight_null_feedback_at_is_floor_not_full():
    # NULL policy: an undated rating is treated as *oldest* (floor), not given full weight.
    now = datetime.now(timezone.utc)
    assert taste._decay_weight(None, now, 180) == taste._DECAY_FLOOR
    # ...unless decay is disabled, where nothing decays.
    assert taste._decay_weight(None, now, 0) == 1.0


def test_gather_rated_orders_by_feedback_at_not_id(db):
    # Insert in id order that is the REVERSE of rating recency: the oldest-rated row gets the
    # highest id, an undated row sits in the middle. _gather_rated must return newest-*rated* first
    # (feedback_at DESC), NULLs last, regardless of id — the ordering-bug fix.
    _rate(db, youtube_id="old_rated", feedback=1, artist="Old", feedback_at=_iso(300))
    _rate(db, youtube_id="undated", feedback=1, artist="Undated", feedback_at=None)
    _rate(db, youtube_id="fresh_rated", feedback=1, artist="Fresh", feedback_at=_iso(1))
    rows = taste._gather_rated(db.conn())
    assert [r["artist"] for r in rows] == ["Fresh", "Old", "Undated"]


def test_deterministic_profile_decay_downweights_old_signal(db):
    # A fresh 🔥 on `alpha` and a very old 🔥 on `beta`. With decay on, alpha out-weighs beta; the
    # floor keeps beta well above zero (old signal survives).
    _rate(db, youtube_id="a", feedback=2, subgenre="alpha", feedback_at=_iso(1))
    _rate(db, youtube_id="b", feedback=2, subgenre="beta", feedback_at=_iso(2000))
    rows = taste._gather_rated(db.conn())
    prof = taste._deterministic_profile(rows, halflife_days=180)
    assert prof.tag_weights["alpha"] == 1.0            # freshest → the peak
    assert 0 < prof.tag_weights["beta"] < 1.0          # decayed but non-zero (floor holds)
    assert prof.tag_weights["beta"] >= taste._DECAY_FLOOR
    # With decay disabled the two equal-rating tags tie at the peak.
    flat = taste._deterministic_profile(rows, halflife_days=0)
    assert flat.tag_weights["alpha"] == 1.0 and flat.tag_weights["beta"] == 1.0


def test_all_null_feedback_at_scales_uniformly_no_regression(db):
    # NULL policy sanity: when EVERY rating is undated (the ~270 pre-column live ratings), decay
    # scales all weights by the same floor and normalization cancels it — the profile (and thus the
    # eval AUC) is identical to no-decay. This is why the backfill is a no-op today.
    _rate(db, youtube_id="a", feedback=2, subgenre="dnb", artist="Noisia", feedback_at=None)
    _rate(db, youtube_id="b", feedback=-1, subgenre="pop", artist="Popstar", feedback_at=None)
    rows = taste._gather_rated(db.conn())
    decayed = taste._deterministic_profile(rows, halflife_days=180)
    flat = taste._deterministic_profile(rows, halflife_days=0)
    assert decayed.tag_weights == flat.tag_weights
    assert decayed.artist_weights == flat.artist_weights


def test_taste_halflife_days_config_default(cfg):
    assert cfg.discovery.taste_halflife_days == 180.0


# ---- roadmap #7: reason chips as a signed taste signal ----------------------

import re
from pathlib import Path


def _row(feedback, *, artist=None, subgenre=None, genre=None, mood=None,
         lastfm_tags=None, reason_tags=None, feedback_at=None):
    """A rated-row dict shaped like `_gather_rated`/`_rated_rows` return (JSON-encoded list cols)."""
    return {
        "feedback": feedback, "feedback_at": feedback_at, "artist": artist,
        "subgenre": subgenre, "genre": genre, "mood": mood,
        "lastfm_tags": json.dumps(lastfm_tags) if lastfm_tags else None,
        "reason_tags": json.dumps(reason_tags) if reason_tags else None,
    }


def test_chip_weight_config_default(cfg):
    assert cfg.discovery.chip_weight == 1.0


def test_reason_chips_vocab_matches_js_single_source_of_truth():
    # The Python polarity map and the JS `REASON_TAGS` render list must stay in lockstep — the chip
    # vocabulary is one source of truth split across two languages. Parse the array out of app.js.
    app_js = (Path(__file__).parent.parent / "src" / "cadence" / "static" / "app.js").read_text()
    m = re.search(r"const REASON_TAGS = \[([^\]]*)\];", app_js)
    assert m, "REASON_TAGS array not found in app.js"
    js_chips = set(re.findall(r"'([^']+)'", m.group(1)))
    assert js_chips == set(taste.REASON_CHIPS), (
        f"JS vocab {js_chips} != Python REASON_CHIPS {set(taste.REASON_CHIPS)}"
    )


def test_chip_downweights_quality_token_on_thumbs_up():
    # THE interesting case: a 👍 whose only complaint is "too repetitive" still DOWN-weights the
    # `repetitive` quality token — the chip's sentiment overrides the positive rating sign.
    rows = [_row(1, subgenre="techno", reason_tags=["too_repetitive"])]
    prof = taste._deterministic_profile(rows, halflife_days=0)
    assert prof.tag_weights["techno"] == 1.0
    assert prof.tag_weights["repetitive"] == -1.0


def test_chip_rides_rating_magnitude_not_sign():
    # A 👎 flagged "too repetitive" must ALSO push `repetitive` down (the quality is disliked either
    # way). If the chip rode the rating *sign* (−1 × −1) it would perversely go positive — assert it
    # does not. Both the subgenre (signed) and the chip token land negative.
    rows = [_row(-1, subgenre="techno", reason_tags=["too_repetitive"])]
    prof = taste._deterministic_profile(rows, halflife_days=0)
    assert prof.tag_weights["techno"] < 0
    assert prof.tag_weights["repetitive"] < 0


def test_positive_chip_upweights_quality_token():
    # `great_highs` is the one +1 chip: it lifts its `highs` token even under a 👎 (genuine praise of
    # one quality within an otherwise-disliked track).
    rows = [_row(-1, subgenre="dnb", reason_tags=["great_highs"])]
    prof = taste._deterministic_profile(rows, halflife_days=0)
    assert prof.tag_weights["dnb"] < 0
    assert prof.tag_weights["highs"] > 0


def test_too_poppy_chip_sharpens_pop_downweight():
    # too_poppy is the chip with real crowd-tag teeth: `pop` is a common lastfm tag. A 👎 pop track
    # already down-weights `pop` via its tags; the chip pushes it strictly further down.
    tagged = [_row(-1, subgenre="pop", lastfm_tags=["pop"], reason_tags=["too_poppy"])]
    plain = [_row(-1, subgenre="pop", lastfm_tags=["pop"])]
    with_chip = taste._deterministic_profile(tagged, halflife_days=0, chip_weight=1.0)
    without = taste._deterministic_profile(plain, halflife_days=0, chip_weight=1.0)
    # Both normalize to the peak; compare the RAW pre-norm effect via chip_weight=0 identity instead.
    off = taste._deterministic_profile(tagged, halflife_days=0, chip_weight=0.0)
    assert off.tag_weights == without.tag_weights          # chip off ≡ no chip present
    assert with_chip.tag_weights["pop"] <= off.tag_weights["pop"]  # chip on: pop no higher (sharper)


def test_chip_weight_zero_disables_chip_term():
    rows = [_row(1, subgenre="techno", reason_tags=["too_repetitive"])]
    prof = taste._deterministic_profile(rows, halflife_days=0, chip_weight=0.0)
    assert "repetitive" not in prof.tag_weights            # chip contributed nothing
    assert prof.tag_weights["techno"] == 1.0


def test_unknown_and_empty_chips_ignored_gracefully():
    # Free-form LLM-distilled reason_tags outside the fixed vocab, plus a canonical chip with no
    # crowd-tag counterpart (not_for_running → no token), plus a degenerate empty list — none crash,
    # none leak a bogus token into the profile.
    rows = [
        _row(1, subgenre="techno", reason_tags=["not_a_real_chip", "not_for_running", "banal"]),
        _row(2, subgenre="dnb", reason_tags=[]),
        _row(-1, subgenre="pop"),  # reason_tags = None
    ]
    prof = taste._deterministic_profile(rows, halflife_days=0)
    assert "not_a_real_chip" not in prof.tag_weights
    assert "banal" not in prof.tag_weights
    assert "running" not in prof.tag_weights               # not_for_running carries no matchable token
    assert prof.tag_weights["techno"] > 0 and prof.tag_weights["dnb"] > 0


def test_chip_signal_expands_polarity_and_tokens():
    # Unit of the map itself: known chip → (token, polarity) pairs; unknown → nothing.
    assert taste._chip_signal(_row(1, reason_tags=["too_poppy"])) == [("pop", -1), ("poppy", -1)]
    assert taste._chip_signal(_row(1, reason_tags=["great_highs"])) == [("highs", 1)]
    assert taste._chip_signal(_row(1, reason_tags=["not_for_running"])) == []   # canonical, no token
    assert taste._chip_signal(_row(1, reason_tags=["nonsense"])) == []


# ---- chip-vocab-v2: split, legacy canonicalization, tag-targeted -------------


def test_wrong_energy_split_into_too_mellow_tokens():
    # The v2 split: `too_mellow` now carries the low-energy tokens the old tokenless `wrong_energy`
    # never did — a 👍 that only complained it was too mellow still down-weights chill/ambient/etc.
    assert taste._chip_signal(_row(1, reason_tags=["too_mellow"])) == [
        ("chill", -1), ("ambient", -1), ("downtempo", -1), ("calm", -1)
    ]
    assert taste._chip_signal(_row(1, reason_tags=["too_harsh"])) == [
        ("harsh", -1), ("abrasive", -1), ("noise", -1)
    ]
    rows = [_row(1, subgenre="techno", reason_tags=["too_mellow"])]
    prof = taste._deterministic_profile(rows, halflife_days=0)
    assert prof.tag_weights["chill"] < 0 and prof.tag_weights["downtempo"] < 0


def test_legacy_chip_names_resolve_to_canonical():
    # History must not go dark: the old `wrong_energy` UI chip and the LLM's invented synonyms
    # (too_calm/sleepy/…) resolve to `too_mellow`, and not_good_for_running → not_for_running.
    assert taste._resolve_chip("wrong_energy") == taste.REASON_CHIPS["too_mellow"]
    assert taste._resolve_chip("too_calm") == taste.REASON_CHIPS["too_mellow"]
    assert taste._resolve_chip("sleepy") == taste.REASON_CHIPS["too_mellow"]
    assert taste._resolve_chip("not_good_for_running") == taste.REASON_CHIPS["not_for_running"]
    # A legacy name folds real tokens now (it used to be a tokenless no-op).
    assert taste._chip_signal(_row(-1, reason_tags=["wrong_energy"]))[0] == ("chill", -1)


def test_legacy_names_not_in_ui_vocab():
    # Legacy aliases resolve at read time but must NEVER appear in the UI vocab (the JS↔Python
    # consistency check compares against REASON_CHIPS keys only).
    for legacy in (*taste._LEGACY_CHIPS, *taste._LEGACY_TOKEN_CHIPS):
        assert legacy not in taste.REASON_CHIPS


def test_legacy_no_soundtracks_folds_soundtrack_token():
    # The historical `no_soundtracks` chip (pre-tag-targeted) still down-weights the `soundtrack`
    # crowd tag it named — the go-forward form is `tag:-soundtrack`.
    assert taste._chip_signal(_row(-1, reason_tags=["no_soundtracks"])) == [("soundtrack", -1)]
    rows = [_row(-1, subgenre="pop", reason_tags=["no_soundtracks"])]
    prof = taste._deterministic_profile(rows, halflife_days=0)
    assert prof.tag_weights["soundtrack"] < 0


def test_tag_targeted_parse():
    # The ``tag:±<tag>`` grammar → (normalized token, sign); spaces preserved, casefolded.
    assert taste._parse_tag_targeted("tag:-soundtrack") == ("soundtrack", -1)
    assert taste._parse_tag_targeted("tag:+neurofunk") == ("neurofunk", 1)
    assert taste._parse_tag_targeted("tag:-Drum And Bass") == ("drum and bass", -1)
    # Not tag-targeted → None (a named chip, a bare word, malformed prefixes).
    assert taste._parse_tag_targeted("too_mellow") is None
    assert taste._parse_tag_targeted("tag:") is None
    assert taste._parse_tag_targeted("tag:soundtrack") is None   # no sign
    assert taste._parse_tag_targeted("tag:+") is None            # empty tag


def test_tag_targeted_folds_signed_weight_on_specific_token():
    # A `tag:-soundtrack` folds a NEGATIVE weight on exactly the `soundtrack` token — matchable by
    # construction against a candidate that carries `soundtrack`.
    assert taste._chip_signal(_row(-1, reason_tags=["tag:-soundtrack"])) == [("soundtrack", -1)]
    assert taste._chip_signal(_row(1, reason_tags=["tag:+neurofunk"])) == [("neurofunk", 1)]


def test_tag_targeted_sign_dominates_rating_sign():
    # #42 polarity semantics: a −tag on a LOVED (🔥) track STILL down-weights that tag; the chip sign
    # dominates the rating sign (a rating-sign multiply would perversely lift it). The targeted tag
    # isn't among the track's positive tags, so its only contribution is the negative chip.
    rows = [_row(2, subgenre="dnb", reason_tags=["tag:-soundtrack"])]
    prof = taste._deterministic_profile(rows, halflife_days=0)
    assert prof.tag_weights["dnb"] > 0            # the loved track lifts its genre
    assert prof.tag_weights["soundtrack"] < 0     # but the targeted tag is pushed down despite the 🔥


def test_tag_targeted_plus_on_disliked_track_upweights_token():
    # The mirror: a +tag on a 👎 track lifts that specific tag (praising one facet of a rejected track).
    rows = [_row(-1, subgenre="pop", reason_tags=["tag:+bassline"])]
    prof = taste._deterministic_profile(rows, halflife_days=0)
    assert prof.tag_weights["pop"] < 0
    assert prof.tag_weights["bassline"] > 0


def test_tag_targeted_respects_chip_weight_zero():
    rows = [_row(-1, subgenre="pop", reason_tags=["tag:-soundtrack"])]
    prof = taste._deterministic_profile(rows, halflife_days=0, chip_weight=0.0)
    assert "soundtrack" not in prof.tag_weights   # chip term (incl. tag-targeted) disabled


# ---- counter ----------------------------------------------------------------


def test_counter_bumps_and_build_resets(db, cfg):
    conn = db.conn()
    assert taste.ratings_since_profile(conn) == 0
    taste.bump_rating_counter(conn)
    taste.bump_rating_counter(conn)
    assert taste.ratings_since_profile(conn) == 2
    _rate(db, youtube_id="a", feedback=1, artist="X")
    taste.build_profile(db, cfg, summarize=_raises(LLMError("down")))
    assert taste.ratings_since_profile(conn) == 0   # a build consumes the accrued ratings


# ---- worker idle-tier refresh -----------------------------------------------


def _floor_cfg(cfg, **disc):
    """cfg with the LLM off (floor only — keeps the worker test offline) + discovery overrides."""
    cfg = dataclasses.replace(cfg, llm=dataclasses.replace(cfg.llm, base_url=""))
    return dataclasses.replace(cfg, discovery=dataclasses.replace(cfg.discovery, **disc))


def test_worker_refreshes_profile_at_threshold(db, cfg):
    cfg = _floor_cfg(cfg, profile_refresh_every_n=3)
    _rate(db, youtube_id="a", feedback=1, artist="X", subgenre="dnb")
    worker = Worker(db, cfg)
    conn = db.conn()

    # Below threshold: no rebuild, counter untouched.
    for _ in range(2):
        taste.bump_rating_counter(conn)
    assert worker._maybe_refresh_taste_profile() is False
    assert taste.ratings_since_profile(conn) == 2

    # At threshold: rebuild fires, profile written, counter reset.
    taste.bump_rating_counter(conn)
    assert worker._maybe_refresh_taste_profile() is True
    assert taste.ratings_since_profile(conn) == 0
    assert json.loads(get_setting(conn, taste.WEIGHTS_KEY))["tag_weights"]["dnb"] == 1.0


def test_worker_refresh_disabled_when_n_zero(db, cfg):
    cfg = _floor_cfg(cfg, profile_refresh_every_n=0)
    worker = Worker(db, cfg)
    taste.bump_rating_counter(db.conn())
    assert worker._maybe_refresh_taste_profile() is False


# ---- feedback endpoint wiring -----------------------------------------------


class _NoopWorker:
    def start(self): ...
    def stop(self, timeout=10.0): ...
    def notify(self): ...


def test_feedback_endpoint_bumps_counter_but_clear_does_not(db, cfg):
    _rate(db, youtube_id="a", feedback=None, artist="X")
    tid = db.conn().execute("SELECT id FROM tracks WHERE youtube_id='a'").fetchone()["id"]
    app = create_app(cfg, worker=_NoopWorker())
    with TestClient(app) as c:
        c.post(f"/api/tracks/{tid}/feedback", json={"feedback": 1})
        assert taste.ratings_since_profile(db.conn()) == 1
        c.post(f"/api/tracks/{tid}/feedback", json={"feedback": 2})
        assert taste.ratings_since_profile(db.conn()) == 2
        # Clearing the rating (feedback=null) is not new taste signal — must not bump.
        c.post(f"/api/tracks/{tid}/feedback", json={"feedback": None})
        assert taste.ratings_since_profile(db.conn()) == 2


def test_rebuild_endpoint_builds_and_returns_profile(db, cfg):
    cfg = dataclasses.replace(cfg, llm=dataclasses.replace(cfg.llm, base_url=""))  # floor only
    _rate(db, youtube_id="a", feedback=2, artist="X", subgenre="techno")
    app = create_app(cfg, worker=_NoopWorker())
    with TestClient(app) as c:
        resp = c.post("/api/settings/taste-profile/rebuild")
        assert resp.status_code == 200
        assert resp.json()["tag_weights"]["techno"] == 1.0
        assert resp.json()["has_profile"] is True
