"""SQLite access — connection-per-thread, WAL + busy_timeout (§6, §11).

The frozen §6 schema is created verbatim. Each thread (the worker thread and every
request handler) gets its own connection via thread-local storage; that, plus WAL and
busy_timeout, is what keeps the two-accessor case from throwing `database is locked`.
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

# §6 — FROZEN SPINE. Do not reshape; later phases only populate nullable columns.
SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    youtube_id      TEXT NOT NULL UNIQUE,
    source_url      TEXT NOT NULL,
    raw_title       TEXT NOT NULL,
    artist          TEXT,
    title           TEXT,
    album           TEXT,
    year            INTEGER,
    channel         TEXT,                     -- uploading channel/uploader (librarian hint + fallback artist)
    tags_cleaned    INTEGER NOT NULL DEFAULT 0,
    duration_sec    REAL,
    filepath        TEXT,
    audio_format    TEXT,
    audio_codec     TEXT,
    bitrate_kbps    INTEGER,
    bpm             REAL,
    loudness_lufs   REAL,
    loudness_done   INTEGER NOT NULL DEFAULT 0,
    art_done        INTEGER NOT NULL DEFAULT 0,
    fingerprint     TEXT,
    trim_start_sec  REAL,
    trim_end_sec    REAL,
    playlist_id     INTEGER,
    status          TEXT NOT NULL DEFAULT 'queued',
    attempts        INTEGER NOT NULL DEFAULT 0,
    error_msg       TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    -- R1 recommendation-engine signal (additive; the §6 spine above is untouched). `feedback` is
    -- the user's rating, `source_kind` tags provenance so downvotes/auditions stay off the device,
    -- and the rest are forward room for R2–R4 (characterization, candidate ranking) added in one
    -- migration pass so later phases only ever *populate* these, never re-migrate.
    feedback          INTEGER,                          -- -1 down / 1 up / 2 banger / NULL unrated
    reason_tags       TEXT,                             -- JSON array of quick chips
    notes             TEXT,                             -- free-text user notes
    genre             TEXT,
    subgenre          TEXT,
    mood              TEXT,
    lastfm_tags       TEXT,                             -- JSON array of crowd tags
    source_kind       TEXT NOT NULL DEFAULT 'manual',   -- manual | playlist | audition
    discovered_via    TEXT,                             -- provenance, e.g. lastfm:similar:Noisia
    candidate_score   REAL,
    preview_start_sec REAL,
    play_count        INTEGER NOT NULL DEFAULT 0,
    -- R2 idle-enrichment done-flags (mirror loudness_done/art_done): the LLM characterization
    -- pass and the Last.fm crowd-tag fetch each run once per track, keyed off these.
    chars_done        INTEGER NOT NULL DEFAULT 0,
    lastfm_done       INTEGER NOT NULL DEFAULT 0,
    -- Fuzzy/acoustic dedup (additive; the exact-tag `fingerprint` above stays the done-flag).
    -- `acoustid_fingerprint` holds the Chromaprint raw print (base64-packed uint32s) when the
    -- `fpcalc` binary is present — NULL when it is absent/short, so dedup degrades to tag-only.
    -- `dup_review` is the conservative flag-for-review: the id of an earlier track a *fuzzy* tag
    -- near-match suspects this is a re-upload of. The row stays `ready` (still synced) — a weak
    -- tag-only signal must never silently pull a track off the device the way an exact/acoustic
    -- collision does; a human confirms it.
    acoustid_fingerprint TEXT,
    dup_review        INTEGER,
    -- Roadmap #3 rating timestamps + recency decay (additive). `feedback_at` is the UTC-ISO instant
    -- the current `feedback` value was set/changed (NULL = unrated, or a rating from before this
    -- column existed). It is the recency signal the taste profile decays on — `updated_at` is NOT
    -- rating time (feedback never bumps it, or a device re-bake would fire), and `id` is only ingest
    -- order. The feedback endpoint stamps it WITHOUT bumping `updated_at`.
    feedback_at       TEXT,
    -- Roadmap #8 acoustic taste vector (additive). `audio_features` is the compact librosa content
    -- descriptor (JSON array of `pipeline._FEATURE_DIM` floats: MFCC + spectral-contrast + chroma +
    -- tempo) the nearest-centroid `acoustic_term` scores against — the content signal for candidates
    -- whose crowd metadata is empty. `features_done` is its idle-pass done-flag (mirrors
    -- loudness_done/chars_done): the worker computes the vector once per track from the same
    -- ffmpeg→WAV path BPM uses. Both nullable/0-default so existing rows backfill on the next idle
    -- sweep and the term simply stays 0 for a track until its vector exists.
    audio_features    TEXT,
    features_done     INTEGER NOT NULL DEFAULT 0,
    -- Roadmap #6 implicit preview telemetry (additive). The in-dashboard preview player used to throw
    -- its behaviour away; these record it, so an early skip is a (noisy) negative and a full listen a
    -- positive the user never had to click a thumb for. `play_count` is the R1-reserved column in the
    -- §6 block above — a played-through / long-dwell preview increments it; `skip_count` counts early
    -- skips; `listen_ms` is the cumulative milliseconds actually listened across all preview opens (its
    -- /(play_count+skip_count) mean is the "skipped 3× at 0:12" dwell the why-panel shows). Written
    -- ONLY by the `POST /api/tracks/{id}/play` beacon, which must NOT bump `updated_at` (a play bakes
    -- no audio). Both nullable — NULL is "no preview signal yet", kept distinct from 0.
    skip_count        INTEGER,
    listen_ms         INTEGER,
    FOREIGN KEY (playlist_id) REFERENCES playlists(id)
);
CREATE INDEX IF NOT EXISTS idx_tracks_status ON tracks(status);

CREATE TABLE IF NOT EXISTS playlists (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    youtube_playlist_id TEXT NOT NULL UNIQUE,
    name                TEXT,
    enabled             INTEGER NOT NULL DEFAULT 1,
    last_checked_at     TEXT
);

-- Phase 4 dashboard, additive (the §6 `tracks` spine is untouched). A general key/value store
-- for UI-editable knobs (currently the librarian system prompt) — all state stays in SQLite (§11).
CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Phase 4 dashboard, additive. BPM-band playlists the user builds in the dashboard; each is
-- written as an `.m3u` onto the device at sync time. Membership is frozen as a JSON array of
-- youtube_ids (the snapshot the user approved in the preview) — no join table. Distinct from
-- `playlists` above, which is the (future) YouTube-playlist *monitoring* source of truth.
CREATE TABLE IF NOT EXISTS saved_playlists (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    bpm_min     REAL NOT NULL,
    bpm_max     REAL NOT NULL,
    target_min  REAL NOT NULL,
    youtube_ids TEXT NOT NULL,                 -- JSON array of member youtube_ids
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL
);

-- R3 audition loop, additive. Caches a liked seed artist's Last.fm similar-artists list so a
-- refill doesn't re-hit the API for every seed every run. Keyed on the normalized artist name;
-- `similar` is a JSON array, `fetched_at` drives the `[discovery].cache_ttl_days` freshness check.
CREATE TABLE IF NOT EXISTS lastfm_similar_cache (
    artist     TEXT PRIMARY KEY,               -- normalized seed artist (lowercased)
    similar    TEXT NOT NULL,                  -- JSON array of similar artist names
    fetched_at TEXT NOT NULL
);

-- Roadmap #2 audition outcome ledger, additive (the §6 `tracks` spine is untouched; this mirrors
-- the `lastfm_similar_cache` CREATE-IF-NOT-EXISTS pattern). An **append-only** record of every
-- audition verdict, so the "is the recommender converting?" question survives the destructive
-- verdict paths: promotion NULLs `candidate_score` and a hard-delete removes the row entirely, so
-- without this table every verdict evaporates. Each row snapshots the provenance + the taste score
-- *at verdict time* (captured BEFORE promotion nulls it) so metrics are computable long after the
-- track row has moved on or been deleted. `track_id` is a soft reference (NOT a FK — the row it
-- points at may be hard-deleted). Verdict vocabulary: 'kept' (👍/🔥 promotion of an audition),
-- 'rejected' (👎 on an audition — stays as negative signal, off device), 'deleted' (hard-delete of
-- an *unrated* audition). Append-only means a later verdict change appends a new row rather than
-- mutating the old one (e.g. a 👎'd audition the user later 👍s writes a second 'kept' row); metrics
-- read the whole ledger. See `outcomes.py` for the write + read-side math.
CREATE TABLE IF NOT EXISTS audition_outcomes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    track_id        INTEGER,                   -- soft ref to tracks.id at verdict time (may be gone)
    artist          TEXT,                      -- snapshot (survives the track row's edit/delete)
    title           TEXT,                      -- snapshot
    discovered_via  TEXT,                      -- provenance snapshot, e.g. lastfm:similar:Noisia
    candidate_score REAL,                      -- taste score captured BEFORE promotion NULLs it
    verdict         TEXT NOT NULL,             -- 'kept' | 'rejected' | 'deleted'
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outcomes_created ON audition_outcomes(created_at);
"""


class Database:
    """Owns a db path and hands out one connection per accessing thread."""

    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self._local = threading.local()

    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            c = sqlite3.connect(self.db_path, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA busy_timeout=5000")
            c.execute("PRAGMA foreign_keys=ON")
            self._local.conn = c
        return c

    def init(self) -> None:
        """Create the §6 schema and apply additive forward-migrations. Idempotent."""
        conn = self.conn()
        conn.executescript(SCHEMA)
        self._migrate(conn)
        conn.commit()

    # Columns added to `tracks` after a DB was first created, in apply order. Each value is the
    # column definition appended to `ALTER TABLE tracks ADD COLUMN`. SQLite backfills existing
    # rows with the column's default (NULL when none), so every entry is non-destructive.
    _ADDED_COLUMNS = {
        "channel": "TEXT",                              # Phase 2 — uploader artist hint/fallback
        # R1 recommendation engine (mirror the spine block in SCHEMA above).
        "feedback": "INTEGER",
        "reason_tags": "TEXT",
        "notes": "TEXT",
        "genre": "TEXT",
        "subgenre": "TEXT",
        "mood": "TEXT",
        "lastfm_tags": "TEXT",
        "source_kind": "TEXT NOT NULL DEFAULT 'manual'",
        "discovered_via": "TEXT",
        "candidate_score": "REAL",
        "preview_start_sec": "REAL",
        "play_count": "INTEGER NOT NULL DEFAULT 0",
        # R2 idle-enrichment done-flags (characterization + Last.fm).
        "chars_done": "INTEGER NOT NULL DEFAULT 0",
        "lastfm_done": "INTEGER NOT NULL DEFAULT 0",
        # Fuzzy/acoustic dedup (see SCHEMA above). Both nullable — the exact-tag `fingerprint`
        # stays the dedup done-flag; these only ever get *populated* alongside it.
        "acoustid_fingerprint": "TEXT",
        "dup_review": "INTEGER",
        # Roadmap #3 rating recency (see SCHEMA above). Nullable — existing ratings backfill to NULL
        # (undated), which the taste decay treats as oldest (floor weight, never zero).
        "feedback_at": "TEXT",
        # Roadmap #8 acoustic taste vector (see SCHEMA above). Nullable/0-default — existing tracks
        # backfill their vector on the worker's next idle sweep; the term is inert until then.
        "audio_features": "TEXT",
        "features_done": "INTEGER NOT NULL DEFAULT 0",
        # Roadmap #6 implicit preview telemetry (see SCHEMA above). Both nullable — an existing row
        # backfills to NULL ("no preview signal yet"); the `play` beacon COALESCEs NULL→0 on write.
        # `play_count` is not here — it was reserved in the R1 block and is already migrated.
        "skip_count": "INTEGER",
        "listen_ms": "INTEGER",
    }

    @classmethod
    def _migrate(cls, conn: sqlite3.Connection) -> None:
        """Add columns introduced after a DB was first created.

        The §6 spine is frozen — features may not *reshape* it — but a strictly-additive
        nullable column matches the shape of every later-phase column already in the table.
        `CREATE TABLE IF NOT EXISTS` won't touch an existing table, so bring older DBs forward
        with a guarded `ALTER TABLE ... ADD COLUMN` (the one alteration SQLite does cheaply).
        """
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(tracks)")}
        for name, ddl in cls._ADDED_COLUMNS.items():
            if name not in cols:
                conn.execute(f"ALTER TABLE tracks ADD COLUMN {name} {ddl}")


def get_setting(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    """Read a `settings` value, returning `default` when the key is absent."""
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row is not None else default


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    """Upsert a `settings` value (committed)."""
    conn.execute(
        "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (key, value, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()
