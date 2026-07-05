"""Playlist monitoring — the last Phase 4 leftover (§8 P4, "my #5: own playlists only").

Periodically diff each *enabled* YouTube playlist against the yt-dlp `--download-archive`
(`var/archive.txt`) and re-enqueue the delta — the videos the user has added to a playlist they
own but that aren't in the library yet — through the single enqueue path (§11). No second insert
path, no new download logic: `pipeline.expand_playlist` (already used by `/enqueue_playlist`) lists
the playlist ids flat, and `enqueue()` handles the rest.

Source of truth is the §6-reserved `playlists` table (distinct from `saved_playlists`, the BPM-band
membership store). Each row's `last_checked_at` is the persistent cooldown stamp: a playlist is
re-expanded only once `interval_sec` has elapsed since its last check, so the worker idle-pass can
call `check_playlists` freely without hammering yt-dlp. The stamp is written *before* the expand
(the "dry-run backstop", mirroring the R3 refill cooldown) so a transient expand failure still holds
off the next attempt for a full interval rather than retrying every idle pass.

Monitored-playlist tracks are ordinary `source_kind='manual'` ingest (the user's own playlists, not
auditions), tagged with `playlist_id` for provenance. Idempotency rests on two backstops: the
archive diff skips ids already downloaded, and `enqueue`'s `ON CONFLICT(youtube_id) DO NOTHING`
means even an in-flight (not-yet-archived) id is never duplicated.
"""

from __future__ import annotations

import logging
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import pipeline
from .config import Config
from .db import Database
from .enqueue import enqueue, extract_youtube_id

log = logging.getLogger("cadence.monitor")

# A YouTube playlist id: the `list=` query param, or a bare id. Playlist ids are [A-Za-z0-9_-] and
# longer than a video id (PL…, OL…, RD…, UU…, LL…, FL…), so accept any such token.
_LIST_PARAM = re.compile(r"[?&]list=([A-Za-z0-9_-]+)")
_BARE_ID = re.compile(r"^[A-Za-z0-9_-]{13,}$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def extract_playlist_id(url: str) -> str | None:
    """Pull the playlist id from a playlist/watch URL (`…list=<id>`) or a bare id, else None."""
    url = (url or "").strip()
    m = _LIST_PARAM.search(url)
    if m:
        return m.group(1)
    return url if _BARE_ID.match(url) else None


def playlist_url(playlist_id: str) -> str:
    """The canonical playlist URL for `expand_playlist` (metadata-only, `--flat-playlist`)."""
    return f"https://www.youtube.com/playlist?list={playlist_id}"


def read_archive_ids(archive_path: Path | str) -> set[str]:
    """The set of video ids in the yt-dlp download-archive (`<extractor> <id>` per line).

    The last whitespace-token of each line is the id (matches `app._remove_archive_line`). A
    missing/unreadable archive is simply an empty set — nothing has been downloaded yet, so the
    whole playlist counts as delta on the first run."""
    try:
        text = Path(archive_path).read_text(encoding="utf-8")
    except OSError:
        return set()
    ids: set[str] = set()
    for line in text.splitlines():
        parts = line.split()
        if parts:
            ids.add(parts[-1])
    return ids


# ---- monitored-playlist CRUD (the `playlists` table; dashboard-writable) ----


def add_playlist(db: Database, playlist_id: str, name: str | None = None) -> dict:
    """Register (or re-enable) a monitored playlist by its YouTube playlist id. Idempotent.

    A repeat add of an existing id refreshes the name (when given) and re-enables it, rather than
    erroring — the natural "I want to watch this again" gesture. Returns the stored row."""
    conn = db.conn()
    conn.execute(
        "INSERT INTO playlists (youtube_playlist_id, name, enabled) VALUES (?, ?, 1) "
        "ON CONFLICT(youtube_playlist_id) DO UPDATE SET "
        "  name = COALESCE(excluded.name, playlists.name), enabled = 1",
        (playlist_id, name),
    )
    conn.commit()
    row = conn.execute(
        "SELECT id, youtube_playlist_id, name, enabled, last_checked_at FROM playlists "
        "WHERE youtube_playlist_id = ?",
        (playlist_id,),
    ).fetchone()
    return dict(row)


def list_playlists(db: Database) -> list[dict]:
    """All monitored playlists, newest-registered first."""
    rows = db.conn().execute(
        "SELECT id, youtube_playlist_id, name, enabled, last_checked_at FROM playlists "
        "ORDER BY id DESC"
    ).fetchall()
    return [dict(r) for r in rows]


def set_enabled(db: Database, playlist_id: int, enabled: bool) -> bool:
    """Flip a monitored playlist's `enabled` gate. Returns False when the id is unknown."""
    conn = db.conn()
    cur = conn.execute(
        "UPDATE playlists SET enabled = ? WHERE id = ?", (1 if enabled else 0, playlist_id)
    )
    conn.commit()
    return cur.rowcount > 0


def delete_playlist(db: Database, playlist_id: int) -> bool:
    """Remove a monitored playlist. Returns False when the id is unknown.

    Any library tracks linked to it keep living in the library — we only null their `playlist_id`
    first so the FK (`foreign_keys=ON`) doesn't block the delete. The tracks themselves are the
    user's, independent of whether we still watch the source playlist."""
    conn = db.conn()
    conn.execute("UPDATE tracks SET playlist_id = NULL WHERE playlist_id = ?", (playlist_id,))
    cur = conn.execute("DELETE FROM playlists WHERE id = ?", (playlist_id,))
    conn.commit()
    return cur.rowcount > 0


# ---- the monitoring pass ----------------------------------------------------


@dataclass
class MonitorResult:
    """What one monitoring pass did, surfaced by the API and logged by the worker."""
    checked: int = 0        # playlists that were due and expanded this pass
    enqueued: int = 0       # new tracks created across all checked playlists
    skipped: int = 0        # playlist entries already in the archive (or unparseable)

    def as_dict(self) -> dict:
        return asdict(self)


def _due_playlists(conn, interval_sec: float, now: datetime, force: bool) -> list[dict]:
    """Enabled playlists to check this pass. Normally those whose cooldown has elapsed (never
    checked, or `last_checked_at` older than `interval_sec`); with `force`, every enabled one
    (the manual "check now" button). ISO-8601 UTC strings sort lexically, so a string compare is
    the cutoff."""
    if force:
        rows = conn.execute(
            "SELECT id, youtube_playlist_id, name, last_checked_at FROM playlists "
            "WHERE enabled = 1 ORDER BY id"
        ).fetchall()
    else:
        cutoff = (now - timedelta(seconds=interval_sec)).isoformat()
        rows = conn.execute(
            "SELECT id, youtube_playlist_id, name, last_checked_at FROM playlists "
            "WHERE enabled = 1 AND (last_checked_at IS NULL OR last_checked_at < ?) "
            "ORDER BY id",
            (cutoff,),
        ).fetchall()
    return [dict(r) for r in rows]


def check_playlists(
    db: Database,
    cfg: Config,
    *,
    expand=pipeline.expand_playlist,
    now: datetime | None = None,
    force: bool = False,
) -> MonitorResult:
    """Diff every *due* enabled playlist against the archive and enqueue the delta. Idempotent.

    No-ops (returns zeros) unless monitoring is enabled. For each due playlist the `last_checked_at`
    stamp is written up front (so a failed/dry expand still cools down for a full interval), then the
    playlist is expanded flat and each entry not already in the archive is enqueued as ordinary
    `source_kind='manual'` ingest linked by `playlist_id`. `expand` is injected so the default test
    suite stays offline. `force` (the manual button) ignores the per-playlist cooldown but still
    stamps the real `now`, so the automatic cadence resumes cleanly afterwards."""
    result = MonitorResult()
    if not cfg.monitor.enabled:
        return result

    now = now or datetime.now(timezone.utc)
    conn = db.conn()
    due = _due_playlists(conn, cfg.monitor.interval_sec, now, force)
    if not due:
        return result

    archive_ids = read_archive_ids(cfg.download.yt_dlp_archive)
    stamp = now.isoformat()
    for pl in due:
        # Stamp before expanding: the dry-run backstop. A transient expand failure then holds off
        # the retry for a full interval instead of re-firing every idle pass (same shape as the R3
        # refill cooldown, which stamps before the run).
        conn.execute(
            "UPDATE playlists SET last_checked_at = ? WHERE id = ?", (stamp, pl["id"])
        )
        conn.commit()
        result.checked += 1
        try:
            urls = expand(playlist_url(pl["youtube_playlist_id"]), cfg)
        except pipeline.PipelineError as e:
            log.warning("playlist %s expand failed (will retry next interval): %s",
                        pl["youtube_playlist_id"], e)
            continue
        for url in urls:
            vid = extract_youtube_id(url)
            if not vid or vid in archive_ids:
                result.skipped += 1
                continue
            try:
                enqueue(db, url, source_kind="manual", playlist_id=pl["id"])
            except ValueError:
                result.skipped += 1
                continue
            # Guard against the same id appearing twice in one pass (across playlists / a playlist
            # listing a video twice). `enqueue` is already idempotent, but this keeps the count true.
            archive_ids.add(vid)
            result.enqueued += 1

    log.info("playlist monitor: %s", result.as_dict())
    return result
