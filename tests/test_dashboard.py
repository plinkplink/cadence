"""Phase 4 verification gate (a) — DEFAULT suite for the dashboard (Cadence.md §8 P4).

Deterministic: a TestClient over `create_app` with a no-op worker (no real downloads), rows
inserted directly as test setup (not the production enqueue path), and the one subprocess seam
— the `sudo systemctl` of "Sync now" — monkeypatched (never actually shelled out). Asserts:
  - queue summary counts per status (zero-filled known keys),
  - the library list endpoint filters by status / BPM band / search text,
  - track detail backs the trim UI (and 404s an unknown id),
  - the BPM-band playlist builder selects in-band ready tracks and fills to target,
  - saved playlists round-trip (membership frozen as JSON),
  - the librarian prompt persists and the worker threads the edited prompt into cleanup,
  - "Sync now" invokes exactly the scoped systemctl command.
"""

from __future__ import annotations

import subprocess

import pytest
from fastapi.testclient import TestClient

from cadence import app as app_module
from cadence import playlist
from cadence.app import create_app
from cadence.db import Database, get_setting, set_setting
from cadence.librarian import TagSet, _SYSTEM, clean_tags
from cadence.worker import LIBRARIAN_PROMPT_KEY, Worker


class _NoopWorker:
    def start(self): ...
    def stop(self, timeout=10.0): ...
    def notify(self): ...


def _insert(db: Database, *, youtube_id, status="ready", artist="Artist", title="Title",
            raw_title="raw", bpm=None, loudness_lufs=None, duration_sec=100.0,
            audio_format="opus", created_at="2026-01-01", trim_start_sec=None,
            trim_end_sec=None, tags_cleaned=1, filepath="/lib/x.opus", channel=None,
            **extra) -> int:
    cols = dict(
        youtube_id=youtube_id, source_url=f"https://youtu.be/{youtube_id}", raw_title=raw_title,
        artist=artist, title=title, channel=channel, status=status, bpm=bpm,
        loudness_lufs=loudness_lufs, duration_sec=duration_sec, audio_format=audio_format,
        tags_cleaned=tags_cleaned, filepath=filepath, trim_start_sec=trim_start_sec,
        trim_end_sec=trim_end_sec, created_at=created_at, updated_at=created_at, **extra,
    )
    placeholders = ", ".join("?" for _ in cols)
    conn = db.conn()
    cur = conn.execute(
        f"INSERT INTO tracks ({', '.join(cols)}) VALUES ({placeholders})",
        tuple(cols.values()),
    )
    conn.commit()
    return cur.lastrowid


@pytest.fixture
def client(cfg):
    app = create_app(cfg, worker=_NoopWorker())
    with TestClient(app) as c:
        c.db = app.state.db
        yield c


# ---- queue summary -----------------------------------------------------------


def test_queue_summary_counts(client):
    _insert(client.db, youtube_id="readya11111", status="ready")
    _insert(client.db, youtube_id="readyb22222", status="ready")
    _insert(client.db, youtube_id="erroredc333", status="error")
    _insert(client.db, youtube_id="queuedd4444", status="queued")

    data = client.get("/api/stats/queue-summary").json()
    assert data["counts"]["ready"] == 2
    assert data["counts"]["error"] == 1
    assert data["counts"]["queued"] == 1
    assert data["counts"]["duplicate"] == 0   # zero-filled known key
    assert data["total"] == 4


# ---- library list + filters --------------------------------------------------


def test_tracks_list_and_filters(client):
    _insert(client.db, youtube_id="aaaaaaaaaaa", artist="Daft Punk", title="Aerodynamic", bpm=123)
    _insert(client.db, youtube_id="bbbbbbbbbbb", artist="Ratatat", title="Wildcat", bpm=170)
    _insert(client.db, youtube_id="ccccccccccc", artist="Ratatat", title="Loud", status="error", bpm=171)

    all_tracks = client.get("/api/tracks").json()
    assert all_tracks["total"] == 3

    ready = client.get("/api/tracks", params={"status": "ready"}).json()
    assert {t["youtube_id"] for t in ready["tracks"]} == {"aaaaaaaaaaa", "bbbbbbbbbbb"}

    band = client.get("/api/tracks", params={"bpm_min": 165, "bpm_max": 175}).json()
    assert {t["youtube_id"] for t in band["tracks"]} == {"bbbbbbbbbbb", "ccccccccccc"}

    search = client.get("/api/tracks", params={"q": "aero"}).json()
    assert [t["youtube_id"] for t in search["tracks"]] == ["aaaaaaaaaaa"]


def test_track_detail_and_404(client):
    tid = _insert(client.db, youtube_id="detailxxxxx", duration_sec=200.0,
                  trim_start_sec=5.0, trim_end_sec=180.0)
    detail = client.get(f"/api/tracks/{tid}").json()
    assert detail["duration_sec"] == 200.0
    assert detail["trim_start_sec"] == 5.0
    assert detail["trim_end_sec"] == 180.0

    assert client.get("/api/tracks/999999").status_code == 404


# ---- BPM-band playlist builder -----------------------------------------------


def test_build_band_playlist_selection(db):
    # In-band ready tracks fill to target; out-of-band and non-ready excluded.
    _insert(db, youtube_id="inband1aaaa", bpm=168, duration_sec=600.0)   # 10 min
    _insert(db, youtube_id="inband2bbbb", bpm=172, duration_sec=600.0)   # 10 min
    _insert(db, youtube_id="inband3cccc", bpm=170, duration_sec=600.0)   # 10 min (overflow)
    _insert(db, youtube_id="toofastdddd", bpm=200, duration_sec=600.0)   # out of band
    _insert(db, youtube_id="notreadyeee", bpm=170, duration_sec=600.0, status="queued")

    tracks, total = playlist.build_band_playlist(db, 165, 175, 15 * 60)  # target 15 min
    ids = {t["youtube_id"] for t in tracks}
    assert "toofastdddd" not in ids and "notreadyeee" not in ids
    assert total >= 15 * 60                 # filled past the target
    assert len(tracks) == 2                  # two 10-min tracks cross 15 min


def test_playlist_preview_endpoint_honors_trim(client):
    # Played length uses the trim window: a 600s track trimmed to [0,300] counts as 5 min.
    _insert(client.db, youtube_id="trimmedaaaa", bpm=170, duration_sec=600.0,
            trim_start_sec=0.0, trim_end_sec=300.0)
    data = client.get("/api/playlist/preview",
                      params={"bpm_min": 165, "bpm_max": 175, "target_minutes": 40}).json()
    assert data["count"] == 1
    assert data["total_seconds"] == pytest.approx(300.0)
    assert data["band"] == [165.0, 175.0]


# ---- saved playlists round-trip ----------------------------------------------


def test_save_list_delete_playlist(client):
    resp = client.post("/api/playlists", json={
        "name": "Tempo 170", "bpm_min": 165, "bpm_max": 175, "target_min": 40,
        "youtube_ids": ["vid1aaaaaaa", "vid2bbbbbbb"],
    })
    assert resp.status_code == 200
    pid = resp.json()["id"]

    listed = client.get("/api/playlists").json()["playlists"]
    assert len(listed) == 1
    assert listed[0]["name"] == "Tempo 170"
    assert listed[0]["youtube_ids"] == ["vid1aaaaaaa", "vid2bbbbbbb"]
    assert listed[0]["count"] == 2

    assert client.delete(f"/api/playlists/{pid}").status_code == 200
    assert client.get("/api/playlists").json()["playlists"] == []
    assert client.delete(f"/api/playlists/{pid}").status_code == 404


def test_save_playlist_rejects_empty(client):
    assert client.post("/api/playlists", json={
        "name": "x", "bpm_min": 1, "bpm_max": 2, "target_min": 1, "youtube_ids": [],
    }).status_code == 400
    assert client.post("/api/playlists", json={
        "name": "  ", "bpm_min": 1, "bpm_max": 2, "target_min": 1, "youtube_ids": ["a"],
    }).status_code == 400


# ---- librarian system prompt -------------------------------------------------


def test_librarian_prompt_get_default_then_set(client, cfg):
    got = client.get("/api/settings/librarian-prompt").json()
    assert got["is_default"] is True
    assert got["prompt"] == _SYSTEM

    client.put("/api/settings/librarian-prompt", json={"prompt": "Be terse."})
    got = client.get("/api/settings/librarian-prompt").json()
    assert got["is_default"] is False
    assert got["prompt"] == "Be terse."

    # persisted to the DB, not just in memory: a fresh Database on the same path sees it
    reopened = Database(cfg.paths.db_path)
    assert get_setting(reopened.conn(), LIBRARIAN_PROMPT_KEY) == "Be terse."


def test_librarian_prompt_rejects_empty(client):
    assert client.put("/api/settings/librarian-prompt", json={"prompt": "  "}).status_code == 400


def test_worker_threads_edited_prompt_into_cleanup(db, cfg):
    # A ready track that only needs tag cleanup (everything else marked done), so _enrich runs
    # exactly the librarian branch and we can capture the system_prompt it passes through.
    seen = {}

    def _spy(raw_title, cfg, channel=None, system_prompt=None):
        seen["prompt"] = system_prompt
        return TagSet(artist="A", title="B")

    _insert(db, youtube_id="cleanmeaaaa", status="ready", tags_cleaned=0, raw_title="raw t",
            loudness_done=1, bpm=120.0, art_done=1, fingerprint="k", duration_sec=10.0,
            trim_start_sec=0.0, trim_end_sec=10.0)
    set_setting(db.conn(), LIBRARIAN_PROMPT_KEY, "CUSTOM PROMPT")

    worker = Worker(db, cfg, clean_tags=_spy, write_tags=lambda *a, **k: None,
                    sleep=lambda _s: None)
    assert worker.process_one() is True
    assert seen["prompt"] == "CUSTOM PROMPT"


def test_clean_tags_uses_system_prompt_override(cfg):
    captured = {}

    def _chat(messages, cfg):
        captured["system"] = messages[0]["content"]
        return TagSet(artist="A", title="B").model_dump_json()

    clean_tags("raw", cfg, chat=_chat)                                  # default
    assert captured["system"] == _SYSTEM
    clean_tags("raw", cfg, chat=_chat, system_prompt="OVERRIDE")        # override
    assert captured["system"] == "OVERRIDE"


# ---- "Sync now" --------------------------------------------------------------


def test_sync_now_invokes_systemctl(client, monkeypatch):
    calls = []

    def _fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(app_module.subprocess, "run", _fake_run)
    resp = client.post("/api/sync-now")
    assert resp.status_code == 200
    assert resp.json() == {"status": "started"}
    assert calls == [["sudo", "systemctl", "start", "--no-block", "cadence-sync.service"]]


def test_sync_now_reports_failure(client, monkeypatch):
    def _boom(cmd, **kw):
        raise subprocess.CalledProcessError(1, cmd, stderr="not allowed")

    monkeypatch.setattr(app_module.subprocess, "run", _boom)
    resp = client.post("/api/sync-now")
    assert resp.status_code == 502
    assert "not allowed" in resp.json()["detail"]
