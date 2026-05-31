"""The single background worker thread — serial queue drain (§8 Phase 1, §11).

The API only writes `queued` rows; this thread is the *only* writer of status transitions
and derived fields. yt-dlp/ffprobe run here as blocking subprocesses, never on the event
loop. Serial drain = zero contention to reason about (GPU/network are the bottleneck).

Status machine per track:
    queued -> downloading -> downloaded -> processing -> ready
On transient failure: increment `attempts`, exponential backoff, retry; only after
`[worker].max_attempts` set status='error' with captured stderr in `error_msg`. The worker
never crashes on a track failure.

`download`/`probe`/`sleep` are injected so the gate test can substitute deterministic fakes.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from typing import Callable

from . import pipeline
from .config import Config
from .db import Database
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
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.db = db
        self.cfg = cfg
        self._download = download
        self._probe = probe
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
        """Claim and fully process the oldest queued track. Returns False if queue empty.

        Synchronous and self-contained so tests can drive it without threads.
        """
        row = self._claim_next()
        if row is None:
            return False
        self._process(dict(row))
        return True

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

    # ---- db helpers ---------------------------------------------------------

    def _claim_next(self):
        conn = self.db.conn()
        return conn.execute(
            "SELECT id, youtube_id, source_url FROM tracks "
            "WHERE status = 'queued' ORDER BY id LIMIT 1"
        ).fetchone()

    def _set(self, track_id: int, **fields) -> None:
        """Update arbitrary track columns + updated_at in one statement."""
        fields["updated_at"] = _utc_now_iso()
        cols = ", ".join(f"{k} = ?" for k in fields)
        conn = self.db.conn()
        conn.execute(f"UPDATE tracks SET {cols} WHERE id = ?",
                     (*fields.values(), track_id))
        conn.commit()
