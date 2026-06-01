"""Phase 1 verification gate (b) — opt-in REAL end-to-end test (Cadence.md §8).

Excluded from the default run (`-m 'not smoke'` in pyproject). Run on demand with:
    uv run pytest -m smoke
Requires network + real yt-dlp/ffmpeg. Downloads one stable public-domain track, runs the
genuine worker pipeline, and asserts a playable file lands in the library with row='ready'.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from cadence import pipeline
from cadence.config import load_config
from cadence.enqueue import enqueue
from cadence.worker import Worker

# "Me at the zoo" — the first-ever YouTube video; short, stable, public. Used for the
# pure-download gate (it is not music, so it can't exercise the librarian).
SMOKE_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"

# A stable, well-known *music* track for the enrichment gate — the librarian needs a real
# artist/title to extract (a non-music clip legitimately yields a null artist).
MUSIC_SMOKE_URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


@pytest.mark.smoke
def test_real_download_to_ready(db, cfg):
    worker = Worker(db, cfg, download=pipeline.download, probe=pipeline.probe)
    result = enqueue(db, SMOKE_URL)
    assert worker.process_one() is True

    row = db.conn().execute("SELECT * FROM tracks WHERE id = ?", (result["id"],)).fetchone()
    assert row["status"] == "ready", f"error_msg={row['error_msg']}"
    assert row["duration_sec"] and row["duration_sec"] > 0
    assert row["bitrate_kbps"] and row["bitrate_kbps"] > 0
    assert row["audio_format"] in ("opus", "m4a", "mp3")
    assert Path(row["filepath"]).exists()


@pytest.mark.smoke
def test_real_enrichment_end_to_end(db, cfg):
    """Phase 2 gate (b): real download + real loudness/BPM + real Ollama tag cleanup.

    Additionally needs the configured Ollama endpoint ([llm] in config.toml) reachable.
    Uses the *real* [llm] settings (the conftest `cfg` points llm at localhost) while
    keeping the throwaway tmp paths for db/library.
    """
    cfg = replace(cfg, llm=load_config().llm)
    worker = Worker(db, cfg)  # all-real seams
    result = enqueue(db, MUSIC_SMOKE_URL)
    for _ in range(20):
        if not worker.process_one():
            break

    row = db.conn().execute("SELECT * FROM tracks WHERE id = ?", (result["id"],)).fetchone()
    assert row["status"] == "ready", f"error_msg={row['error_msg']}"
    assert row["loudness_done"] == 1 and isinstance(row["loudness_lufs"], float)
    assert row["bpm"] and row["bpm"] > 0
    assert row["tags_cleaned"] == 1 and row["artist"] and row["title"]
    # deferred-feature additions: real cover (MB/CAA or YouTube thumbnail) + dedup key
    assert row["art_done"] == 1
    assert row["fingerprint"]
