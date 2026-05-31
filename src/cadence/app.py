"""FastAPI helper — the one enqueue path and the worker's host process (§4, §8).

POST /enqueue writes a queued row and returns immediately; the background worker thread
(started in lifespan) does all the heavy lifting. GET /health for liveness.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from .config import Config, load_config
from .db import Database
from .enqueue import enqueue
from .worker import Worker

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")


class EnqueueRequest(BaseModel):
    url: str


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

    @app.get("/health")
    def health():
        return {"status": "ok"}

    return app
