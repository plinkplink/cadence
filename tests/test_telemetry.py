"""Roadmap #6 — implicit preview telemetry (play/skip beacon, capped scoring term, metrics).

Deterministic default-suite tests (no network, no LLM): the pure classification + term math on a
`Database`, the `POST /api/tracks/{id}/play` beacon via a `TestClient` over a no-op-worker app, the
separable/capped implicit scoring term, and the play-through-rate metrics surface. Asserts the two
load-bearing invariants: a play beacon NEVER bumps `updated_at` (no device re-bake), and the implicit
term is OFF (0) at the default `implicit_bonus` and bounded by it when enabled.
"""

from __future__ import annotations

import dataclasses

import pytest
from fastapi.testclient import TestClient

from cadence import discover, telemetry
from cadence.app import create_app
from cadence.db import Database
from cadence.discover import ScoringContext, score_candidate


class _NoopWorker:
    def start(self): ...
    def stop(self, timeout=10.0): ...
    def notify(self): ...


def _insert_audition(db: Database, *, youtube_id, discovered_via="lastfm:similar:Seed",
                     duration_sec=180.0, source_kind="audition") -> int:
    conn = db.conn()
    cur = conn.execute(
        "INSERT INTO tracks (youtube_id, source_url, raw_title, status, source_kind, "
        "discovered_via, duration_sec, created_at, updated_at) "
        "VALUES (?, ?, ?, 'ready', ?, ?, ?, ?, ?)",
        (youtube_id, f"https://y/{youtube_id}", "raw", source_kind, discovered_via, duration_sec,
         "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
    )
    conn.commit()
    return cur.lastrowid


def _counts(db: Database, tid: int) -> dict:
    return dict(db.conn().execute(
        "SELECT play_count, skip_count, listen_ms, updated_at FROM tracks WHERE id = ?", (tid,)
    ).fetchone())


@pytest.fixture
def client(cfg):
    app = create_app(cfg, worker=_NoopWorker())
    with TestClient(app) as c:
        yield c


@pytest.fixture
def probe(cfg):
    return Database(cfg.paths.db_path)


# ---- pure classification (telemetry.record_play) ---------------------------


def test_record_play_ended_is_playthrough(db):
    tid = _insert_audition(db, youtube_id="v1")
    rec = telemetry.record_play(db.conn(), track_id=tid, position_ms=5000,
                                duration_ms=180000, ended=True, dwell_ms=20000)
    db.conn().commit()
    assert rec["event"] == "played"
    c = _counts(db, tid)
    assert c["play_count"] == 1 and c["skip_count"] == 0   # both written each event, not NULL
    assert c["listen_ms"] == 5000


def test_record_play_long_dwell_is_playthrough(db):
    tid = _insert_audition(db, youtube_id="v2")
    rec = telemetry.record_play(db.conn(), track_id=tid, position_ms=25000,
                                duration_ms=180000, ended=False, dwell_ms=20000)
    db.conn().commit()
    assert rec["event"] == "played"           # past the dwell threshold, even without `ended`
    assert _counts(db, tid)["play_count"] == 1


def test_record_play_short_is_skip(db):
    tid = _insert_audition(db, youtube_id="v3")
    rec = telemetry.record_play(db.conn(), track_id=tid, position_ms=12000,
                                duration_ms=180000, ended=False, dwell_ms=20000)
    db.conn().commit()
    assert rec["event"] == "skipped"
    c = _counts(db, tid)
    assert c["skip_count"] == 1 and (c["play_count"] or 0) == 0
    assert c["listen_ms"] == 12000            # a skip still contributes its dwell


def test_record_play_fraction_of_short_track_is_playthrough(db):
    tid = _insert_audition(db, youtube_id="v4", duration_sec=90.0)
    # 85s of a 90s track is < the 20s? no — it's way past; use a track shorter than the dwell window.
    rec = telemetry.record_play(db.conn(), track_id=tid, position_ms=15000,
                                duration_ms=16000, ended=False, dwell_ms=20000)
    db.conn().commit()
    assert rec["event"] == "played"           # >=90% of a 16s clip counts, below the 20s dwell


def test_record_play_accumulates_and_clamps(db):
    tid = _insert_audition(db, youtube_id="v5")
    telemetry.record_play(db.conn(), track_id=tid, position_ms=12000,
                          duration_ms=180000, ended=False, dwell_ms=20000)
    telemetry.record_play(db.conn(), track_id=tid, position_ms=12000,
                          duration_ms=180000, ended=False, dwell_ms=20000)
    # a stray position past the duration is clamped to it (never inflates listen_ms)
    telemetry.record_play(db.conn(), track_id=tid, position_ms=999999,
                          duration_ms=180000, ended=True, dwell_ms=20000)
    db.conn().commit()
    c = _counts(db, tid)
    assert c["skip_count"] == 2 and c["play_count"] == 1
    assert c["listen_ms"] == 12000 + 12000 + 180000   # third clamped to duration


def test_record_play_missing_row_is_noop(db):
    assert telemetry.record_play(db.conn(), track_id=999, position_ms=5000,
                                 duration_ms=None, ended=True, dwell_ms=20000) is None


# ---- the beacon endpoint ----------------------------------------------------


def test_play_beacon_endpoint_records_and_no_updated_at_bump(client, probe, db):
    tid = _insert_audition(db, youtube_id="e1")
    before = _counts(probe, tid)["updated_at"]
    r = client.post(f"/api/tracks/{tid}/play",
                    json={"position_ms": 8000, "duration_ms": 180000, "ended": False})
    assert r.status_code == 200 and r.json()["event"] == "skipped"
    c = _counts(probe, tid)
    assert c["skip_count"] == 1
    assert c["updated_at"] == before          # a play bakes no audio — must NOT re-bake


def test_play_beacon_endpoint_playthrough(client, probe, db):
    tid = _insert_audition(db, youtube_id="e2")
    r = client.post(f"/api/tracks/{tid}/play",
                    json={"position_ms": 5000, "duration_ms": 180000, "ended": True})
    assert r.status_code == 200 and r.json()["event"] == "played"
    assert _counts(probe, tid)["play_count"] == 1


def test_play_beacon_endpoint_missing_track_404(client):
    r = client.post("/api/tracks/424242/play", json={"position_ms": 1, "ended": True})
    assert r.status_code == 404


# ---- implicit_term math (pure, separable, capped) --------------------------


def test_implicit_term_zero_without_signal():
    assert telemetry.implicit_term(0, 0) == 0.0
    assert telemetry.implicit_term(None, None) == 0.0


def test_implicit_term_sign_and_bounds():
    plays_only = telemetry.implicit_term(5, 0)
    skips_only = telemetry.implicit_term(0, 5)
    assert plays_only > 0 and skips_only < 0
    assert plays_only == -skips_only                 # symmetric
    assert abs(plays_only) < 1.0                      # strictly inside (-1, 1) — the cap guarantee
    # confidence shrink: one event moves far less than the raw ±1
    assert abs(telemetry.implicit_term(1, 0)) < abs(telemetry.implicit_term(10, 0))


def test_implicit_term_mixed_nets_out():
    assert telemetry.implicit_term(3, 3) == 0.0       # equal plays/skips → neutral


# ---- the scoring term is separable + OFF by default ------------------------


def _ctx(implicit_bonus=0.0):
    return ScoringContext(implicit_bonus=implicit_bonus)


def test_score_candidate_implicit_off_by_default():
    # bonus 0 (the default): play/skip counts do not move the score
    base = score_candidate(tags=[], artist="X", bpm=None, ctx=_ctx(0.0))
    played = score_candidate(tags=[], artist="X", bpm=None, ctx=_ctx(0.0),
                             play_count=10, skip_count=0)
    assert base == played == 0.0


def test_score_candidate_implicit_signed_and_capped():
    ctx = _ctx(implicit_bonus=0.1)
    played = score_candidate(tags=[], artist="X", bpm=None, ctx=ctx, play_count=10, skip_count=0)
    skipped = score_candidate(tags=[], artist="X", bpm=None, ctx=ctx, play_count=0, skip_count=10)
    assert played > 0 > skipped
    # capped at the bonus: |term| < implicit_bonus (implicit_term is strictly within (-1, 1))
    assert abs(played) < 0.1 and abs(skipped) < 0.1


def test_score_auditions_applies_implicit_when_enabled(cfg, db):
    """End-to-end: a heavily-skipped enriched audition scores below an otherwise-identical one."""
    cfg = dataclasses.replace(cfg, discovery=dataclasses.replace(cfg.discovery, implicit_bonus=0.5))
    conn = db.conn()

    def _mk(yid, plays, skips):
        conn.execute(
            "INSERT INTO tracks (youtube_id, source_url, raw_title, status, source_kind, "
            "tags_cleaned, chars_done, features_done, bpm, play_count, skip_count, "
            "created_at, updated_at) "
            "VALUES (?, ?, 'raw', 'ready', 'audition', 1, 1, 1, 150, ?, ?, ?, ?)",
            (yid, f"https://y/{yid}", plays, skips, "2026-01-01T00:00:00+00:00",
             "2026-01-01T00:00:00+00:00"),
        )
    _mk("liked", 8, 0)
    _mk("skipped", 0, 8)
    conn.commit()

    n = discover.score_auditions(db, cfg)
    assert n == 2
    scores = {r["youtube_id"]: r["candidate_score"] for r in conn.execute(
        "SELECT youtube_id, candidate_score FROM tracks")}
    assert scores["liked"] > scores["skipped"]


# ---- play-through-rate metrics surface -------------------------------------


def test_play_metrics_aggregates_by_provenance(probe, db):
    a = _insert_audition(db, youtube_id="m1", discovered_via="lastfm:tag:techno")
    b = _insert_audition(db, youtube_id="m2", discovered_via="lastfm:tag:pop")
    c = _insert_audition(db, youtube_id="m3", discovered_via="listenbrainz:artist:Y")
    conn = db.conn()
    # techno: 3 played / 1 skipped ; pop: 0/2 ; LB: 1/0
    conn.execute("UPDATE tracks SET play_count = 3, skip_count = 1 WHERE id = ?", (a,))
    conn.execute("UPDATE tracks SET play_count = 0, skip_count = 2 WHERE id = ?", (b,))
    conn.execute("UPDATE tracks SET play_count = 1, skip_count = 0 WHERE id = ?", (c,))
    conn.commit()

    m = telemetry.play_metrics(probe.conn())
    assert m["total_plays"] == 4 and m["total_skips"] == 3
    assert m["play_through_rate"] == round(4 / 7, 4)
    assert m["tracks_with_signal"] == 3
    by = {s["source"]: s for s in m["by_source"]}
    assert by["lastfm:tag"]["play_through_rate"] == round(3 / 6, 4)   # grouped across techno+pop
    assert by["listenbrainz:artist"]["play_through_rate"] == 1.0


def test_play_metrics_empty(probe, db):
    m = telemetry.play_metrics(probe.conn())
    assert m == {"tracks_with_signal": 0, "total_plays": 0, "total_skips": 0,
                 "play_through_rate": None, "by_source": []}


def test_metrics_endpoint_includes_preview_block(client, probe, db):
    tid = _insert_audition(db, youtube_id="mep", discovered_via="lastfm:tag:techno")
    db.conn().execute("UPDATE tracks SET play_count = 2, skip_count = 1 WHERE id = ?", (tid,))
    db.conn().commit()
    d = client.get("/api/discover/metrics").json()
    assert "preview" in d
    assert d["preview"]["total_plays"] == 2 and d["preview"]["total_skips"] == 1
