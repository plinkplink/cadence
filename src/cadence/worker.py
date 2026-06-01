"""The single background worker thread — serial queue drain (§8 Phase 1, §11).

The API only writes `queued` rows; this thread is the *only* writer of status transitions
and derived fields. yt-dlp/ffprobe run here as blocking subprocesses, never on the event
loop. Serial drain = zero contention to reason about (GPU/network are the bottleneck).

Status machine per track:
    queued -> downloading -> downloaded -> processing -> ready
On transient failure: increment `attempts`, exponential backoff, retry; only after
`[worker].max_attempts` set status='error' with captured stderr in `error_msg`. The worker
never crashes on a track failure.

Phase 2 adds a second drain tier: once the queue is empty, the worker enriches `ready`
tracks (loudness measure, BPM, LLM tag cleanup), keyed off the §6 flags/values so it's
idempotent and self-healing. `ready` stays the terminal status — enrichment fills nullable
columns without a new state. Downloads are prioritized over enrichment.

Pipeline seams (`download`/`probe`/`measure_loudness`/`detect_bpm`/`clean_tags`/
`write_tags`) and `sleep` are injected so the gate test can substitute deterministic fakes.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from typing import Callable

from . import librarian, pipeline
from .config import Config
from .db import Database
from .librarian import TagSet
from .pipeline import AudioFacts, DownloadResult, PipelineError

log = logging.getLogger("cadence.worker")

_POLL_INTERVAL_S = 5.0  # fallback wakeup if a notify() is ever missed


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Worker:
    def __init__(
        self,
        db: Database,
        cfg: Config,
        *,
        download: Callable[..., DownloadResult] = pipeline.download,
        probe: Callable[..., AudioFacts] = pipeline.probe,
        measure_loudness: Callable[..., float] = pipeline.measure_loudness,
        detect_bpm: Callable[..., float] = pipeline.detect_bpm,
        clean_tags: Callable[..., TagSet] = librarian.clean_tags,
        write_tags: Callable[..., None] = librarian.write_tags,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.db = db
        self.cfg = cfg
        self._download = download
        self._probe = probe
        self._measure_loudness = measure_loudness
        self._detect_bpm = detect_bpm
        self._clean_tags = clean_tags
        self._write_tags = write_tags
        self._sleep = sleep
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="cadence-worker", daemon=True)
        self._thread.start()
        log.info("worker thread started")

    def notify(self) -> None:
        """Wake the worker (called by /enqueue after inserting a queued row)."""
        self._wake.set()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=timeout)
        log.info("worker thread stopped")

    # ---- main loop ----------------------------------------------------------

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                processed = self.process_one()
            except Exception:  # belt-and-braces: a track must never kill the worker
                log.exception("unexpected error draining queue")
                processed = False
            if not processed:
                self._wake.wait(timeout=_POLL_INTERVAL_S)
                self._wake.clear()

    def process_one(self) -> bool:
        """Advance the queue by one unit of work. Returns False when nothing was done.

        Two-tier serial drain: new downloads are prioritized over enrichment (drain fresh
        work first, enrich when idle). Synchronous and self-contained so tests can drive it
        without threads. A False return puts the worker to sleep on `_POLL_INTERVAL_S`,
        which is also the gentle retry cadence for a stuck enrichment (e.g. Ollama down).
        """
        row = self._claim_next()
        if row is not None:
            self._process(dict(row))
            return True

        row = self._claim_enrichable()
        if row is not None:
            return self._enrich(dict(row))

        return False

    # ---- per-track processing ----------------------------------------------

    def _process(self, row: dict) -> None:
        track_id = row["id"]
        youtube_id = row["youtube_id"]
        url = row["source_url"]
        max_attempts = self.cfg.worker.max_attempts

        for attempt in range(1, max_attempts + 1):
            try:
                self._run_pipeline(track_id, youtube_id, url)
                log.info("track %s (%s) ready", track_id, youtube_id)
                return
            except PipelineError as e:
                self._set(track_id, attempts=attempt, error_msg=str(e))
                log.warning("track %s attempt %d/%d failed: %s",
                            track_id, attempt, max_attempts, e)
                if attempt >= max_attempts:
                    self._set(track_id, status="error")
                    log.error("track %s gave up after %d attempts", track_id, max_attempts)
                    return
                self._sleep(self.cfg.worker.backoff_base_s * (2 ** (attempt - 1)))

    def _run_pipeline(self, track_id: int, youtube_id: str, url: str) -> None:
        self._set(track_id, status="downloading", error_msg=None)
        result = self._download(youtube_id, url, self.cfg.paths.library_dir, self.cfg)
        self._set(
            track_id,
            status="downloaded",
            raw_title=result.raw_title,
            filepath=str(result.path),
        )

        self._set(track_id, status="processing")
        facts = self._probe(result.path)
        self._set(
            track_id,
            status="ready",
            duration_sec=facts.duration_sec,
            audio_format=facts.audio_format,
            audio_codec=facts.audio_codec,
            bitrate_kbps=facts.bitrate_kbps,
        )

    # ---- per-track enrichment (Phase 2) -------------------------------------

    def _enrich(self, row: dict) -> bool:
        """Run the pending enrichment processors for one `ready` track.

        Each processor is independent and fault-isolated: a failure in one is logged and
        recorded in error_msg but does NOT block the others. Each is keyed off its §6
        flag/value so the pass is idempotent and only does outstanding work. Returns True
        iff at least one field was populated this pass (so the worker keeps moving); a
        no-progress pass returns False, throttling stuck work to the poll interval.
        """
        track_id = row["id"]
        path = row["filepath"]
        progress = False

        if not path:
            log.warning("track %s is ready but has no filepath; skipping enrichment", track_id)
            return False

        # Loudness: measure + store (gain is baked in at Phase 4 export, not here).
        if not row["loudness_done"]:
            try:
                lufs = self._measure_loudness(path, self.cfg)
                self._set(track_id, loudness_lufs=lufs, loudness_done=1)
                log.info("track %s loudness measured: %.1f LUFS", track_id, lufs)
                progress = True
            except PipelineError as e:
                self._set(track_id, error_msg=f"loudness: {e}")
                log.warning("track %s loudness measurement failed: %s", track_id, e)

        # BPM: librosa tempo estimate.
        if row["bpm"] is None:
            try:
                bpm = self._detect_bpm(path)
                self._set(track_id, bpm=bpm)
                log.info("track %s BPM detected: %.1f", track_id, bpm)
                progress = True
            except PipelineError as e:
                self._set(track_id, error_msg=f"bpm: {e}")
                log.warning("track %s BPM detection failed: %s", track_id, e)

        # LLM tag cleanup: raw_title -> structured tags, embedded in the file.
        if not row["tags_cleaned"]:
            try:
                tags = self._clean_tags(row["raw_title"], self.cfg)
                self._write_tags(path, tags)
                self._set(
                    track_id,
                    artist=tags.artist,
                    title=tags.title,
                    album=tags.album,
                    year=tags.year,
                    tags_cleaned=1,
                )
                log.info("track %s tags cleaned: %s — %s", track_id, tags.artist, tags.title)
                progress = True
            except PipelineError as e:  # LLMError is a PipelineError subclass
                self._set(track_id, error_msg=f"tags: {e}")
                log.warning("track %s tag cleanup failed: %s", track_id, e)

        return progress

    # ---- db helpers ---------------------------------------------------------

    def _claim_next(self):
        conn = self.db.conn()
        return conn.execute(
            "SELECT id, youtube_id, source_url FROM tracks "
            "WHERE status = 'queued' ORDER BY id LIMIT 1"
        ).fetchone()

    def _claim_enrichable(self):
        """Oldest ready track still missing any of loudness / BPM / cleaned tags."""
        conn = self.db.conn()
        return conn.execute(
            "SELECT id, filepath, raw_title, loudness_done, bpm, tags_cleaned FROM tracks "
            "WHERE status = 'ready' "
            "AND (loudness_done = 0 OR bpm IS NULL OR tags_cleaned = 0) "
            "ORDER BY id LIMIT 1"
        ).fetchone()

    def _set(self, track_id: int, **fields) -> None:
        """Update arbitrary track columns + updated_at in one statement."""
        fields["updated_at"] = _utc_now_iso()
        cols = ", ".join(f"{k} = ?" for k in fields)
        conn = self.db.conn()
        conn.execute(f"UPDATE tracks SET {cols} WHERE id = ?",
                     (*fields.values(), track_id))
        conn.commit()
