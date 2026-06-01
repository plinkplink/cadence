"""Phase 2 verification gate (a) — DEFAULT suite for enrichment (Cadence.md §8).

Deterministic, mirroring the Phase 1 split: the only *network* dependency (the LLM call to
Ollama) is mocked, while the real *local DSP* runs — real ffmpeg loudness measurement, real
librosa BPM, real mutagen tag-embedding — against the committed fixture. Asserts a ready
track gets its loudness/BPM/cleaned-tags columns + flags populated, the tags land in the
file, the pass is idempotent, and one processor failing doesn't block the others.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import mutagen
import pytest

from cadence import pipeline
from cadence.enqueue import enqueue
from cadence.librarian import LLMError, TagSet, clean_tags, write_tags
from cadence.pipeline import DownloadResult
from cadence.worker import Worker

RICK = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
RAW_TITLE = "Rick Astley - Never Gonna Give You Up (Official Video)"
CLEAN = TagSet(artist="Rick Astley", title="Never Gonna Give You Up",
               album="Whenever You Need Somebody", year=1987)


# ---- test helpers ------------------------------------------------------------

def _fake_download(fixture_audio: Path):
    """Stand in for yt-dlp: drop the fixture as {youtube_id}.opus with a raw, dirty title."""
    def _download(youtube_id, url, dest_dir, cfg):
        dest = Path(dest_dir) / f"{youtube_id}.opus"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(fixture_audio, dest)
        return DownloadResult(path=dest, raw_title=RAW_TITLE)
    return _download


def _fake_clean_tags(raw_title, cfg):
    return CLEAN


def _worker(db, cfg, fixture_audio, *, clean_tags_fn=_fake_clean_tags) -> Worker:
    """A worker with real DSP seams but a mocked (offline) LLM librarian."""
    return Worker(
        db, cfg,
        download=_fake_download(fixture_audio),
        probe=pipeline.probe,
        measure_loudness=pipeline.measure_loudness,
        detect_bpm=pipeline.detect_bpm,
        clean_tags=clean_tags_fn,
        write_tags=write_tags,
        sleep=lambda _s: None,
    )


def _drain(worker: Worker, limit: int = 20) -> None:
    """Run process_one until it settles (returns False)."""
    for _ in range(limit):
        if not worker.process_one():
            return
    raise AssertionError("worker did not settle within the step limit")


# ---- the gate: ready -> fully enriched --------------------------------------

def test_enrichment_drives_ready_track_to_fully_enriched(db, cfg, fixture_audio):
    worker = _worker(db, cfg, fixture_audio)
    result = enqueue(db, RICK)
    _drain(worker)

    row = db.conn().execute("SELECT * FROM tracks WHERE id = ?", (result["id"],)).fetchone()
    assert row["status"] == "ready"
    # loudness measured (gain baked in at Phase 4 export, not here)
    assert isinstance(row["loudness_lufs"], float)
    assert row["loudness_done"] == 1
    # BPM populated (real librosa on the fixture)
    assert row["bpm"] is not None and row["bpm"] > 0
    # tags cleaned + persisted to columns
    assert row["artist"] == "Rick Astley"
    assert row["title"] == "Never Gonna Give You Up"
    assert row["album"] == "Whenever You Need Somebody"
    assert row["year"] == 1987
    assert row["tags_cleaned"] == 1

    # ...and embedded in the file on disk
    audio = mutagen.File(row["filepath"], easy=True)
    assert audio["artist"] == ["Rick Astley"]
    assert audio["title"] == ["Never Gonna Give You Up"]
    assert audio["date"] == ["1987"]


def test_enrichment_is_idempotent(db, cfg, fixture_audio):
    worker = _worker(db, cfg, fixture_audio)
    enqueue(db, RICK)
    _drain(worker)
    # nothing left to enrich, nothing left to do
    assert worker._claim_enrichable() is None
    assert worker.process_one() is False


# ---- fault isolation: a failing processor doesn't block the others ----------

def test_enrichment_fault_isolation(db, cfg, fixture_audio):
    def _boom(raw_title, cfg):
        raise LLMError("ollama unreachable")

    worker = _worker(db, cfg, fixture_audio, clean_tags_fn=_boom)
    result = enqueue(db, RICK)

    assert worker.process_one() is True   # download -> ready
    assert worker.process_one() is True   # enrich: loudness + bpm flip (progress), tags fail

    row = db.conn().execute("SELECT * FROM tracks WHERE id = ?", (result["id"],)).fetchone()
    assert row["status"] == "ready"       # still playable; enrichment is non-fatal
    assert row["loudness_done"] == 1
    assert row["bpm"] is not None and row["bpm"] > 0
    assert row["tags_cleaned"] == 0
    assert "tags" in (row["error_msg"] or "")

    # only tags remain pending; it fails again -> no progress -> worker settles
    assert worker.process_one() is False


# ---- LLM librarian: structured-output validate-and-retry (never regex) ------

def test_clean_tags_retries_then_succeeds(cfg):
    replies = iter([
        "here you go: not actually json",                                  # unparseable
        '{"artist":"Daft Punk","title":"Around the World","album":null,"year":null}',
    ])

    def chat(messages, cfg):
        return next(replies)

    tags = clean_tags("Daft Punk - Around the World", cfg, chat=chat, retries=2)
    assert tags.artist == "Daft Punk"
    assert tags.title == "Around the World"
    assert tags.album is None and tags.year is None


def test_clean_tags_retries_on_schema_violation(cfg):
    replies = iter([
        '{"artist":"A"}',                              # valid JSON, missing required `title`
        '{"artist":"A","title":"T","album":null,"year":null}',
    ])

    def chat(messages, cfg):
        return next(replies)

    tags = clean_tags("raw", cfg, chat=chat, retries=2)
    assert tags.title == "T"


def test_clean_tags_raises_after_exhausting_retries(cfg):
    def chat(messages, cfg):
        return "never valid"

    with pytest.raises(LLMError):
        clean_tags("raw", cfg, chat=chat, retries=2)


# ---- tag embedding dispatches on container (opus / m4a / mp3) ---------------

def test_write_tags_across_containers(tmp_path, fixture_audio):
    tags = TagSet(artist="A", title="T", album="Alb", year=2001)

    opus = tmp_path / "x.opus"
    shutil.copy(fixture_audio, opus)
    write_tags(opus, tags)
    a = mutagen.File(str(opus), easy=True)
    assert a["artist"] == ["A"] and a["title"] == ["T"]
    assert a["album"] == ["Alb"] and a["date"] == ["2001"]

    m4a = tmp_path / "x.m4a"
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error",
                    "-i", str(fixture_audio), "-c:a", "aac", "-b:a", "128k", str(m4a)], check=True)
    write_tags(m4a, tags)
    a = mutagen.File(str(m4a), easy=True)
    assert a["artist"] == ["A"] and a["title"] == ["T"]

    mp3 = tmp_path / "x.mp3"
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error",
                    "-i", str(fixture_audio), "-c:a", "libmp3lame", str(mp3)], check=True)
    write_tags(mp3, tags)
    a = mutagen.File(str(mp3), easy=True)
    assert a["artist"] == ["A"] and a["title"] == ["T"]


# ---- real-DSP BPM sanity on a synthesized known-tempo signal ----------------

def test_detect_bpm_on_known_click_train(tmp_path):
    import numpy as np
    import soundfile as sf

    sr, bpm, dur = 22050, 120, 12
    y = np.zeros(int(sr * dur), dtype="float32")
    step = int(sr * 60 / bpm)
    click = np.hanning(220).astype("float32")
    for i in range(0, len(y) - len(click), step):
        y[i:i + len(click)] += click
    wav = tmp_path / "clicks.wav"
    sf.write(str(wav), y, sr)

    detected = pipeline.detect_bpm(wav)
    # tempo estimators land on a metrical multiple; accept the 120 family.
    assert detected > 0
    assert any(abs(detected - t) < 8 for t in (60, 120, 240))
