"""Unit tests for playlist monitoring (monitor.py) — the last Phase 4 leftover.

Playlist expansion is injected (a fake `expand`) exactly like test_discover injects `resolve`, so
these are deterministic and offline: they drive the real DB through the real `enqueue` path and
assert the tracks / cooldown stamps that result. Covers the archive.txt diff, idempotency
(already-archived ids never re-enqueued), the enable/disable gate, and the per-playlist cooldown.
"""

from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from cadence import monitor, pipeline
from cadence.app import create_app


# ---- helpers ----------------------------------------------------------------


def _enabled(cfg, **over):
    """cfg with [monitor].enabled = True (plus any overrides, e.g. interval_sec)."""
    return dataclasses.replace(cfg, monitor=dataclasses.replace(cfg.monitor, enabled=True, **over))


def _vid(n: int) -> str:
    """A valid 11-char YouTube video id from an int (all chars are id-legal)."""
    return f"v{n:010d}"


def _expand(mapping):
    """Fake `pipeline.expand_playlist`: playlist id -> watch URLs for `mapping[pid]` video ids."""
    def expand(url, cfg):
        pid = monitor.extract_playlist_id(url)
        return [f"https://www.youtube.com/watch?v={v}" for v in mapping.get(pid, [])]
    return expand


def _forbid(url, cfg):
    raise AssertionError(f"expand must not be called (got {url!r})")


def _write_archive(cfg, ids):
    path = cfg.download.yt_dlp_archive
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"youtube {i}\n" for i in ids), encoding="utf-8")


def _stamp(db, playlist_id, iso):
    db.conn().execute(
        "UPDATE playlists SET last_checked_at = ? WHERE id = ?", (iso, playlist_id)
    )
    db.conn().commit()


def _tracks(db, playlist_id):
    return db.conn().execute(
        "SELECT youtube_id, source_kind, playlist_id, status FROM tracks "
        "WHERE playlist_id = ? ORDER BY id",
        (playlist_id,),
    ).fetchall()


T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


# ---- URL / archive parsing --------------------------------------------------


@pytest.mark.parametrize("url,expected", [
    ("https://www.youtube.com/playlist?list=PLabc123DEF45", "PLabc123DEF45"),
    ("https://www.youtube.com/watch?v=v0000000001&list=PLxyz789", "PLxyz789"),
    ("PLbareIdWithLength", "PLbareIdWithLength"),
    ("https://www.youtube.com/watch?v=v0000000001", None),   # a single video, not a playlist
    ("", None),
])
def test_extract_playlist_id(url, expected):
    assert monitor.extract_playlist_id(url) == expected


def test_read_archive_ids_takes_last_token(cfg):
    _write_archive(cfg, ["aaaaaaaaaaa", "bbbbbbbbbbb"])
    assert monitor.read_archive_ids(cfg.download.yt_dlp_archive) == {"aaaaaaaaaaa", "bbbbbbbbbbb"}


def test_read_archive_ids_missing_file_is_empty(cfg):
    assert monitor.read_archive_ids(cfg.paths.db_path.parent / "nope.txt") == set()


# ---- CRUD -------------------------------------------------------------------


def test_add_is_idempotent_and_reenables(db):
    first = monitor.add_playlist(db, "PL1", "Bangers")
    assert first["enabled"] == 1 and first["name"] == "Bangers"
    monitor.set_enabled(db, first["id"], False)
    again = monitor.add_playlist(db, "PL1")           # re-add → re-enable, keep name
    assert again["id"] == first["id"] and again["enabled"] == 1 and again["name"] == "Bangers"
    assert len(monitor.list_playlists(db)) == 1        # no duplicate row


def test_delete_nulls_linked_tracks_then_removes(db, cfg):
    pl = monitor.add_playlist(db, "PL1")
    monitor.check_playlists(db, _enabled(cfg), expand=_expand({"PL1": [_vid(1)]}), now=T0)
    assert _tracks(db, pl["id"])                       # a linked track exists (FK set)
    assert monitor.delete_playlist(db, pl["id"]) is True
    # the track survives (playlist_id nulled so the FK didn't block the delete)
    row = db.conn().execute("SELECT playlist_id FROM tracks WHERE youtube_id = ?", (_vid(1),)).fetchone()
    assert row is not None and row["playlist_id"] is None
    assert monitor.delete_playlist(db, pl["id"]) is False   # already gone


def test_set_enabled_unknown_id(db):
    assert monitor.set_enabled(db, 999, True) is False


# ---- the diff / enqueue core ------------------------------------------------


def test_enqueues_only_the_archive_delta(db, cfg):
    pl = monitor.add_playlist(db, "PL1")
    _write_archive(cfg, [_vid(1)])                      # v1 already downloaded
    result = monitor.check_playlists(
        db, _enabled(cfg), expand=_expand({"PL1": [_vid(1), _vid(2), _vid(3)]}), now=T0,
    )
    rows = _tracks(db, pl["id"])
    assert result.checked == 1 and result.enqueued == 2 and result.skipped == 1
    assert {r["youtube_id"] for r in rows} == {_vid(2), _vid(3)}   # v1 skipped (archived)


def test_monitored_tracks_are_manual_kind_linked_to_playlist(db, cfg):
    pl = monitor.add_playlist(db, "PL1")
    monitor.check_playlists(db, _enabled(cfg), expand=_expand({"PL1": [_vid(1)]}), now=T0)
    row = _tracks(db, pl["id"])[0]
    assert row["source_kind"] == "manual" and row["playlist_id"] == pl["id"]
    assert row["status"] == "queued"                   # fresh, undrained


def test_already_archived_are_never_reenqueued(db, cfg):
    pl = monitor.add_playlist(db, "PL1")
    _write_archive(cfg, [_vid(1), _vid(2)])            # everything already present
    result = monitor.check_playlists(
        db, _enabled(cfg), expand=_expand({"PL1": [_vid(1), _vid(2)]}), now=T0,
    )
    assert result.enqueued == 0 and result.skipped == 2 and _tracks(db, pl["id"]) == []


def test_idempotent_once_downloads_land_in_archive(db, cfg):
    pl = monitor.add_playlist(db, "PL1")
    expand = _expand({"PL1": [_vid(1), _vid(2)]})
    r1 = monitor.check_playlists(db, _enabled(cfg), expand=expand, force=True)
    assert r1.enqueued == 2 and len(_tracks(db, pl["id"])) == 2
    # the two tracks downloaded → their ids join the archive; a re-check finds no new delta.
    _write_archive(cfg, [_vid(1), _vid(2)])
    r2 = monitor.check_playlists(db, _enabled(cfg), expand=expand, force=True)
    assert r2.enqueued == 0 and len(_tracks(db, pl["id"])) == 2   # no growth, no duplicates


def test_reenqueue_before_archive_is_deduped_by_enqueue(db, cfg):
    # Even if a re-check happens *before* the downloads reach the archive, enqueue's ON CONFLICT
    # keeps the row set from growing (the second idempotency backstop).
    pl = monitor.add_playlist(db, "PL1")
    expand = _expand({"PL1": [_vid(1), _vid(2)]})
    monitor.check_playlists(db, _enabled(cfg), expand=expand, force=True)
    monitor.check_playlists(db, _enabled(cfg), expand=expand, force=True)   # archive still empty
    assert len(_tracks(db, pl["id"])) == 2                                  # no duplicate rows


# ---- enable / disable gate --------------------------------------------------


def test_monitoring_disabled_is_a_noop(db, cfg):
    monitor.add_playlist(db, "PL1")
    # cfg.monitor.enabled defaults False — must not even call expand.
    result = monitor.check_playlists(db, cfg, expand=_forbid, now=T0)
    assert result.checked == 0 and result.enqueued == 0


def test_disabled_playlist_is_skipped(db, cfg):
    on = monitor.add_playlist(db, "PLon")
    off = monitor.add_playlist(db, "PLoff")
    monitor.set_enabled(db, off["id"], False)
    result = monitor.check_playlists(
        db, _enabled(cfg),
        expand=_expand({"PLon": [_vid(1)], "PLoff": [_vid(2)]}), now=T0,
    )
    assert result.checked == 1                          # only the enabled playlist
    assert _tracks(db, on["id"]) and _tracks(db, off["id"]) == []


# ---- cooldown ---------------------------------------------------------------


def test_cooldown_skips_recently_checked(db, cfg):
    cfg = _enabled(cfg, interval_sec=3600)
    pl = monitor.add_playlist(db, "PL1")
    _stamp(db, pl["id"], T0.isoformat())
    # 30 min after the last check — inside the 1 h cooldown → not due, expand must not run.
    r = monitor.check_playlists(db, cfg, expand=_forbid, now=T0 + timedelta(minutes=30))
    assert r.checked == 0 and r.enqueued == 0
    # 2 h after — cooldown elapsed → due.
    r = monitor.check_playlists(
        db, cfg, expand=_expand({"PL1": [_vid(1)]}), now=T0 + timedelta(hours=2),
    )
    assert r.checked == 1 and r.enqueued == 1


def test_check_stamps_last_checked_at(db, cfg):
    pl = monitor.add_playlist(db, "PL1")
    monitor.check_playlists(db, _enabled(cfg), expand=_expand({"PL1": [_vid(1)]}), now=T0)
    row = db.conn().execute(
        "SELECT last_checked_at FROM playlists WHERE id = ?", (pl["id"],)
    ).fetchone()
    assert row["last_checked_at"] == T0.isoformat()


def test_expand_failure_still_stamps_cooldown(db, cfg):
    # The dry-run backstop: a transient expand failure must still hold off the next attempt for a
    # full interval (stamp written before the expand) rather than re-firing every idle pass.
    pl = monitor.add_playlist(db, "PL1")

    def boom(url, cfg):
        raise pipeline.PipelineError("yt-dlp exploded")

    result = monitor.check_playlists(db, _enabled(cfg), expand=boom, now=T0)
    assert result.checked == 1 and result.enqueued == 0
    row = db.conn().execute(
        "SELECT last_checked_at FROM playlists WHERE id = ?", (pl["id"],)
    ).fetchone()
    assert row["last_checked_at"] == T0.isoformat()     # stamped despite the failure


def test_force_bypasses_cooldown_but_keeps_real_stamp(db, cfg):
    cfg = _enabled(cfg, interval_sec=3600)
    pl = monitor.add_playlist(db, "PL1")
    _stamp(db, pl["id"], T0.isoformat())                # just checked
    result = monitor.check_playlists(
        db, cfg, expand=_expand({"PL1": [_vid(1)]}), now=T0 + timedelta(minutes=1), force=True,
    )
    assert result.checked == 1 and result.enqueued == 1   # forced through the cooldown
    row = db.conn().execute(
        "SELECT last_checked_at FROM playlists WHERE id = ?", (pl["id"],)
    ).fetchone()
    # stamped with the *real* now, so the automatic cadence resumes (not a far-future poison stamp).
    assert row["last_checked_at"] == (T0 + timedelta(minutes=1)).isoformat()


# ---- API surface ------------------------------------------------------------


@pytest.fixture
def client(cfg):
    class _NoopWorker:
        def start(self): ...
        def stop(self, timeout=10.0): ...
        def notify(self): ...

    app = create_app(cfg, worker=_NoopWorker())
    with TestClient(app) as c:
        c.db = app.state.db
        yield c


def test_api_crud_roundtrip(client):
    r = client.post("/api/monitor/playlists",
                    json={"url": "https://www.youtube.com/playlist?list=PLwatch1", "name": "Set"})
    assert r.status_code == 200
    pid = r.json()["id"]
    assert r.json()["youtube_playlist_id"] == "PLwatch1"

    listed = client.get("/api/monitor/playlists").json()["playlists"]
    assert len(listed) == 1 and listed[0]["enabled"] == 1

    assert client.patch(f"/api/monitor/playlists/{pid}", json={"enabled": False}).status_code == 200
    assert client.get("/api/monitor/playlists").json()["playlists"][0]["enabled"] == 0

    assert client.delete(f"/api/monitor/playlists/{pid}").status_code == 200
    assert client.get("/api/monitor/playlists").json()["playlists"] == []


def test_api_add_rejects_bad_url(client):
    r = client.post("/api/monitor/playlists", json={"url": "not a playlist"})
    assert r.status_code == 400


def test_api_patch_delete_unknown_404(client):
    assert client.patch("/api/monitor/playlists/999", json={"enabled": True}).status_code == 404
    assert client.delete("/api/monitor/playlists/999").status_code == 404


def test_api_check_503_when_disabled(client):
    # The default cfg has monitoring disabled → the manual check button is unavailable.
    assert client.post("/api/monitor/check").status_code == 503


# ---- worker idle-pass gate --------------------------------------------------


def test_worker_gate_respects_enabled_and_throttle(db, cfg, monkeypatch):
    from cadence.worker import Worker

    calls = []

    def fake_check(d, c, **kw):
        calls.append(1)
        return monitor.MonitorResult(enqueued=1)

    monkeypatch.setattr(monitor, "check_playlists", fake_check)

    # Disabled → never calls the monitor.
    off = Worker(db, cfg)
    assert off._maybe_check_playlists() is False and calls == []

    # Enabled → runs once, then the monotonic throttle holds off the next idle pass.
    on = Worker(db, _enabled(cfg, interval_sec=10_000))
    assert on._maybe_check_playlists() is True and len(calls) == 1
    assert on._maybe_check_playlists() is False and len(calls) == 1
