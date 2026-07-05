"""Roadmap #2 — the audition outcome ledger + "is it working?" metrics.

Deterministic default-suite tests (no network, no LLM): a `TestClient` over `create_app` with a
no-op worker, audition rows inserted directly as setup, and the ledger read back via a second
`Database` handle on the same file. Asserts the two write seams and the read-side math:

  * a 👍/🔥 promotion writes a 'kept' row capturing the candidate_score *before* promotion NULLs it,
  * a 👎 writes 'rejected', a hard-delete of an unrated audition writes 'deleted',
  * neither write bumps `updated_at` (no device re-bake),
  * re-downvoting / clearing / deleting a manual track records nothing,
  * metrics math: keep-rate + counts, provenance grouping, rolling window, empty-ledger shape.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from cadence import outcomes
from cadence.app import create_app
from cadence.db import Database


class _NoopWorker:
    def start(self): ...
    def stop(self, timeout=10.0): ...
    def notify(self): ...


def _insert_audition(db: Database, *, youtube_id, artist="A", title="T",
                     discovered_via="lastfm:similar:Seed", candidate_score=None,
                     feedback=None, source_kind="audition", status="ready",
                     created_at="2026-01-01T00:00:00+00:00") -> int:
    conn = db.conn()
    cur = conn.execute(
        "INSERT INTO tracks (youtube_id, source_url, raw_title, artist, title, status, "
        "source_kind, discovered_via, candidate_score, feedback, filepath, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (youtube_id, f"https://youtu.be/{youtube_id}", "raw", artist, title, status,
         source_kind, discovered_via, candidate_score, feedback, None, created_at, created_at),
    )
    conn.commit()
    return cur.lastrowid


def _ledger(db: Database) -> list[dict]:
    return [dict(r) for r in db.conn().execute(
        "SELECT * FROM audition_outcomes ORDER BY id"
    )]


def _updated_at(db: Database, track_id: int) -> str:
    return db.conn().execute(
        "SELECT updated_at FROM tracks WHERE id = ?", (track_id,)
    ).fetchone()["updated_at"]


@pytest.fixture
def client(cfg):
    app = create_app(cfg, worker=_NoopWorker())
    with TestClient(app) as c:
        yield c


@pytest.fixture
def probe(cfg):
    """A second Database handle on the same file to read the ledger / tracks back in-test."""
    return Database(cfg.paths.db_path)


# ---- write seam: feedback endpoint -----------------------------------------


def test_promotion_records_kept_with_prenull_score(client, probe, db):
    tid = _insert_audition(db, youtube_id="v1", candidate_score=0.75,
                           discovered_via="lastfm:tag:techno")
    before = _updated_at(probe, tid)

    r = client.post(f"/api/tracks/{tid}/feedback", json={"feedback": 2})
    assert r.status_code == 200 and r.json()["promoted"] is True

    rows = _ledger(probe)
    assert len(rows) == 1
    row = rows[0]
    assert row["verdict"] == "kept"
    assert row["track_id"] == tid
    assert row["candidate_score"] == 0.75          # captured BEFORE promotion nulled it
    assert row["discovered_via"] == "lastfm:tag:techno"
    # promotion nulled the live score, but the ledger kept the snapshot
    assert probe.conn().execute(
        "SELECT candidate_score, source_kind FROM tracks WHERE id = ?", (tid,)
    ).fetchone()["candidate_score"] is None
    # no updated_at bump — a verdict must never trigger a device re-bake
    assert _updated_at(probe, tid) == before


def test_downvote_records_rejected(client, probe, db):
    tid = _insert_audition(db, youtube_id="v2", candidate_score=0.1)
    r = client.post(f"/api/tracks/{tid}/feedback", json={"feedback": -1})
    assert r.status_code == 200 and r.json()["promoted"] is False
    rows = _ledger(probe)
    assert len(rows) == 1
    assert rows[0]["verdict"] == "rejected"
    assert rows[0]["candidate_score"] == 0.1
    # still an audition (downvote keeps it off-device as negative signal, not promoted)
    assert probe.conn().execute(
        "SELECT source_kind FROM tracks WHERE id = ?", (tid,)
    ).fetchone()["source_kind"] == "audition"


def test_redownvote_and_clear_record_nothing_extra(client, probe, db):
    tid = _insert_audition(db, youtube_id="v3")
    client.post(f"/api/tracks/{tid}/feedback", json={"feedback": -1})   # -> rejected
    client.post(f"/api/tracks/{tid}/feedback", json={"feedback": -1})   # already down: no-op
    client.post(f"/api/tracks/{tid}/feedback", json={"feedback": None})  # clear: no verdict
    rows = _ledger(probe)
    assert [r["verdict"] for r in rows] == ["rejected"]


def test_downvote_then_upvote_appends_second_kept_row(client, probe, db):
    """Append-only: a rejected audition the user later 👍s writes a second 'kept' row."""
    tid = _insert_audition(db, youtube_id="v4", candidate_score=0.5)
    client.post(f"/api/tracks/{tid}/feedback", json={"feedback": -1})   # rejected (still audition)
    client.post(f"/api/tracks/{tid}/feedback", json={"feedback": 1})    # kept (promotes)
    verdicts = [r["verdict"] for r in _ledger(probe)]
    assert verdicts == ["rejected", "kept"]


def test_manual_track_rating_records_nothing(client, probe, db):
    tid = _insert_audition(db, youtube_id="v5", source_kind="manual")
    client.post(f"/api/tracks/{tid}/feedback", json={"feedback": 1})
    assert _ledger(probe) == []


# ---- write seam: hard-delete endpoint --------------------------------------


def test_delete_unrated_audition_records_deleted(client, probe, db):
    tid = _insert_audition(db, youtube_id="v6", candidate_score=0.3,
                           discovered_via="listenbrainz:artist:Seed")
    r = client.delete(f"/api/tracks/{tid}")
    assert r.status_code == 200
    rows = _ledger(probe)
    assert len(rows) == 1
    assert rows[0]["verdict"] == "deleted"
    assert rows[0]["candidate_score"] == 0.3
    assert rows[0]["discovered_via"] == "listenbrainz:artist:Seed"
    # the track row is gone but the ledger snapshot survives it
    assert probe.conn().execute(
        "SELECT COUNT(*) AS n FROM tracks WHERE id = ?", (tid,)
    ).fetchone()["n"] == 0


def test_delete_rated_audition_does_not_double_count(client, probe, db):
    tid = _insert_audition(db, youtube_id="v7", feedback=-1)   # already rejected earlier
    client.delete(f"/api/tracks/{tid}")
    assert _ledger(probe) == []   # its verdict was logged at rating time, not on delete


def test_delete_manual_track_records_nothing(client, probe, db):
    tid = _insert_audition(db, youtube_id="v8", source_kind="manual")
    client.delete(f"/api/tracks/{tid}")
    assert _ledger(probe) == []


# ---- read seam: metrics math -----------------------------------------------


def _seed_ledger(db: Database, specs):
    """specs: list of (verdict, discovered_via, candidate_score, created_at)."""
    conn = db.conn()
    for verdict, via, score, created in specs:
        conn.execute(
            "INSERT INTO audition_outcomes (track_id, artist, title, discovered_via, "
            "candidate_score, verdict, created_at) VALUES (NULL, 'a', 't', ?, ?, ?, ?)",
            (via, score, verdict, created),
        )
    conn.commit()


def test_empty_ledger_endpoint_shape(client):
    d = client.get("/api/discover/metrics").json()
    assert d["total"] == 0
    assert d["kept"] == 0 and d["rejected"] == 0 and d["deleted"] == 0
    assert d["keep_rate"] is None
    assert d["collecting_since"] is None
    assert d["by_source"] == []
    assert d["window"]["days_total"] == 0 and d["window"]["recent_total"] == 0
    assert d["score"]["terciles"] == []


def test_metrics_keeprate_and_provenance_grouping(probe, db):
    _seed_ledger(db, [
        ("kept", "lastfm:similar:X", 0.8, "2026-06-01T00:00:00+00:00"),
        ("kept", "lastfm:tag:techno", 0.6, "2026-06-02T00:00:00+00:00"),
        ("rejected", "lastfm:tag:pop", 0.1, "2026-06-03T00:00:00+00:00"),
        ("deleted", "listenbrainz:artist:Y", 0.2, "2026-06-04T00:00:00+00:00"),
    ])
    d = outcomes.metrics(probe.conn())
    assert d["total"] == 4 and d["kept"] == 2 and d["rejected"] == 1 and d["deleted"] == 1
    assert d["keep_rate"] == 0.5
    assert d["collecting_since"] == "2026-06-01T00:00:00+00:00"
    # provenance grouped to <provider>:<kind>, busiest first
    by = {s["source"]: s for s in d["by_source"]}
    assert set(by) == {"lastfm:similar", "lastfm:tag", "listenbrainz:artist"}
    assert by["lastfm:tag"]["total"] == 2 and by["lastfm:tag"]["kept"] == 1
    assert by["lastfm:tag"]["keep_rate"] == 0.5
    assert by["lastfm:similar"]["keep_rate"] == 1.0
    # score means split by verdict
    assert d["score"]["kept"]["mean"] == 0.7 and d["score"]["kept"]["n"] == 2
    assert d["score"]["rejected"]["mean"] == 0.1


def test_metrics_rolling_window(probe, db):
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=90)).isoformat()
    recent = (now - timedelta(days=2)).isoformat()
    _seed_ledger(db, [
        ("rejected", "lastfm:tag:a", 0.1, old),      # outside the 30d window
        ("rejected", "lastfm:tag:b", 0.1, old),
        ("kept", "lastfm:tag:c", 0.9, recent),       # inside the 30d window
        ("kept", "lastfm:tag:d", 0.9, recent),
    ])
    d = outcomes.metrics(probe.conn(), window_days=30, recent_n=2)
    assert d["keep_rate"] == 0.5                       # all-time 2/4
    assert d["window"]["days_total"] == 2              # only the two recent rows
    assert d["window"]["days_kept"] == 2
    assert d["window"]["days_keep_rate"] == 1.0        # trending up vs all-time
    assert d["window"]["recent_total"] == 2            # last 2 verdicts
    assert d["window"]["recent_keep_rate"] == 1.0


def test_metrics_terciles_gated_on_small_n(probe, db):
    # fewer than the tercile threshold -> no terciles (honest at small n), means still present
    _seed_ledger(db, [("kept", "lastfm:tag:a", 0.5, "2026-06-01T00:00:00+00:00")])
    d = outcomes.metrics(probe.conn())
    assert d["score"]["terciles"] == []

    # enough scored verdicts -> terciles appear, high scores keep more than low
    specs = [("kept", "lastfm:tag:a", 0.9, "2026-06-05T00:00:00+00:00") for _ in range(3)]
    specs += [("rejected", "lastfm:tag:b", 0.1, "2026-06-05T00:00:00+00:00") for _ in range(3)]
    _seed_ledger(db, specs)
    d = outcomes.metrics(probe.conn())
    assert len(d["score"]["terciles"]) == 3
    labels = [t["label"] for t in d["score"]["terciles"]]
    assert labels == ["low", "mid", "high"]
