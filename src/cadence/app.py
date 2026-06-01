"""FastAPI helper — the one enqueue path and the worker's host process (§4, §8).

POST /enqueue writes a queued row and returns immediately; the background worker thread
(started in lifespan) does all the heavy lifting. GET /health for liveness.
"""

from __future__ import annotations

import json
import logging
import subprocess
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import pipeline, playlist
from .config import Config, load_config
from .db import Database, get_setting, set_setting
from .enqueue import enqueue
from .pipeline import PipelineError
from .worker import LIBRARIAN_PROMPT_KEY, Worker
from .librarian import _SYSTEM as DEFAULT_LIBRARIAN_PROMPT

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

_STATIC_DIR = Path(__file__).parent / "static"

# Known lifecycle statuses, so the queue summary always returns a stable, zero-filled shape.
_STATUSES = ("queued", "downloading", "downloaded", "processing", "ready", "error", "duplicate")

# Columns surfaced in the dashboard library table (read-only views on the frozen §6 spine).
_TRACK_COLUMNS = (
    "id", "youtube_id", "artist", "title", "album", "channel", "raw_title", "status",
    "duration_sec", "bpm", "loudness_lufs", "audio_format", "audio_codec", "bitrate_kbps",
    "trim_start_sec", "trim_end_sec", "tags_cleaned", "created_at", "updated_at", "error_msg",
)
_ORDER_BY = {  # whitelist — never interpolate a user-supplied ORDER BY
    "created_desc": "created_at DESC, id DESC",
    "bpm": "bpm IS NULL, bpm ASC, id DESC",
    "artist": "artist IS NULL, artist COLLATE NOCASE ASC, title COLLATE NOCASE ASC",
}


class EnqueueRequest(BaseModel):
    url: str


class TrimRequest(BaseModel):
    trim_start_sec: float
    trim_end_sec: float


class PromptRequest(BaseModel):
    prompt: str


class SavePlaylistRequest(BaseModel):
    name: str
    bpm_min: float
    bpm_max: float
    target_min: float
    youtube_ids: list[str]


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

    # ---- dashboard JSON API (read-only on `tracks`; §11 enqueue/worker invariants intact) ----

    @app.get("/api/stats/queue-summary")
    def queue_summary():
        rows = db.conn().execute(
            "SELECT status, COUNT(*) AS n FROM tracks GROUP BY status"
        ).fetchall()
        counts = {s: 0 for s in _STATUSES}
        for row in rows:
            counts[row["status"]] = row["n"]  # an unexpected status still shows up
        return {"counts": counts, "total": sum(counts.values())}

    @app.get("/api/tracks")
    def list_tracks(
        status: str | None = None,
        bpm_min: float | None = None,
        bpm_max: float | None = None,
        q: str | None = None,
        order: str = "created_desc",
        limit: int = Query(500, ge=1, le=5000),
        offset: int = Query(0, ge=0),
    ):
        where, params = [], []
        if status:
            where.append("status = ?")
            params.append(status)
        if bpm_min is not None:
            where.append("bpm >= ?")
            params.append(bpm_min)
        if bpm_max is not None:
            where.append("bpm <= ?")
            params.append(bpm_max)
        if q:
            where.append("(artist LIKE ? OR title LIKE ? OR raw_title LIKE ?)")
            like = f"%{q}%"
            params += [like, like, like]
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        order_sql = _ORDER_BY.get(order, _ORDER_BY["created_desc"])

        conn = db.conn()
        total = conn.execute(f"SELECT COUNT(*) AS n FROM tracks{clause}", params).fetchone()["n"]
        cols = ", ".join(_TRACK_COLUMNS)
        rows = conn.execute(
            f"SELECT {cols} FROM tracks{clause} ORDER BY {order_sql} LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
        return {"tracks": [dict(r) for r in rows], "total": total}

    @app.get("/api/tracks/{track_id}")
    def get_track(track_id: int):
        cols = ", ".join(_TRACK_COLUMNS)
        row = db.conn().execute(
            f"SELECT {cols} FROM tracks WHERE id = ?", (track_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail=f"no track with id {track_id}")
        return dict(row)

    @app.get("/api/playlist/preview")
    def playlist_preview(
        bpm_min: float | None = None,
        bpm_max: float | None = None,
        target_minutes: float = Query(40.0, gt=0),
    ):
        lo = bpm_min if bpm_min is not None else float(cfg.bpm.default_band[0])
        hi = bpm_max if bpm_max is not None else float(cfg.bpm.default_band[1])
        tracks, total_seconds = playlist.build_band_playlist(db, lo, hi, target_minutes * 60.0)
        return {
            "tracks": tracks,
            "count": len(tracks),
            "total_seconds": total_seconds,
            "total_minutes": round(total_seconds / 60.0, 1),
            "target_minutes": target_minutes,
            "band": [lo, hi],
        }

    @app.get("/api/playlists")
    def list_playlists():
        rows = db.conn().execute(
            "SELECT id, name, bpm_min, bpm_max, target_min, youtube_ids, enabled, created_at "
            "FROM saved_playlists ORDER BY id DESC"
        ).fetchall()
        out = []
        for row in rows:
            d = dict(row)
            try:
                d["youtube_ids"] = json.loads(d["youtube_ids"])
            except (json.JSONDecodeError, TypeError):
                d["youtube_ids"] = []
            d["count"] = len(d["youtube_ids"])
            out.append(d)
        return {"playlists": out}

    @app.post("/api/playlists")
    def save_playlist(req: SavePlaylistRequest):
        if not req.name.strip():
            raise HTTPException(status_code=400, detail="playlist name is required")
        if not req.youtube_ids:
            raise HTTPException(status_code=400, detail="playlist has no tracks")
        conn = db.conn()
        cur = conn.execute(
            "INSERT INTO saved_playlists (name, bpm_min, bpm_max, target_min, youtube_ids, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (req.name.strip(), req.bpm_min, req.bpm_max, req.target_min,
             json.dumps(req.youtube_ids), datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
        return {"id": cur.lastrowid, "name": req.name.strip(), "count": len(req.youtube_ids)}

    @app.delete("/api/playlists/{playlist_id}")
    def delete_playlist(playlist_id: int):
        conn = db.conn()
        cur = conn.execute("DELETE FROM saved_playlists WHERE id = ?", (playlist_id,))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail=f"no playlist with id {playlist_id}")
        return {"deleted": playlist_id}

    @app.get("/api/settings/librarian-prompt")
    def get_librarian_prompt():
        stored = get_setting(db.conn(), LIBRARIAN_PROMPT_KEY)
        return {"prompt": stored or DEFAULT_LIBRARIAN_PROMPT, "is_default": stored is None}

    @app.put("/api/settings/librarian-prompt")
    def set_librarian_prompt(req: PromptRequest):
        if not req.prompt.strip():
            raise HTTPException(status_code=400, detail="prompt cannot be empty")
        set_setting(db.conn(), LIBRARIAN_PROMPT_KEY, req.prompt)
        return {"prompt": req.prompt, "is_default": False}

    @app.post("/api/sync-now")
    def sync_now():
        """Trigger the root device-sync oneshot (the dashboard runs unprivileged; see deploy/).

        Non-blocking: a full library bake can take minutes, so we kick the systemd unit and
        return immediately; the UI then polls the queue/library to observe the result. Requires
        the `deploy/cadence-sudoers` drop-in granting `plink` NOPASSWD on this exact command.
        """
        cmd = ["sudo", "systemctl", "start", "--no-block", "cadence-sync.service"]
        try:
            subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=10)
        except subprocess.CalledProcessError as e:
            raise HTTPException(status_code=502, detail=f"could not start sync: {e.stderr.strip()}")
        except (FileNotFoundError, subprocess.TimeoutExpired) as e:
            raise HTTPException(status_code=502, detail=f"could not start sync: {e}")
        return {"status": "started"}

    # ---- dashboard HTML (static, same-origin — no CORS needed) ----

    @app.get("/")
    def dashboard():
        return FileResponse(_STATIC_DIR / "index.html")

    app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")

    return app
