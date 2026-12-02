"""FastAPI helper — the one enqueue path and the worker's host process (§4, §8).

POST /enqueue writes a queued row and returns immediately; the background worker thread
(started in lifespan) does all the heavy lifting. GET /health for liveness.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import (
    art,
    dedup,
    discover,
    eval,
    librarian,
    monitor,
    outcomes,
    pipeline,
    playlist,
    sync,
    taste,
    telemetry,
)
from .config import Config, load_config
from .db import Database, get_setting, set_setting
from .enqueue import enqueue
from .librarian import _SYSTEM as DEFAULT_LIBRARIAN_PROMPT
from .pipeline import PipelineError
from .worker import LIBRARIAN_PROMPT_KEY, Worker, redistill_notes_for_chips_v2

# Statuses where the worker may be touching the file/row right now — refuse delete to avoid a race.
_IN_FLIGHT = ("queued", "downloading", "downloaded", "processing")
# Serve the native library file with a browser-playable MIME so the trim-editor preview works.
_AUDIO_MIME = {".opus": "audio/ogg", ".ogg": "audio/ogg", ".webm": "audio/webm",
               ".m4a": "audio/mp4", ".mp4": "audio/mp4", ".aac": "audio/aac", ".mp3": "audio/mpeg"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("cadence.app")

_STATIC_DIR = Path(__file__).parent / "static"

# Known lifecycle statuses, so the queue summary always returns a stable, zero-filled shape.
_STATUSES = ("queued", "downloading", "downloaded", "processing", "ready", "error", "duplicate")

# Columns surfaced in the dashboard library table (read-only views on the frozen §6 spine).
_TRACK_COLUMNS = (
    "id", "youtube_id", "artist", "title", "album", "channel", "raw_title", "status",
    "duration_sec", "bpm", "loudness_lufs", "audio_format", "audio_codec", "bitrate_kbps",
    "trim_start_sec", "trim_end_sec", "tags_cleaned", "created_at", "updated_at", "error_msg",
    # R1 feedback/attributes (the recommendation-engine signal the UI reads/writes).
    "feedback", "reason_tags", "notes", "genre", "subgenre", "mood", "lastfm_tags", "source_kind",
    # R3 audition loop: provenance + where the audition preview should open ("the drop").
    "discovered_via", "preview_start_sec",
    # R4b: the taste-ranking score the audition tab sorts by.
    "candidate_score",
    # Roadmap #6 implicit preview telemetry (read-only surfacing; the `play` beacon writes them). The
    # why-panel derives "skipped 3× at 0:12" from these.
    "play_count", "skip_count", "listen_ms",
)
# Columns stored as JSON arrays — parsed back to lists in the response so the UI never re-decodes.
_JSON_ARRAY_COLUMNS = ("reason_tags", "lastfm_tags")
_ORDER_BY = {  # whitelist — never interpolate a user-supplied ORDER BY
    "created_desc": "created_at DESC, id DESC",
    "bpm": "bpm IS NULL, bpm ASC, id DESC",
    "artist": "artist IS NULL, artist COLLATE NOCASE ASC, title COLLATE NOCASE ASC",
    "feedback": "feedback IS NULL, feedback DESC, created_at DESC, id DESC",
    # R4b: best-ranked auditions first; unscored (NULL, not yet enriched) sink to the bottom.
    "score": "candidate_score IS NULL, candidate_score DESC, created_at DESC, id DESC",
}


def _stat_bytes(filepath: str | None) -> int | None:
    """On-disk size of a library file, or None if it's absent/unset (derived, not stored)."""
    if not filepath:
        return None
    try:
        return os.path.getsize(filepath)
    except OSError:
        return None


def _with_size(track: dict) -> dict:
    """Swap the internal `filepath` for the derived `library_bytes` the UI shows."""
    track["library_bytes"] = _stat_bytes(track.pop("filepath", None))
    return track


def _shape(track: dict) -> dict:
    """Response shape for a track row: derive `library_bytes` and decode the JSON-array columns."""
    track = _with_size(track)
    for col in _JSON_ARRAY_COLUMNS:
        if col in track:
            try:
                track[col] = json.loads(track[col]) if track[col] else []
            except (json.JSONDecodeError, TypeError):
                track[col] = []
    return track


def _attach_score_why(conn, tracks: list[dict], cfg=None) -> None:
    """Attach the derived `score_why` line to any scored row, in place (R4b).

    Read-only, like `library_bytes`; never stored. The live taste profile is loaded once and
    only when at least one row carries a non-null `candidate_score` (an audition the worker has
    enriched + ranked) — a manual/promoted track with a null score gets nothing. When the roadmap #4
    graph term is enabled (`[discovery].graph_bonus > 0`) the Last.fm similar-cache is loaded once so
    the explain line can name the liked artist whose neighbourhood a cold candidate sits in.
    """
    if not any(t.get("candidate_score") is not None for t in tracks):
        return
    profile = taste.load_profile(conn)
    aw = profile.get("artist_weights", {})
    # Roadmap #4: the graph-affinity explain line ("in the neighbourhood of <liked artist>"), only
    # when the term is enabled. The cache + a norm→display map for the liked seeds are built once.
    graph_on = bool(cfg and cfg.discovery.graph_bonus > 0)
    similar_cache = discover.load_similar_cache(conn) if graph_on else {}
    seed_display = {}
    if graph_on:
        for r in conn.execute(
            "SELECT DISTINCT artist FROM tracks WHERE feedback IN (1, 2) "
            "AND artist IS NOT NULL AND TRIM(artist) != ''"
        ):
            seed_display[discover._norm(r["artist"])] = r["artist"]
    # Roadmap #8: the acoustic "sounds like your likes" line, only when the term is enabled. The
    # nearest-centroid model + the scored rows' feature vectors are loaded once (`audio_features` is
    # kept out of the default row shape to avoid shipping a 33-float array on every track).
    acoustic_on = bool(cfg and cfg.discovery.acoustic_bonus > 0)
    acoustic_model = discover.load_acoustic_model(conn) if acoustic_on else None
    features_by_id: dict = {}
    if acoustic_model is not None:
        ids = [t["id"] for t in tracks if t.get("candidate_score") is not None and t.get("id")]
        if ids:
            placeholders = ",".join("?" * len(ids))
            for r in conn.execute(
                f"SELECT id, audio_features FROM tracks WHERE id IN ({placeholders})", ids
            ):
                features_by_id[r["id"]] = discover._decode(r["audio_features"])
    # Roadmap #1: translate the raw score through the stored calibration to a decile-style label
    # ("≈ top-decile match"). Additive — the raw `candidate_score` is still returned untouched.
    calibration = eval.load_eval(conn)["calibration"]
    for t in tracks:
        if t.get("candidate_score") is not None:
            neighbourhood = None
            if graph_on:
                seed = discover.top_neighbour_seed(similar_cache, aw, t.get("artist"))
                if seed:
                    neighbourhood = seed_display.get(seed, seed)
            acoustic = None
            if acoustic_model is not None:
                acoustic = acoustic_model.signed_term(features_by_id.get(t.get("id")))
            t["score_why"] = discover.explain(
                tags=(t.get("lastfm_tags") or []) + [t.get("subgenre"), t.get("genre"),
                                                      t.get("mood")],
                artist=t.get("artist"),
                profile=profile,
                neighbourhood=neighbourhood,
                acoustic=acoustic,
            )
            t["score_label"] = eval.score_label(t.get("candidate_score"), calibration)


def _remove_archive_line(archive: Path, youtube_id: str) -> None:
    """Drop a video's `--download-archive` line so a hard-deleted track can be re-fetched.

    yt-dlp records one `<extractor> <id>` line per archived video; we strip any line whose last
    token is this youtube_id. Best-effort: a missing/unreadable archive is simply left alone.
    """
    try:
        lines = Path(archive).read_text(encoding="utf-8").splitlines(keepends=True)
    except OSError:
        return
    kept = [ln for ln in lines if ln.split()[-1:] != [youtube_id]]
    if len(kept) != len(lines):
        try:
            Path(archive).write_text("".join(kept), encoding="utf-8")
        except OSError as e:
            log.warning("could not rewrite archive %s: %s", archive, e)


def _rate_track(conn, track_id: int, *, feedback: int | None,
                reason_tags: list[str], notes: str | None) -> dict | None:
    """Apply one rating verdict to a track + record the audition outcome — the SHARED single/batch path.

    Mirrors the single feedback endpoint's semantics exactly so there is only one write path:
    promotion on an up/🔥 rating of an `audition` (flip to `source_kind='manual'`, NULL the now-stale
    `candidate_score`), the `feedback_at` stamping rules (set/refresh on a *changed* rating, preserve
    on a same-rating note edit, NULL on clear), a `chars_done` reset when notes are present, and the
    kept/rejected ledger write with the `candidate_score` snapshot captured *before* promotion nulls
    it. It does **not** bump `updated_at` (no device re-bake) and does **not** commit or bump the
    ratings-since-profile counter — the caller owns the transaction and the (once-per-request) counter
    bump, so a batch can accumulate every verdict and bump the counter a single time. Returns the
    response dict, or ``None`` when the track id is missing (the caller decides 404 vs skip-and-report).
    """
    row = conn.execute(
        "SELECT source_kind, feedback, feedback_at, discovered_via, candidate_score, artist, title "
        "FROM tracks WHERE id = ?", (track_id,)
    ).fetchone()
    if row is None:
        return None
    promote = row["source_kind"] == "audition" and feedback in (1, 2)
    chars_reset = ", chars_done = 0" if notes else ""
    promo_sql = ", source_kind = 'manual', candidate_score = NULL" if promote else ""
    if feedback is None:
        feedback_at = None
    elif feedback != row["feedback"] or row["feedback_at"] is None:
        feedback_at = datetime.now(UTC).isoformat()
    else:
        feedback_at = row["feedback_at"]
    conn.execute(
        f"UPDATE tracks SET feedback = ?, feedback_at = ?, reason_tags = ?, notes = ?"
        f"{chars_reset}{promo_sql} WHERE id = ?",
        (feedback, feedback_at,
         json.dumps(reason_tags) if reason_tags else None, notes, track_id),
    )
    if row["source_kind"] == "audition":
        verdict = None
        if promote:
            verdict = "kept"
        elif feedback == -1 and row["feedback"] != -1:
            verdict = "rejected"
        if verdict:
            outcomes.record(
                conn, track_id=track_id, artist=row["artist"], title=row["title"],
                discovered_via=row["discovered_via"],
                candidate_score=row["candidate_score"], verdict=verdict,
            )
    return {"id": track_id, "feedback": feedback, "reason_tags": reason_tags, "notes": notes,
            "source_kind": "manual" if promote else row["source_kind"], "promoted": promote}


def _delete_track_row(conn, cfg, track_id: int) -> tuple[str, str | None]:
    """Hard-delete a track (row + library file + archive line) — the SHARED single/batch delete path.

    Records a ``deleted`` verdict for an *unrated* audition (the user threw it away — a miss), snapped
    to the ledger before the row is gone. Does **not** commit — the caller owns the transaction (a
    batch commits once). Returns ``(outcome, detail)`` so the caller chooses how to surface each case:

      * ``("deleted", None)``       — removed.
      * ``("missing", None)``       — no such id (single endpoint → 404; batch → skip-and-report).
      * ``("in_flight", <status>)`` — the worker may be mid-write; refused (single → 409; batch →
                                       skip-and-report rather than sink the whole batch).
    """
    row = conn.execute(
        "SELECT status, filepath, youtube_id, source_kind, feedback, discovered_via, "
        "candidate_score, artist, title FROM tracks WHERE id = ?", (track_id,)
    ).fetchone()
    if row is None:
        return ("missing", None)
    if row["status"] in _IN_FLIGHT:
        return ("in_flight", row["status"])
    if row["source_kind"] == "audition" and row["feedback"] is None:
        outcomes.record(
            conn, track_id=track_id, artist=row["artist"], title=row["title"],
            discovered_via=row["discovered_via"],
            candidate_score=row["candidate_score"], verdict="deleted",
        )
    if row["filepath"]:
        try:
            Path(row["filepath"]).unlink(missing_ok=True)
        except OSError as e:
            log.warning("could not delete library file %s: %s", row["filepath"], e)
    _remove_archive_line(cfg.download.yt_dlp_archive, row["youtube_id"])
    conn.execute("DELETE FROM tracks WHERE id = ?", (track_id,))
    return ("deleted", None)


class EnqueueRequest(BaseModel):
    url: str


class TrimRequest(BaseModel):
    trim_start_sec: float
    trim_end_sec: float


class FeedbackRequest(BaseModel):
    feedback: int | None = None        # -1 down / 1 up / 2 banger / null clears the rating
    reason_tags: list[str] = []
    notes: str | None = None


class TagsRequest(BaseModel):
    artist: str
    title: str


class PromptRequest(BaseModel):
    prompt: str


class SavePlaylistRequest(BaseModel):
    name: str
    bpm_min: float
    bpm_max: float
    target_min: float
    youtube_ids: list[str]


class MonitorAddRequest(BaseModel):
    url: str                    # a playlist URL (…list=<id>) or a bare playlist id
    name: str | None = None


class MonitorEnableRequest(BaseModel):
    enabled: bool


# Roadmap #5 batch triage: the compact verdict vocabulary the Audition tab's bulk/keyboard actions
# post. `up`/`fire`/`down` map to the feedback ratings (1/2/-1); `drop` is a hard delete.
class VerdictItem(BaseModel):
    track_id: int
    verdict: str                # one of: up | fire | down | drop


class VerdictBatchRequest(BaseModel):
    verdicts: list[VerdictItem]


# Roadmap #6 implicit preview telemetry: the fire-and-forget beacon the audition inline player sends
# when a preview session ends. `position_ms` is how far it got (the max reached), `duration_ms` the
# track length the client saw (may be null before metadata loads), `ended` whether it hit the natural
# end. The server classifies play-through vs early skip (see `telemetry.record_play`).
class PlayBeaconRequest(BaseModel):
    position_ms: int = 0
    duration_ms: int | None = None
    ended: bool = False


# up/fire/down → the feedback rating; `drop` is handled separately (it's a delete, not a rating).
_BATCH_RATING = {"up": 1, "fire": 2, "down": -1}


def create_app(cfg: Config | None = None, *, worker: Worker | None = None) -> FastAPI:
    cfg = cfg or load_config()

    db = Database(cfg.paths.db_path)
    db.init()
    cfg.paths.library_dir.mkdir(parents=True, exist_ok=True)
    cfg.download.yt_dlp_archive.parent.mkdir(parents=True, exist_ok=True)

    # chip-vocab-v2 one-shot: re-distill the notes distilled under the old freeform chip regime, so
    # they pick up the canonical/tag-targeted prompt. Idempotent + settings-gated — fires once, then
    # the worker's characterize idle pass re-distills them on its own (see redistill_notes_for_chips_v2).
    redistill_notes_for_chips_v2(db)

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
            raise HTTPException(status_code=400, detail=str(e)) from e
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
            raise HTTPException(status_code=502, detail=f"playlist expand failed: {e}") from e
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
             datetime.now(UTC).isoformat(), track_id),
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
        counts = dict.fromkeys(_STATUSES, 0)
        for row in rows:
            counts[row["status"]] = row["n"]  # an unexpected status still shows up
        return {"counts": counts, "total": sum(counts.values())}

    @app.get("/api/tracks")
    def list_tracks(
        status: str | None = None,
        bpm_min: float | None = None,
        bpm_max: float | None = None,
        q: str | None = None,
        feedback: int | None = None,
        source_kind: str | None = None,
        genre: str | None = None,
        subgenre: str | None = None,
        mood: str | None = None,
        hide_downvoted: bool = False,
        exclude_auditions: bool = False,
        order: str | None = None,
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
        if feedback is not None:
            where.append("feedback = ?")
            params.append(feedback)
        if source_kind:
            where.append("source_kind = ?")
            params.append(source_kind)
        # R2 descriptive attributes (worker-derived). Exact match, mirroring `feedback`.
        for col, val in (("genre", genre), ("subgenre", subgenre), ("mood", mood)):
            if val:
                where.append(f"{col} = ?")
                params.append(val)
        if hide_downvoted:
            # NULL-safe: keeps unrated (NULL) and any non-downvote; only feedback = -1 is hidden.
            where.append("feedback IS NOT -1")
        if exclude_auditions:
            # The Library view hides discovery candidates — they live in the Audition tab only.
            # NULL-safe: a manual track (NULL or 'manual' source_kind) stays; promoted auditions
            # (flipped to 'manual' on an up/🔥 rating) reappear in the Library automatically.
            where.append("(source_kind IS NULL OR source_kind != 'audition')")
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        # R4b: the audition tab ranks by taste score unless the caller asked for another order.
        if order is None:
            order = "score" if source_kind == "audition" else "created_desc"
        order_sql = _ORDER_BY.get(order, _ORDER_BY["created_desc"])

        conn = db.conn()
        total = conn.execute(f"SELECT COUNT(*) AS n FROM tracks{clause}", params).fetchone()["n"]
        cols = ", ".join(_TRACK_COLUMNS + ("filepath",))
        rows = conn.execute(
            f"SELECT {cols} FROM tracks{clause} ORDER BY {order_sql} LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
        # R4b: attach a derived "why" line to scored (audition) rows from the live taste profile.
        shaped = [_shape(dict(r)) for r in rows]
        _attach_score_why(conn, shaped, cfg)
        return {"tracks": shaped, "total": total}

    @app.get("/api/tracks/{track_id}")
    def get_track(track_id: int):
        cols = ", ".join(_TRACK_COLUMNS + ("filepath",))
        conn = db.conn()
        row = conn.execute(
            f"SELECT {cols} FROM tracks WHERE id = ?", (track_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail=f"no track with id {track_id}")
        # The editor modal's "why this track" panel needs the same derived score_why the list shows.
        shaped = _shape(dict(row))
        _attach_score_why(conn, [shaped], cfg)
        return shaped

    @app.post("/api/tracks/{track_id}/feedback")
    def set_feedback_endpoint(track_id: int, req: FeedbackRequest):
        """Record the user's rating + reason chips + notes (the R1 recommendation signal).

        Library-only metadata: it does **not** bump `updated_at`, so an upvote never forces a
        device re-bake (the baked audio is unchanged). A downvote still evicts the track at the
        next sync — `sync.select_tracks` excludes `feedback = -1` from the device set outright,
        independent of staleness. Reason tags persist as a JSON array; an empty list / blank note
        is stored as NULL so "unrated" and "rated with no chips" stay distinguishable downstream.

        When notes are present, `chars_done` is reset to 0 so the worker re-runs the R2
        characterization pass and distills the prose into `reason_tags` (unioned with the chips set
        here). Still no `updated_at` bump — characterization is library metadata, not baked audio.

        **R3 promotion:** an up/banger rating (1/2) on an `audition` track flips it to
        `source_kind='manual'` — the verdict that moves it from the audition queue into the
        device-sync keep-set (`sync.select_tracks` excludes auditions). A downvote / no rating
        leaves it an audition (retained as signal, off the device). Still no `updated_at` bump:
        the device file doesn't exist yet, so the next reconcile sync exports it as a missing-file
        anyway — promotion needs no rebake flag.
        """
        if req.feedback is not None and req.feedback not in (-1, 1, 2):
            raise HTTPException(status_code=400, detail="feedback must be -1, 1, 2, or null")
        notes = (req.notes or "").strip() or None   # blank / whitespace-only → NULL
        conn = db.conn()
        # The whole verdict (promotion, feedback_at, chars reset, ledger row) lives in `_rate_track`
        # — the SAME helper the batch endpoint calls, so there is a single write path.
        result = _rate_track(conn, track_id, feedback=req.feedback,
                             reason_tags=req.reason_tags, notes=notes)
        if result is None:
            raise HTTPException(status_code=404, detail=f"no track with id {track_id}")
        # R4a: a real rating (not a clear) is new taste signal — bump the since-profile counter so
        # the worker rebuilds the profile once enough have accrued. Library metadata, no rebake.
        if req.feedback is not None:
            taste.bump_rating_counter(conn)
        conn.commit()
        return result

    @app.post("/api/tracks/{track_id}/play")
    def play_beacon_endpoint(track_id: int, req: PlayBeaconRequest):
        """Record one implicit preview play/skip event (Roadmap #6 — the sendBeacon target).

        Fire-and-forget: the audition inline player `navigator.sendBeacon`s here when a preview
        session ends (natural end, switching tracks, or leaving the tab), so the browser never
        blocks on the response. `telemetry.record_play` classifies play-through vs early skip against
        `[discovery].implicit_dwell_sec` and folds the counts into the reserved `play_count` +
        additive `skip_count`/`listen_ms`. It writes ONLY those columns — never `updated_at`: a play
        bakes no audio, so it must not trigger a device re-bake (the standing feedback invariant).
        A beacon that races a delete (missing row) is a harmless 404 the beacon ignores."""
        conn = db.conn()
        rec = telemetry.record_play(
            conn, track_id=track_id,
            position_ms=req.position_ms, duration_ms=req.duration_ms, ended=req.ended,
            dwell_ms=int(cfg.discovery.implicit_dwell_sec * 1000),
        )
        if rec is None:
            raise HTTPException(status_code=404, detail=f"no track with id {track_id}")
        conn.commit()
        return rec

    @app.post("/api/discover/refill")
    def discover_refill():
        """Pull a fresh batch of audition candidates from the discovery generator (R3).

        Sync `def`, so the blocking Last.fm + yt-dlp resolves run in FastAPI's threadpool, never on
        the event loop (like `/enqueue_playlist`). Bounded by `[discovery].refill_batch`. Returns
        the run's counts. 503 when discovery isn't configured (disabled, or no candidate provider —
        no Last.fm key and ListenBrainz off) — there is no source to refill from. Notifies the worker
        so the new `audition` rows drain immediately rather than on the next poll.
        """
        if not (cfg.discovery.enabled and discover.sources_available(cfg)):
            raise HTTPException(
                status_code=503,
                detail="discovery is disabled or no candidate source is configured "
                       "(set [discovery].enabled and either a Last.fm key or [listenbrainz].enabled)",
            )
        result = discover.refill_auditions(db, cfg)
        worker.notify()
        return result.as_dict()

    @app.get("/api/discover/pending")
    def discover_pending():
        """Count of unrated auditions awaiting a verdict — backs the Audition nav-tab badge.

        Cheap COUNT(*) (the worker's same low-water gauge), so the dashboard can show the badge
        on app start without loading the whole audition list.
        """
        return {"count": discover.count_unrated_auditions(db)}

    @app.post("/api/discover/verdict-batch")
    def verdict_batch(req: VerdictBatchRequest):
        """Apply a batch of audition verdicts in one request (Roadmap #5 — the batch triage flow).

        Rating volume is the master bottleneck on the recommender, and per-track click→modal→rate→
        reload friction is what caps it. This endpoint drains a whole refill of verdicts at once. Each
        item is ``{track_id, verdict}`` with ``verdict ∈ {up, fire, down, drop}``:

          * ``up``/``fire``/``down`` → the 1/2/-1 rating via `_rate_track` (the SAME single-verdict
            helper the feedback endpoint uses — promotion semantics, the pre-NULL `candidate_score`
            ledger snapshot, no `updated_at` bump; nothing is duplicated),
          * ``drop`` → a hard delete via `_delete_track_row` (the SAME guarded delete the single
            endpoint uses: the 'deleted' ledger verdict for an unrated audition, file + archive-line
            removal, and the in-flight refusal).

        **Skip-and-report, not fail-the-batch:** a missing row or an in-flight `drop` (worker mid-write)
        is collected into ``skipped`` rather than raising, so one bad id can't sink a 15-track triage.

        **Counter bumped ONCE:** the ratings-since-profile counter is incremented a single time at the
        end (by the number of ratings applied), never per item — so a large batch can't trip a
        mid-batch profile-rebuild storm at ``profile_refresh_every_n``. The whole batch is one
        transaction (one commit). The client refreshes the audition badge/queue once afterwards.
        """
        conn = db.conn()
        applied: list[dict] = []
        skipped: list[dict] = []
        rated = 0
        for item in req.verdicts:
            v = item.verdict
            if v == "drop":
                outcome, detail = _delete_track_row(conn, cfg, item.track_id)
                if outcome == "deleted":
                    applied.append({"track_id": item.track_id, "verdict": v, "action": "deleted"})
                else:
                    reason = "not found" if outcome == "missing" else f"in flight ({detail})"
                    skipped.append({"track_id": item.track_id, "verdict": v, "reason": reason})
            elif v in _BATCH_RATING:
                result = _rate_track(conn, item.track_id, feedback=_BATCH_RATING[v],
                                    reason_tags=[], notes=None)
                if result is None:
                    skipped.append({"track_id": item.track_id, "verdict": v, "reason": "not found"})
                else:
                    rated += 1
                    applied.append({"track_id": item.track_id, "verdict": v,
                                    "promoted": result["promoted"]})
            else:
                skipped.append({"track_id": item.track_id, "verdict": v,
                                "reason": "unknown verdict"})
        # Bump the since-profile counter ONCE for the whole batch (by the count of ratings applied),
        # not per item — the anti-storm invariant. Same setting the single feedback path bumps; done
        # inline (rather than N `taste.bump_rating_counter` calls) so it's a single write.
        if rated:
            set_setting(conn, taste.COUNTER_KEY,
                        str(taste.ratings_since_profile(conn) + rated))
        conn.commit()
        return {"applied": applied, "skipped": skipped,
                "counts": {"applied": len(applied), "skipped": len(skipped), "rated": rated}}

    @app.get("/api/discover/metrics")
    def discover_metrics():
        """Is discovery working? Keep-rate + trend + per-source breakdown from the outcome ledger.

        Read-only aggregation over the append-only `audition_outcomes` table (Roadmap #2): overall
        keep-rate with raw counts, a rolling window (last N days + last N verdicts, to see the
        trend), the per-provenance-source breakdown, and the score↔verdict relationship. The ledger
        starts empty (past verdicts are unrecoverable — promotions nulled their scores, deletions
        removed their rows), so `collecting_since` is None until the first verdict lands; the panel
        renders "collecting since <date>" from it. Counts ride alongside every rate so the dashboard
        can caveat small-n.

        Roadmap #6 augments this with a `preview` block — play-through rate over auditions, overall
        and per provenance source — so implicit exploration behaviour (played through vs skipped in
        two seconds) sits beside the explicit keep-rate for the same sources."""
        conn = db.conn()
        m = outcomes.metrics(conn)
        m["preview"] = telemetry.play_metrics(conn)
        return m

    @app.post("/api/tracks/{track_id}/tags")
    def set_tags_endpoint(track_id: int, req: TagsRequest):
        """Manually correct a track's artist/title (the dashboard inline-edit).

        Unlike feedback, this DOES change the baked output: the corrected tags are re-embedded in
        the library file and `updated_at` is bumped so the next sync renames + re-bakes the device
        copy (which inherits the file's tags via ffmpeg `-map_metadata`). `tags_cleaned` stays 1 so
        the worker never re-runs the LLM librarian over the manual fix, but `chars_done`/`lastfm_done`
        are reset to 0 so the R2 characterization + Last.fm passes re-enrich for the corrected name —
        the path that turns an 'Unknown Artist' into real genre/crowd-tags.
        """
        artist = req.artist.strip()
        title = req.title.strip()
        if not artist or not title:
            raise HTTPException(status_code=400, detail="artist and title must be non-empty")

        conn = db.conn()
        row = conn.execute(
            "SELECT filepath, album, year FROM tracks WHERE id = ?", (track_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail=f"no track with id {track_id}")

        # Uniqueness: reject a rename that would collide with another track's artist/title,
        # using the same normalization as content-dedup (so it matches how dedup would judge a
        # clash). We enforce this here instead of letting a re-dedup demote the row, so the user
        # fixes the name up front rather than having a track silently turn into a 'duplicate'.
        new_key = dedup.dedup_key(artist, title)
        for other in conn.execute(
            "SELECT id, artist, title FROM tracks WHERE id != ?", (track_id,)
        ):
            if dedup.dedup_key(other["artist"], other["title"]) == new_key:
                raise HTTPException(
                    status_code=409,
                    detail=f"“{artist} — {title}” already exists (track {other['id']})",
                )

        # Re-embed into the library file so the device export carries the correction. Best-effort:
        # a missing/odd file shouldn't block the DB correction (the row still drives the filename).
        # Broad catch like art.py — mutagen raises a zoo of backend-specific errors.
        if row["filepath"] and os.path.exists(row["filepath"]):
            try:
                librarian.write_tags(
                    row["filepath"],
                    librarian.TagSet(artist=artist, title=title,
                                     album=row["album"], year=row["year"]),
                )
            except Exception as e:
                log.warning("track %s: tag re-embed failed (db still updated): %s", track_id, e)

        conn.execute(
            "UPDATE tracks SET artist = ?, title = ?, tags_cleaned = 1, "
            "chars_done = 0, lastfm_done = 0, updated_at = ? WHERE id = ?",
            (artist, title, datetime.now(UTC).isoformat(), track_id),
        )
        conn.commit()
        return {"id": track_id, "artist": artist, "title": title}

    @app.delete("/api/tracks/{track_id}")
    def delete_track(track_id: int):
        """Hard-delete a track: remove the DB row, the library file, and its archive line.

        Discards that track's irreplaceable compute (cleaned tags/BPM/LUFS/trim) by design —
        it's a user curation action. Removing the `--download-archive` line lets the same video
        be re-fetched cleanly later. In-flight tracks are refused (409) so we never delete a file
        the serial worker is mid-write on; the device copy drops at the next reconcile sync.
        """
        conn = db.conn()
        # The delete (row + file + archive line + a 'deleted' ledger verdict for an unrated audition)
        # lives in `_delete_track_row` — the SAME helper the batch "drop" path calls.
        outcome, detail = _delete_track_row(conn, cfg, track_id)
        if outcome == "missing":
            raise HTTPException(status_code=404, detail=f"no track with id {track_id}")
        if outcome == "in_flight":
            raise HTTPException(
                status_code=409,
                detail=f"track is {detail} (in flight); wait until it settles to delete",
            )
        conn.commit()
        return {"deleted": track_id}

    @app.get("/api/tracks/{track_id}/art")
    def get_track_art(track_id: int):
        """Serve the cover image embedded in the library file (404 when there is none)."""
        row = db.conn().execute(
            "SELECT filepath FROM tracks WHERE id = ?", (track_id,)
        ).fetchone()
        if row is None or not row["filepath"]:
            raise HTTPException(status_code=404, detail="no such track / no file")
        found = art.extract_art(row["filepath"])
        if found is None:
            raise HTTPException(status_code=404, detail="no embedded art")
        image, mime = found
        return Response(content=image, media_type=mime)

    @app.post("/api/tracks/{track_id}/art")
    async def set_track_art(track_id: int, request: Request):
        """Replace the embedded cover with an uploaded image (raw bytes body; no multipart dep).

        Sets `art_done=1` so the worker's auto art-fetch won't later overwrite the user's choice
        — a deliberate, user-initiated exception to "the worker owns derived fields".
        """
        conn = db.conn()
        row = conn.execute(
            "SELECT filepath FROM tracks WHERE id = ?", (track_id,)
        ).fetchone()
        if row is None or not row["filepath"]:
            raise HTTPException(status_code=404, detail="no such track / no file")
        image = await request.body()
        if not image:
            raise HTTPException(status_code=400, detail="empty image body")
        try:
            art.embed_art(row["filepath"], image)
        except PipelineError as e:
            raise HTTPException(status_code=400, detail=f"could not embed art: {e}") from e
        conn.execute(
            "UPDATE tracks SET art_done = 1, updated_at = ? WHERE id = ?",
            (datetime.now(UTC).isoformat(), track_id),
        )
        conn.commit()
        return {"ok": True, "bytes": len(image)}

    @app.get("/api/tracks/{track_id}/audio")
    def get_track_audio(track_id: int):
        """Stream the native library file for in-dashboard preview (supports range/scrub)."""
        row = db.conn().execute(
            "SELECT filepath FROM tracks WHERE id = ?", (track_id,)
        ).fetchone()
        if row is None or not row["filepath"]:
            raise HTTPException(status_code=404, detail="no such track / no file")
        path = Path(row["filepath"])
        if not path.exists():
            raise HTTPException(status_code=404, detail="library file missing")
        mime = _AUDIO_MIME.get(path.suffix.lower(), "application/octet-stream")
        return FileResponse(path, media_type=mime)

    @app.get("/api/stats/storage")
    def storage_summary():
        """Library on-disk total, projected device usage, and the device cap (all bytes)."""
        rows = db.conn().execute(
            "SELECT filepath FROM tracks WHERE filepath IS NOT NULL"
        ).fetchall()
        library = sum(b for b in (_stat_bytes(r["filepath"]) for r in rows) if b)
        return {
            "library_bytes": library,
            "device_projected_bytes": sync.projected_device_bytes(db, cfg),
            "device_cap_bytes": int(cfg.device.size_cap_gb * 1_000_000_000),
        }

    @app.get("/api/playlist/bands")
    def playlist_bands():
        # Part A1 stride→BPM presets for the builder dropdown (config [bpm].presets).
        return {
            "presets": [
                {"name": p.name, "bpm_min": p.bpm_min, "bpm_max": p.bpm_max, "harmonic": p.harmonic}
                for p in cfg.bpm.presets
            ]
        }

    @app.get("/api/playlist/preview")
    def playlist_preview(
        bpm_min: float | None = None,
        bpm_max: float | None = None,
        target_minutes: float = Query(40.0, gt=0),
        harmonic: bool = False,
    ):
        lo = bpm_min if bpm_min is not None else float(cfg.bpm.default_band[0])
        hi = bpm_max if bpm_max is not None else float(cfg.bpm.default_band[1])
        tracks, total_seconds = playlist.build_band_playlist(
            db, lo, hi, target_minutes * 60.0, harmonic=harmonic
        )
        return {
            "tracks": tracks,
            "count": len(tracks),
            "total_seconds": total_seconds,
            "total_minutes": round(total_seconds / 60.0, 1),
            "target_minutes": target_minutes,
            "band": [lo, hi],
            "harmonic": harmonic,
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
             json.dumps(req.youtube_ids), datetime.now(UTC).isoformat()),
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

    # ---- monitored playlists (Phase 4 playlist monitoring; writes the `playlists` table) ----

    @app.get("/api/monitor/playlists")
    def list_monitored():
        return {"playlists": monitor.list_playlists(db)}

    @app.post("/api/monitor/playlists")
    def add_monitored(req: MonitorAddRequest):
        """Register (or re-enable) a YouTube playlist to monitor.

        Accepts a playlist URL (`…list=<id>`) or a bare playlist id. The worker's idle pass diffs it
        against the download-archive on the configured interval and enqueues new videos; you can also
        force a check now via `POST /api/monitor/check`."""
        playlist_id = monitor.extract_playlist_id(req.url)
        if not playlist_id:
            raise HTTPException(status_code=400,
                                detail=f"could not extract a playlist id from {req.url!r}")
        name = (req.name or "").strip() or None
        return monitor.add_playlist(db, playlist_id, name)

    @app.patch("/api/monitor/playlists/{playlist_id}")
    def enable_monitored(playlist_id: int, req: MonitorEnableRequest):
        if not monitor.set_enabled(db, playlist_id, req.enabled):
            raise HTTPException(status_code=404, detail=f"no monitored playlist {playlist_id}")
        return {"id": playlist_id, "enabled": req.enabled}

    @app.delete("/api/monitor/playlists/{playlist_id}")
    def delete_monitored(playlist_id: int):
        if not monitor.delete_playlist(db, playlist_id):
            raise HTTPException(status_code=404, detail=f"no monitored playlist {playlist_id}")
        return {"deleted": playlist_id}

    @app.post("/api/monitor/check")
    def check_monitored():
        """Force a monitoring pass now (parallels the audition "Refill" button).

        503 when monitoring is disabled. Sync `def`, so the blocking yt-dlp expand runs in the
        threadpool (like `/enqueue_playlist`). `force` bypasses the per-playlist cooldown so every
        enabled playlist is checked now; notifies the worker so the freshly-enqueued downloads drain
        immediately."""
        if not cfg.monitor.enabled:
            raise HTTPException(
                status_code=503,
                detail="playlist monitoring is disabled (set [monitor].enabled)",
            )
        result = monitor.check_playlists(db, cfg, force=True)
        worker.notify()
        return result.as_dict()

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

    @app.get("/api/settings/taste-profile")
    def get_taste_profile():
        """The R4a taste profile (read-only panel): prose + weights + the since-build counter.

        Always returns a shape, even before the first build (`has_profile=false`, empty weights —
        which score everything neutrally). The prose/weights are LLM-authored with a deterministic
        floor; the dashboard shows them read-only (rebuilds are automatic or via /rebuild).

        The offline back-test (roadmap #1) rides along under `eval`: the leave-one-out ranking AUC
        + n the panel surfaces, plus the calibration blob (never shown as false-precision)."""
        data = taste.load_profile(db.conn())
        data["eval"] = eval.load_eval(db.conn())
        return data

    @app.post("/api/settings/taste-profile/rebuild")
    def rebuild_taste_profile():
        """Force a profile rebuild now (parallels the discovery "Refill" button).

        Runs the same LLM-with-deterministic-floor build the worker fires on its idle tier, so it
        works whether or not Ollama is up. Sync `def` → the blocking LLM call runs in FastAPI's
        threadpool, never on the event loop. Also re-runs the offline back-test (roadmap #1) at the
        same seam the worker uses, so the AUC/calibration track the fresh profile. Returns the
        freshly built profile (with the recomputed `eval` block)."""
        taste.build_profile(db, cfg)
        eval.recompute_and_store(db, cfg)
        data = taste.load_profile(db.conn())
        data["eval"] = eval.load_eval(db.conn())
        return data

    @app.post("/api/sync-now")
    def sync_now():
        """Trigger the root device-sync oneshot (the dashboard runs unprivileged; see deploy/).

        Non-blocking: a full library bake can take minutes, so we kick the systemd unit and
        return immediately; the UI then polls the queue/library to observe the result. Requires
        the `deploy/cadence-sudoers` drop-in granting the service user NOPASSWD on this exact command.
        """
        cmd = ["sudo", "systemctl", "start", "--no-block", "cadence-sync.service"]
        try:
            subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=10)
        except subprocess.CalledProcessError as e:
            raise HTTPException(status_code=502, detail=f"could not start sync: {e.stderr.strip()}") from e
        except (FileNotFoundError, subprocess.TimeoutExpired) as e:
            raise HTTPException(status_code=502, detail=f"could not start sync: {e}") from e
        return {"status": "started"}

    # ---- dashboard HTML (static, same-origin — no CORS needed) ----

    @app.get("/")
    def dashboard():
        return FileResponse(_STATIC_DIR / "index.html")

    app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")

    @app.middleware("http")
    async def _revalidate_dashboard_assets(request: Request, call_next):
        """Force the browser to revalidate the dashboard shell + assets on every load.

        Starlette's `StaticFiles` sends an ETag but no `Cache-Control`, so a browser is free to
        serve a stale `app.js`/`style.css` from heuristic cache *without* revalidating — which
        silently masks a UI change until a manual hard refresh. `no-cache` still lets the browser
        store the file but requires an `If-None-Match` check each load (a cheap 304 when
        unchanged), so an edit shows up immediately. Scoped to the SPA shell (`/`) and its assets
        (`/static/*`); the JSON API is untouched.
        """
        response = await call_next(request)
        if request.url.path == "/" or request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    return app
