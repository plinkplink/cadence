"""Phase 1 verification gate (a) — the DEFAULT suite (Cadence.md §8).

Deterministic: the yt-dlp subprocess is MOCKED (a fixture audio file stands in for the
download), while real ffprobe extracts the audio facts. Asserts a track reaches
status='ready' with correct duration_sec / audio_format / bitrate_kbps and an id-based
filepath, plus enqueue dedup and the retry→error path.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cadence import pipeline
from cadence.app import create_app
from cadence.enqueue import enqueue, extract_youtube_id
from cadence.librarian import Characterization, TagSet
from cadence.pipeline import DownloadResult, PipelineError
from cadence.worker import Worker

# Deterministic enrichment seams so the spine tests stay offline (no real Ollama/DSP) and
# focus on the download->ready transition; Phase 2 enrichment is covered by test_enrich.py.
_FAKE_ENRICH = {
    "measure_loudness": lambda path, cfg: -16.0,
    "detect_bpm": lambda path: 120.0,
    "clean_tags": lambda raw_title, cfg, channel=None, system_prompt=None: TagSet(artist="A", title="T"),
    "write_tags": lambda path, tags: None,
    "characterize": lambda raw_title, cfg, **kw: Characterization(),
}

RICK = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
RICK_ID = "dQw4w9WgXcQ"


# ---- url parsing -------------------------------------------------------------

@pytest.mark.parametrize("url,expected", [
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=RDxyz", "dQw4w9WgXcQ"),
    ("https://youtu.be/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
    ("https://music.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
    ("https://www.youtube.com/shorts/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
    ("dQw4w9WgXcQ", "dQw4w9WgXcQ"),
    ("https://example.com/not-a-video", None),
])
def test_extract_youtube_id(url, expected):
    assert extract_youtube_id(url) == expected


# ---- enqueue dedup -----------------------------------------------------------

def test_enqueue_is_idempotent(db):
    first = enqueue(db, RICK)
    second = enqueue(db, RICK + "&list=RDsomething")  # same video id, different URL
    assert first["id"] == second["id"]
    assert first["status"] == "queued"
    count = db.conn().execute("SELECT COUNT(*) AS n FROM tracks").fetchone()["n"]
    assert count == 1


# ---- the gate: queued -> ready ----------------------------------------------

def _fake_download(fixture_audio: Path):
    """Mock for the yt-dlp subprocess: drop the fixture as {youtube_id}.opus + fake title."""
    def _download(youtube_id, url, dest_dir, cfg):
        dest = Path(dest_dir) / f"{youtube_id}.opus"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(fixture_audio, dest)
        return DownloadResult(path=dest, raw_title="Rick Astley - Never Gonna Give You Up")
    return _download


def test_worker_drives_track_to_ready(db, cfg, fixture_audio):
    worker = Worker(db, cfg, download=_fake_download(fixture_audio),
                    probe=pipeline.probe, sleep=lambda _s: None, **_FAKE_ENRICH)

    result = enqueue(db, RICK)
    assert worker.process_one() is True   # download -> ready (the spine transition)

    # The worker then enriches the ready track and settles; the download facts below are
    # unaffected by enrichment.
    for _ in range(5):
        if not worker.process_one():
            break
    else:
        raise AssertionError("worker did not settle")

    row = db.conn().execute("SELECT * FROM tracks WHERE id = ?", (result["id"],)).fetchone()
    assert row["status"] == "ready"
    assert row["attempts"] == 0
    assert row["error_msg"] is None
    assert row["raw_title"] == "Rick Astley - Never Gonna Give You Up"
    assert row["audio_format"] == "opus"
    assert row["audio_codec"] == "opus"
    assert row["bitrate_kbps"] > 0
    assert row["duration_sec"] == pytest.approx(1.5, abs=0.2)
    # id-based filepath on disk (pretty names are a Phase 4 sync-time concern)
    assert row["filepath"].endswith(f"{RICK_ID}.opus")
    assert Path(row["filepath"]).exists()


# ---- audio_format derives from codec, not the container extension -----------

def test_probe_format_from_codec(tmp_path, fixture_audio):
    """A .webm container holding opus must record 'opus', not 'webm' (§6 vocabulary)."""
    webm = tmp_path / "vid.webm"
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error",
                    "-i", str(fixture_audio), "-c:a", "copy", str(webm)], check=True)
    facts = pipeline.probe(webm)
    assert facts.audio_format == "opus"
    assert facts.audio_codec == "opus"

    m4a = tmp_path / "vid.m4a"
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error",
                    "-i", str(fixture_audio), "-c:a", "aac", "-b:a", "128k", str(m4a)], check=True)
    facts = pipeline.probe(m4a)
    assert facts.audio_format == "m4a"
    assert facts.audio_codec == "aac"


# ---- the gate: retry then error ---------------------------------------------

def test_worker_retries_then_errors(db, cfg):
    def _always_fails(youtube_id, url, dest_dir, cfg):
        raise PipelineError("simulated yt-dlp 403")

    worker = Worker(db, cfg, download=_always_fails,
                    probe=pipeline.probe, sleep=lambda _s: None)
    result = enqueue(db, RICK)
    assert worker.process_one() is True

    row = db.conn().execute("SELECT * FROM tracks WHERE id = ?", (result["id"],)).fetchone()
    assert row["status"] == "error"
    assert row["attempts"] == cfg.worker.max_attempts
    assert "simulated yt-dlp 403" in row["error_msg"]
    # worker survived and the queue is drained
    assert worker.process_one() is False


# ---- the API surface ---------------------------------------------------------

class _NoopWorker:
    """Stand-in so the app's lifespan doesn't start a real downloading thread."""
    def start(self): ...
    def stop(self, timeout=10.0): ...
    def notify(self): ...


def test_enqueue_endpoint_and_health(cfg):
    app = create_app(cfg, worker=_NoopWorker())
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}

        ok = client.post("/enqueue", json={"url": RICK})
        assert ok.status_code == 200
        body = ok.json()
        assert body["youtube_id"] == RICK_ID
        assert body["status"] == "queued"

        # idempotent at the API layer too
        again = client.post("/enqueue", json={"url": RICK})
        assert again.json()["id"] == body["id"]

        bad = client.post("/enqueue", json={"url": "https://example.com/nope"})
        assert bad.status_code == 400


def test_init_migrates_pre_channel_db(tmp_path):
    """An existing DB created before later columns gains them on init() (idempotent ALTERs),
    without disturbing existing rows — the frozen-spine forward-migration path. Covers both the
    Phase 2 `channel` column and the R1 recommendation-engine columns added in one pass."""
    import sqlite3

    from cadence.db import Database

    db_path = tmp_path / "old.db"
    # A pre-`channel` tracks table with one row already in it.
    con = sqlite3.connect(db_path)
    con.execute(
        "CREATE TABLE tracks (id INTEGER PRIMARY KEY AUTOINCREMENT, youtube_id TEXT NOT NULL "
        "UNIQUE, source_url TEXT NOT NULL, raw_title TEXT NOT NULL, artist TEXT, "
        "status TEXT NOT NULL DEFAULT 'ready', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    con.execute("INSERT INTO tracks (youtube_id, source_url, raw_title, created_at, updated_at) "
                "VALUES ('oldvid12345','u','t','x','x')")
    con.commit()
    con.close()

    db = Database(db_path)
    db.init()                                   # should ALTER in `channel` + the R1 columns
    cols = {r["name"] for r in db.conn().execute("PRAGMA table_info(tracks)")}
    assert {"channel", "feedback", "reason_tags", "notes", "source_kind", "play_count"} <= cols
    row = db.conn().execute(
        "SELECT channel, feedback, source_kind, play_count FROM tracks "
        "WHERE youtube_id='oldvid12345'").fetchone()
    assert row["channel"] is None and row["feedback"] is None   # existing row preserved, NULL
    assert row["source_kind"] == "manual"        # NOT NULL DEFAULT backfilled on the existing row
    assert row["play_count"] == 0

    db.init()                                   # idempotent — second run must not raise
