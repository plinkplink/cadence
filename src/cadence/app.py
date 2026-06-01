"""FastAPI helper — the one enqueue path and the worker's host process (§4, §8).

POST /enqueue writes a queued row and returns immediately; the background worker thread
(started in lifespan) does all the heavy lifting. GET /health for liveness.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from . import pipeline
from .config import Config, load_config
from .db import Database
from .enqueue import enqueue
from .pipeline import PipelineError
from .worker import Worker

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")


class EnqueueRequest(BaseModel):
    url: str


class TrimRequest(BaseModel):
    trim_start_sec: float
    trim_end_sec: float


def create_app(cfg: Config | None = None, *, worker: Worker | None = None) -> FastAPI:
    cfg = cfg or load_config()

    db = Database(cfg.paths.db_path)
    db.init()
    cfg.paths.library_dir.mkdir(parents=True, exist_ok=True)
    cfg.download.yt_dlp_archive.parent.mkdir(parents=True, exist_ok=True)

    # `worker` is injectable so tests can supply a no-op drainer instead of one that
    # would fire real yt-dlp downloads the moment a row is enqueued.
    worker = worker or Worker(db, cfg)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        worker.start()
        try:
            yield
        finally:
            worker.stop()

    app = FastAPI(title="Cadence helper", version="0.1.0", lifespan=lifespan)
    app.state.cfg = cfg
    app.state.db = db
    app.state.worker = worker

    @app.post("/enqueue")
    def enqueue_endpoint(req: EnqueueRequest):
        try:
            result = enqueue(db, req.url)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        worker.notify()
        return result

    @app.post("/enqueue_playlist")
    def enqueue_playlist_endpoint(req: EnqueueRequest):
        """Expand a playlist URL and enqueue every video through the single enqueue path (§11).

        A sync (`def`) endpoint, so the blocking yt-dlp expand runs in FastAPI's threadpool,
        never on the event loop. `--flat-playlist` keeps it metadata-only (no downloads).
        """
        try:
            urls = pipeline.expand_playlist(req.url, cfg)
        except PipelineError as e:
            raise HTTPException(status_code=502, detail=f"playlist expand failed: {e}")
        if not urls:
            raise HTTPException(status_code=400, detail="playlist expanded to zero videos")

        tracks = []
        for u in urls:
            try:
                tracks.append(enqueue(db, u))
            except ValueError:
                continue  # a malformed entry shouldn't sink the whole playlist
        worker.notify()
        return {"enqueued": len(tracks), "tracks": tracks}

    @app.post("/tracks/{track_id}/trim")
    def set_trim_endpoint(track_id: int, req: TrimRequest):
        """Set manual in/out trim points (Phase 3 data; the dashboard UI is Phase 4).

        Stored as-is and honored at Phase 4 export, exactly like the auto-detected points —
        a manual edit overrides whatever auto-silence-trim found.
        """
        if req.trim_end_sec <= req.trim_start_sec or req.trim_start_sec < 0:
            raise HTTPException(
                status_code=400,
                detail="require 0 <= trim_start_sec < trim_end_sec",
            )
        conn = db.conn()
        cur = conn.execute(
            "UPDATE tracks SET trim_start_sec = ?, trim_end_sec = ?, updated_at = ? "
            "WHERE id = ?",
            (req.trim_start_sec, req.trim_end_sec,
             datetime.now(timezone.utc).isoformat(), track_id),
        )
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail=f"no track with id {track_id}")
        return {"id": track_id,
                "trim_start_sec": req.trim_start_sec,
                "trim_end_sec": req.trim_end_sec}

    @app.get("/health")
    def health():
        return {"status": "ok"}

    return app
