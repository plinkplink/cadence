"""Roadmap #5 — the batch triage flow (POST /api/discover/verdict-batch).

Deterministic default-suite tests (no network, no LLM): a `TestClient` over `create_app` with a
no-op worker, audition rows inserted directly as setup, and the ledger + counter read back via a
second `Database` handle on the same file. The batch endpoint MUST reuse the single-verdict logic
paths, so these assert the shared invariants hold through the batch:

  * each verdict is applied (up/fire promote, down rejects, drop hard-deletes),
  * a mixed batch applies every item independently,
  * the ratings-since-profile counter is bumped ONCE per batch (by the count of ratings), never
    per item — the anti-storm invariant,
  * every verdict lands in the audition_outcomes ledger exactly as the single paths do, with the
    `candidate_score` snapshot captured *before* promotion NULLs it,
  * skip-and-report on a missing row / an in-flight `drop`, without sinking the rest of the batch,
  * no `updated_at` bump (no device re-bake) for a promotion via the batch.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from cadence import taste
from cadence.app import create_app
from cadence.db import Database


class _NoopWorker:
    def start(self): ...
    def stop(self, timeout=10.0): ...
    def notify(self): ...


def _insert_audition(db: Database, *, youtube_id, artist="A", title="T",
                     discovered_via="lastfm:similar:Seed", candidate_score=None,
                     feedback=None, source_kind="audition", status="ready",
                     filepath=None, created_at="2026-01-01T00:00:00+00:00") -> int:
    conn = db.conn()
    cur = conn.execute(
        "INSERT INTO tracks (youtube_id, source_url, raw_title, artist, title, status, "
        "source_kind, discovered_via, candidate_score, feedback, filepath, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (youtube_id, f"https://youtu.be/{youtube_id}", "raw", artist, title, status,
         source_kind, discovered_via, candidate_score, feedback, filepath, created_at, created_at),
    )
    conn.commit()
    return cur.lastrowid


def _ledger(db: Database) -> list[dict]:
    return [dict(r) for r in db.conn().execute(
        "SELECT * FROM audition_outcomes ORDER BY id"
    )]


def _track(db: Database, track_id: int):
    return db.conn().execute(
        "SELECT source_kind, feedback, candidate_score, updated_at FROM tracks WHERE id = ?",
        (track_id,),
    ).fetchone()


def _post_batch(client, verdicts):
    return client.post("/api/discover/verdict-batch",
                       json={"verdicts": verdicts})


@pytest.fixture
def client(cfg):
    app = create_app(cfg, worker=_NoopWorker())
    with TestClient(app) as c:
        yield c


@pytest.fixture
def probe(cfg):
    """A second Database handle on the same file to read the ledger / tracks / counter back."""
    return Database(cfg.paths.db_path)


# ---- verdict application ----------------------------------------------------


def test_batch_applies_each_verdict_kind(client, probe, db):
    up = _insert_audition(db, youtube_id="up000000000", candidate_score=0.8)
    fire = _insert_audition(db, youtube_id="fire0000000", candidate_score=0.9)
    down = _insert_audition(db, youtube_id="down0000000", candidate_score=0.1)
    drop = _insert_audition(db, youtube_id="drop0000000", candidate_score=0.2)

    r = _post_batch(client, [
        {"track_id": up, "verdict": "up"},
        {"track_id": fire, "verdict": "fire"},
        {"track_id": down, "verdict": "down"},
        {"track_id": drop, "verdict": "drop"},
    ])
    assert r.status_code == 200
    body = r.json()
    assert body["counts"] == {"applied": 4, "skipped": 0, "rated": 3}
    assert body["skipped"] == []

    # up / fire promote to manual (and null the score); down stays a rejected audition.
    assert _track(probe, up)["source_kind"] == "manual"
    assert _track(probe, fire)["source_kind"] == "manual"
    assert _track(probe, up)["candidate_score"] is None
    d = _track(probe, down)
    assert d["source_kind"] == "audition" and d["feedback"] == -1
    # drop hard-deletes the row.
    assert probe.conn().execute(
        "SELECT COUNT(*) AS n FROM tracks WHERE id = ?", (drop,)
    ).fetchone()["n"] == 0


def test_batch_writes_ledger_rows_with_prenull_scores(client, probe, db):
    up = _insert_audition(db, youtube_id="ledgerup000", candidate_score=0.75,
                          discovered_via="lastfm:tag:techno")
    down = _insert_audition(db, youtube_id="ledgerdn000", candidate_score=0.15,
                            discovered_via="lastfm:tag:pop")
    drop = _insert_audition(db, youtube_id="ledgerdr000", candidate_score=0.25,
                            discovered_via="listenbrainz:artist:Seed")

    _post_batch(client, [
        {"track_id": up, "verdict": "up"},
        {"track_id": down, "verdict": "down"},
        {"track_id": drop, "verdict": "drop"},
    ])
    rows = {r["track_id"]: r for r in _ledger(probe)}
    assert len(rows) == 3
    assert rows[up]["verdict"] == "kept" and rows[up]["candidate_score"] == 0.75
    assert rows[down]["verdict"] == "rejected" and rows[down]["candidate_score"] == 0.15
    assert rows[drop]["verdict"] == "deleted" and rows[drop]["candidate_score"] == 0.25
    # the pre-NULL snapshot survived even though the live promoted row's score is now NULL
    assert _track(probe, up)["candidate_score"] is None


def test_batch_promotion_does_not_bump_updated_at(client, probe, db):
    tid = _insert_audition(db, youtube_id="nobumpaudi0", candidate_score=0.6)
    before = _track(probe, tid)["updated_at"]
    _post_batch(client, [{"track_id": tid, "verdict": "fire"}])
    assert _track(probe, tid)["updated_at"] == before   # no device re-bake


# ---- the once-per-batch counter bump (anti-storm invariant) -----------------


def test_counter_bumped_once_by_the_rating_count(client, probe, db):
    ids = [_insert_audition(db, youtube_id=f"counter{i:04d}", candidate_score=0.5)
           for i in range(5)]
    assert taste.ratings_since_profile(probe.conn()) == 0
    # 4 ratings + 1 drop → the counter must move by exactly 4 (the drop is not a rating), in one bump.
    _post_batch(client, [
        {"track_id": ids[0], "verdict": "up"},
        {"track_id": ids[1], "verdict": "fire"},
        {"track_id": ids[2], "verdict": "down"},
        {"track_id": ids[3], "verdict": "up"},
        {"track_id": ids[4], "verdict": "drop"},
    ])
    assert taste.ratings_since_profile(probe.conn()) == 4


def test_all_drops_batch_leaves_counter_untouched(client, probe, db):
    a = _insert_audition(db, youtube_id="dropcount01")
    b = _insert_audition(db, youtube_id="dropcount02")
    _post_batch(client, [
        {"track_id": a, "verdict": "drop"},
        {"track_id": b, "verdict": "drop"},
    ])
    assert taste.ratings_since_profile(probe.conn()) == 0   # drops aren't ratings


# ---- skip-and-report --------------------------------------------------------


def test_batch_skips_missing_rows_without_sinking_the_batch(client, probe, db):
    good = _insert_audition(db, youtube_id="goodrow0000", candidate_score=0.5)
    r = _post_batch(client, [
        {"track_id": 999999, "verdict": "up"},        # missing → skip
        {"track_id": good, "verdict": "up"},          # applied
        {"track_id": 888888, "verdict": "drop"},      # missing → skip
    ])
    body = r.json()
    assert body["counts"] == {"applied": 1, "skipped": 2, "rated": 1}
    reasons = {s["track_id"]: s["reason"] for s in body["skipped"]}
    assert reasons[999999] == "not found" and reasons[888888] == "not found"
    assert _track(probe, good)["source_kind"] == "manual"   # the good one still applied


def test_batch_skips_in_flight_drop_and_reports_it(client, probe, db):
    # An in-flight status (worker may be mid-write) must be refused per-item, not 409 the whole batch.
    downloading = _insert_audition(db, youtube_id="inflight000", status="downloading")
    ready = _insert_audition(db, youtube_id="readydrop00", status="ready")
    r = _post_batch(client, [
        {"track_id": downloading, "verdict": "drop"},
        {"track_id": ready, "verdict": "drop"},
    ])
    body = r.json()
    assert body["counts"]["applied"] == 1 and body["counts"]["skipped"] == 1
    skip = body["skipped"][0]
    assert skip["track_id"] == downloading and "in flight" in skip["reason"]
    # the in-flight row survives; the ready row is gone
    assert probe.conn().execute(
        "SELECT COUNT(*) AS n FROM tracks WHERE id = ?", (downloading,)
    ).fetchone()["n"] == 1
    assert probe.conn().execute(
        "SELECT COUNT(*) AS n FROM tracks WHERE id = ?", (ready,)
    ).fetchone()["n"] == 0


def test_batch_reports_unknown_verdict(client, db):
    tid = _insert_audition(db, youtube_id="badverdict0")
    r = _post_batch(client, [{"track_id": tid, "verdict": "sideways"}])
    body = r.json()
    assert body["counts"] == {"applied": 0, "skipped": 1, "rated": 0}
    assert body["skipped"][0]["reason"] == "unknown verdict"


def test_empty_batch_is_a_noop(client, probe, db):
    r = _post_batch(client, [])
    assert r.status_code == 200
    assert r.json()["counts"] == {"applied": 0, "skipped": 0, "rated": 0}
    assert taste.ratings_since_profile(probe.conn()) == 0


# ---- parity with the single write path --------------------------------------


def test_manual_track_in_batch_is_not_promoted_and_records_nothing(client, probe, db):
    # A manual track fed to the batch (defensive) is rated but never promoted, and — not being an
    # audition — writes no ledger row, exactly like the single feedback path.
    tid = _insert_audition(db, youtube_id="manualbatch", source_kind="manual")
    _post_batch(client, [{"track_id": tid, "verdict": "up"}])
    assert _track(probe, tid)["source_kind"] == "manual"
    assert _ledger(probe) == []
    assert taste.ratings_since_profile(probe.conn()) == 1   # still a rating for the counter
