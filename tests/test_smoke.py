"""Phase 1 verification gate (b) — opt-in REAL end-to-end test (Cadence.md §8).

Excluded from the default run (`-m 'not smoke'` in pyproject). Run on demand with:
    uv run pytest -m smoke
Requires network + real yt-dlp/ffmpeg. Downloads one stable public-domain track, runs the
genuine worker pipeline, and asserts a playable file lands in the library with row='ready'.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from cadence import pipeline
from cadence.enqueue import enqueue
from cadence.worker import Worker

# "Me at the zoo" — the first-ever YouTube video; short, stable, public.
SMOKE_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"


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
