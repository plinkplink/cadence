"""The single enqueue path (§11). Everything that creates a track goes through here.

`INSERT ... ON CONFLICT(youtube_id) DO NOTHING` then read the row back, so a repeat click
returns the existing row's status instead of creating a duplicate or a second download.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from .db import Database

# youtube_id is 11 chars of [A-Za-z0-9_-]. Cover watch?v=, youtu.be/, /embed/, /shorts/,
# music.youtube.com (same watch?v= form), and a bare id.
_ID = r"([A-Za-z0-9_-]{11})"
_PATTERNS = [
    re.compile(r"[?&]v=" + _ID),
    re.compile(r"youtu\.be/" + _ID),
    re.compile(r"/embed/" + _ID),
    re.compile(r"/shorts/" + _ID),
    re.compile(r"^" + _ID + r"$"),
]


def extract_youtube_id(url: str) -> str | None:
    url = (url or "").strip()
    for pat in _PATTERNS:
        m = pat.search(url)
        if m:
            return m.group(1)
    return None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def enqueue(
    db: Database,
    url: str,
    *,
    source_kind: str = "manual",
    discovered_via: str | None = None,
    artist: str | None = None,
    title: str | None = None,
    playlist_id: int | None = None,
) -> dict:
    """Insert a queued track for `url` (idempotent on youtube_id). Returns {id, status, youtube_id}.

    Does NOT touch any derived field — only the worker transitions status (§11).

    `source_kind`/`discovered_via` tag provenance: the R3 audition loop enqueues candidates with
    `source_kind='audition'` (so unrated ones stay off the device, §R1 sync rule) and a
    `discovered_via` trail (e.g. `lastfm:similar:Noisia`). They're set on INSERT only — a repeat
    enqueue of an existing track (`ON CONFLICT DO NOTHING`) keeps the row's original provenance, so
    a manual track re-surfaced by discovery is never silently demoted to an audition.

    `artist`/`title` **seed** the row when the caller already knows them — the discovery generator
    searched YouTube for a specific Last.fm `(artist, title)`, so feeding them in lets the worker
    skip its LLM title-parse (which often mangles the bare song titles of '– Topic' auto-uploads
    into an empty artist) and use the canonical names directly. Manual enqueue leaves them null and
    the LLM librarian derives them from the YouTube title as before.

    `playlist_id` links the row to the §6 `playlists` monitoring source (the playlist-monitor
    ingest path uses it for provenance). Set on INSERT only, like the other provenance fields — a
    track already in the library keeps its original link when a monitored playlist re-surfaces it.
    """
    youtube_id = extract_youtube_id(url)
    if youtube_id is None:
        raise ValueError(f"could not extract a YouTube id from URL: {url!r}")

    now = _utc_now_iso()
    conn = db.conn()
    conn.execute(
        """
        INSERT INTO tracks
            (youtube_id, source_url, raw_title, artist, title, source_kind, discovered_via,
             playlist_id, status, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)
        ON CONFLICT(youtube_id) DO NOTHING
        """,
        (youtube_id, url, "", (artist or "").strip() or None, (title or "").strip() or None,
         source_kind, discovered_via, playlist_id, now, now),
    )
    conn.commit()

    row = conn.execute(
        "SELECT id, status FROM tracks WHERE youtube_id = ?", (youtube_id,)
    ).fetchone()
    return {"id": row["id"], "status": row["status"], "youtube_id": youtube_id}
