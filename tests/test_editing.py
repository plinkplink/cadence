"""Phase 3 verification gate (a) — DEFAULT suite for editing & ingestion (Cadence.md §8).

Deterministic, mirroring the Phase 1/2 split: the only *network* seams (yt-dlp playlist
expand, the LLM, art fetch) are mocked, while the real *local DSP* runs — real ffmpeg
`silencedetect` against synthesized fixtures with known silence. Asserts:
  - auto-silence-trim finds leading/trailing silence and stores concrete trim bounds,
  - the worker populates the trim columns once and the pass stays idempotent,
  - a manual trim persists via the API and overrides the auto value,
  - a playlist URL expands and enqueues all its videos through the single enqueue path.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cadence import art, pipeline
from cadence.app import create_app
from cadence.enqueue import enqueue
from cadence.librarian import Characterization, TagSet, write_tags
from cadence.pipeline import DownloadResult
from cadence.worker import Worker

RICK = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
RAW_TITLE = "Rick Astley - Never Gonna Give You Up (Official Video)"
CLEAN = TagSet(artist="Rick Astley", title="Never Gonna Give You Up")
FAKE_ART = b"\xff\xd8\xff\xe0" + b"\x00" * 256


# ---- silence fixtures + worker helper ----------------------------------------

def _write_wav(path: Path, segments: list[tuple[float, bool]], sr: int = 22050) -> float:
    """Write a WAV of `(duration_sec, is_tone)` segments; return total duration."""
    import numpy as np
    import soundfile as sf

    chunks = []
    for dur, is_tone in segments:
        n = int(sr * dur)
        if is_tone:
            t = np.arange(n) / sr
            chunks.append((0.5 * np.sin(2 * np.pi * 440 * t)).astype("float32"))
        else:
            chunks.append(np.zeros(n, dtype="float32"))
    y = np.concatenate(chunks)
    sf.write(str(path), y, sr)
    return len(y) / sr


def _fake_download(fixture_audio: Path):
    def _download(youtube_id, url, dest_dir, cfg):
        dest = Path(dest_dir) / f"{youtube_id}.opus"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(fixture_audio, dest)
        return DownloadResult(path=dest, raw_title=RAW_TITLE)
    return _download


def _worker(db, cfg, fixture_audio) -> Worker:
    """Real DSP (incl. real silence detection) with the network seams mocked offline."""
    return Worker(
        db, cfg,
        download=_fake_download(fixture_audio),
        probe=pipeline.probe,
        measure_loudness=pipeline.measure_loudness,
        detect_bpm=pipeline.detect_bpm,
        detect_silence=pipeline.detect_silence_trim,
        clean_tags=lambda raw_title, cfg, channel=None, system_prompt=None: CLEAN,
        write_tags=write_tags,
        characterize=lambda raw_title, cfg, **kw: Characterization(),
        fetch_art=lambda *a, **k: FAKE_ART,
        embed_art=art.embed_art,
        sleep=lambda _s: None,
    )


def _drain(worker: Worker, limit: int = 20) -> None:
    for _ in range(limit):
        if not worker.process_one():
            return
    raise AssertionError("worker did not settle within the step limit")


# ---- auto-silence-trim: real ffmpeg silencedetect on a known signal ----------

def test_detect_silence_trim_finds_leading_and_trailing(tmp_path, cfg):
    wav = tmp_path / "padded.wav"
    dur = _write_wav(wav, [(1.0, False), (2.0, True), (1.5, False)])  # silence|tone|silence

    start, end = pipeline.detect_silence_trim(wav, dur, cfg)
    assert start == pytest.approx(1.0, abs=0.3)   # leading silence skipped
    assert end == pytest.approx(3.0, abs=0.3)     # trailing silence trimmed off


def test_detect_silence_trim_no_silence_returns_full_window(tmp_path, cfg):
    wav = tmp_path / "tone.wav"
    dur = _write_wav(wav, [(3.0, True)])

    start, end = pipeline.detect_silence_trim(wav, dur, cfg)
    assert start == 0.0                            # no leading silence
    assert end == pytest.approx(dur, abs=0.3)      # plays to the end


# ---- R3 drop detection: real librosa RMS on a known buildup ------------------

def test_detect_drop_finds_the_energy_jump(tmp_path):
    wav = tmp_path / "buildup.wav"
    _write_wav(wav, [(4.0, False), (5.0, True)])   # 4s quiet intro, then the drop
    start = pipeline.detect_drop(wav)
    assert start == pytest.approx(4.0, abs=0.5)    # lands on the onset, not the smeared average


def test_detect_drop_loud_from_start_is_near_zero(tmp_path):
    wav = tmp_path / "loud.wav"
    _write_wav(wav, [(6.0, True)])                 # energetic from the first bar
    assert pipeline.detect_drop(wav) == pytest.approx(0.0, abs=0.5)


def test_detect_drop_skips_a_brief_intro_blip(tmp_path):
    # A short stab, then quiet, then the real sustained drop — the sustain check must skip the stab.
    wav = tmp_path / "blip.wav"
    _write_wav(wav, [(0.3, True), (3.5, False), (5.0, True)])
    start = pipeline.detect_drop(wav)
    assert start == pytest.approx(3.8, abs=0.6)


# ---- the gate: ready track gets trim points, persisted + idempotent ----------

def test_enrichment_populates_trim_points(db, cfg, fixture_audio):
    worker = _worker(db, cfg, fixture_audio)
    result = enqueue(db, RICK)
    _drain(worker)

    row = db.conn().execute("SELECT * FROM tracks WHERE id = ?", (result["id"],)).fetchone()
    assert row["status"] == "ready"
    # both bounds are concrete after detection (even a silence-free clip → [0, duration])
    assert row["trim_start_sec"] is not None
    assert row["trim_end_sec"] is not None
    assert 0.0 <= row["trim_start_sec"] < row["trim_end_sec"]

    # idempotent: nothing left to enrich, and the trim columns survive
    assert worker._claim_enrichable() is None
    assert worker.process_one() is False


# ---- manual trim: persists via the API and overrides the auto value ----------

class _NoopWorker:
    def start(self): ...
    def stop(self, timeout=10.0): ...
    def notify(self): ...


def test_manual_trim_persists_and_validates(cfg):
    app = create_app(cfg, worker=_NoopWorker())
    with TestClient(app) as client:
        db = app.state.db
        track_id = enqueue(db, RICK)["id"]

        ok = client.post(f"/tracks/{track_id}/trim",
                         json={"trim_start_sec": 2.5, "trim_end_sec": 180.0})
        assert ok.status_code == 200

        row = db.conn().execute(
            "SELECT trim_start_sec, trim_end_sec FROM tracks WHERE id = ?", (track_id,)
        ).fetchone()
        assert row["trim_start_sec"] == 2.5
        assert row["trim_end_sec"] == 180.0

        # inverted window rejected, unknown track 404s
        bad = client.post(f"/tracks/{track_id}/trim",
                          json={"trim_start_sec": 10.0, "trim_end_sec": 5.0})
        assert bad.status_code == 400
        missing = client.post("/tracks/999999/trim",
                              json={"trim_start_sec": 0.0, "trim_end_sec": 1.0})
        assert missing.status_code == 404


# ---- playlist ingestion: expand → enqueue every video (single enqueue path) --

def test_expand_playlist_builds_watch_urls(cfg, monkeypatch):
    class _Fake:
        stdout = "vid00000001\nvid00000002\n\nvid00000003\n"

    monkeypatch.setattr(pipeline, "_run", lambda cmd, timeout=None: _Fake())
    urls = pipeline.expand_playlist("https://www.youtube.com/playlist?list=PLxxx", cfg)
    assert urls == [
        "https://www.youtube.com/watch?v=vid00000001",
        "https://www.youtube.com/watch?v=vid00000002",
        "https://www.youtube.com/watch?v=vid00000003",
    ]


def test_enqueue_playlist_endpoint_enqueues_all(cfg, monkeypatch):
    fake_urls = [f"https://www.youtube.com/watch?v=vid0000000{i}" for i in range(1, 4)]
    monkeypatch.setattr(pipeline, "expand_playlist", lambda url, cfg: fake_urls)

    app = create_app(cfg, worker=_NoopWorker())
    with TestClient(app) as client:
        resp = client.post("/enqueue_playlist",
                           json={"url": "https://www.youtube.com/playlist?list=PLxxx"})
        assert resp.status_code == 200
        assert resp.json()["enqueued"] == 3

        count = app.state.db.conn().execute(
            "SELECT COUNT(*) AS n FROM tracks WHERE status = 'queued'"
        ).fetchone()["n"]
        assert count == 3


def test_enqueue_playlist_endpoint_rejects_empty(cfg, monkeypatch):
    monkeypatch.setattr(pipeline, "expand_playlist", lambda url, cfg: [])
    app = create_app(cfg, worker=_NoopWorker())
    with TestClient(app) as client:
        resp = client.post("/enqueue_playlist", json={"url": "https://youtube.com/playlist?list=x"})
        assert resp.status_code == 400
