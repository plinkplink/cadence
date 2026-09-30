"""Phase 4 device sync — the keystone that applies all the measure-only work (§8 P4, §11).

This is the *one* place the pipeline's deferred work lands on real media: the device copy
is where loudness gain (P2) and the silence-trim cut (P3) finally get baked in, where the
library's `{youtube_id}.ext` files get their FAT32-safe `Artist - Title.mp3` names from
cleaned tags, and where only `status='ready'` tracks are copied (never a blind rsync of the
library dir, which could grab a still-downloading file).

Layering, so the heavy logic stays unit-testable without a real device:
  - `sync_to_device(db, cfg, dest_dir)` reconciles an *already-mounted* directory to the set
    of ready tracks that fit under the size cap. The `export` seam is injected so the gate
    can run the real ffmpeg bake on a fixture against a temp dir.
  - `main()` is the systemd-oneshot entry point: this is a headless server with no desktop
    automounter, so it mounts `/dev/disk/by-label/<label>` itself, syncs, and unmounts —
    fully self-contained, no udisks. It runs as root (udev → systemd), so mount/umount work.

The DB is read-only here (the schema is frozen — no "synced" column), so this never
contends with the worker's writes; WAL lets the two coexist.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import pipeline
from .config import Config, load_config
from .db import Database
from .pipeline import PipelineError
from .playlist import played_seconds

log = logging.getLogger("cadence.sync")

# FAT32/VFAT forbids these in names; also strip control chars and trailing dots/spaces.
_FAT32_FORBIDDEN = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_DEVICE_EXT = ".mp3"  # v1 device format (§2 / [device].format); see pipeline.export_for_device
_M3U_EXT = ".m3u"     # BPM-band playlists land here, alongside the mp3s at the device root


@dataclass
class SyncResult:
    copied: list[str] = field(default_factory=list)      # names freshly exported to the device
    rebaked: list[str] = field(default_factory=list)     # re-exported because edited since last sync
    skipped: list[str] = field(default_factory=list)     # already present + unchanged (idempotent)
    deleted: list[str] = field(default_factory=list)     # removed from device (rotated/demoted)
    dropped_over_cap: list[str] = field(default_factory=list)  # ready but didn't fit under cap
    errors: list[str] = field(default_factory=list)      # per-track export failures (isolated)
    m3u_written: list[str] = field(default_factory=list)   # BPM-band playlist files written
    m3u_deleted: list[str] = field(default_factory=list)   # stale playlist files removed

    def summary(self) -> str:
        return (
            f"copied={len(self.copied)} rebaked={len(self.rebaked)} "
            f"skipped={len(self.skipped)} deleted={len(self.deleted)} "
            f"dropped_over_cap={len(self.dropped_over_cap)} errors={len(self.errors)} "
            f"m3u_written={len(self.m3u_written)} m3u_deleted={len(self.m3u_deleted)}"
        )


# ---- FAT32-safe naming (made HERE, from cleaned tags; §8 P4) -------------------


def fat32_safe_name(track: dict) -> str:
    """Build the device filename for a track: `Artist - Title.mp3`, FAT32-sanitized.

    Falls back to the `{youtube_id}.mp3` library name when tags never cleaned
    (`tags_cleaned=0` or missing artist/title) — the one stable identifier we always have.
    """
    if track.get("tags_cleaned") and track.get("artist") and track.get("title"):
        base = f"{track['artist']} - {track['title']}"
    else:
        base = str(track["youtube_id"])
    return _sanitize(base) + _DEVICE_EXT


def _sanitize(name: str) -> str:
    """Fold to ASCII, drop FAT32-illegal chars, collapse whitespace, bound the length."""
    # NFKD→ascii keeps accented titles legible on a player that only renders ASCII.
    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    name = _FAT32_FORBIDDEN.sub("", name)
    name = re.sub(r"\s+", " ", name).strip().strip(".")
    # FAT32's 255-char limit is generous, but cap the *base* well under it to leave room for
    # the extension and a disambiguating ` [id]` suffix on a collision.
    return (name[:120].strip() or "track")


# ---- track selection + size-cap rotation ---------------------------------------


def _bitrate_bps(cfg: Config) -> int:
    """Parse `[download].mp3_bitrate` (e.g. "256k") to bits/sec for size estimation."""
    raw = cfg.download.mp3_bitrate.strip().lower().rstrip("k")
    try:
        return int(float(raw) * 1000)
    except ValueError:
        return 256_000


def _est_bytes(track: dict, cfg: Config) -> int:
    """Estimate the exported mp3 size from the *played* (post-trim) duration × bitrate."""
    start, end = track.get("trim_start_sec"), track.get("trim_end_sec")
    if start is not None and end is not None and end > start:
        played = end - start
    else:
        played = track.get("duration_sec") or 0.0
    return int(played * _bitrate_bps(cfg) / 8)


def select_tracks(db: Database, cfg: Config) -> tuple[list[dict], list[dict]]:
    """Return `(keep, dropped)` ready tracks, greedily filling the size cap.

    Only `status='ready'` is eligible — `duplicate`/`error`/`queued`/in-flight rows are
    excluded by the query, so a still-downloading file can never be picked up. Two R1 signals
    also keep tracks off the device while leaving the library row intact: a **downvote**
    (`feedback = -1`, retained as permanent negative signal for the recommender) and an
    **unrated audition** (`source_kind = 'audition'`, vetted at the desk before it can sync).
    Members of any enabled BPM-band playlist are kept *first* (so a band's `.m3u` never
    references a file the cap rotated out from under it), then the remaining cap is filled
    newest-first. When the set exceeds `[device].size_cap_gb`, the *oldest* non-member tracks
    rotate out; sizes are estimated from duration so we never have to encode-then-discard.
    """
    rows = db.conn().execute(
        "SELECT id, youtube_id, filepath, artist, title, tags_cleaned, duration_sec, "
        "trim_start_sec, trim_end_sec, created_at, updated_at FROM tracks "
        "WHERE status = 'ready' AND filepath IS NOT NULL "
        "AND feedback IS NOT -1 AND source_kind != 'audition' "
        "ORDER BY created_at DESC, id DESC"
    ).fetchall()

    members = playlist_member_ids(db)
    # Playlist members first (still newest-first within the priority group), then everything else.
    ordered = sorted(
        (dict(r) for r in rows),
        key=lambda t: 0 if t["youtube_id"] in members else 1,
    )  # stable sort preserves the query's newest-first order within each group

    cap_bytes = int(cfg.device.size_cap_gb * 1_000_000_000)
    keep: list[dict] = []
    dropped: list[dict] = []
    used = 0
    for track in ordered:
        size = _est_bytes(track, cfg)
        if used + size <= cap_bytes:
            keep.append(track)
            used += size
        else:
            dropped.append(track)
    return keep, dropped


def projected_device_bytes(db: Database, cfg: Config) -> int:
    """Estimated bytes the device would hold after a sync now: the kept set's mp3 estimates.

    The dashboard's "device used" figure — we can't read the unplugged/unmounted player, so we
    project from the same selection + size estimate the sync itself uses (`select_tracks` keep
    set × `_est_bytes`). Always ≤ `[device].size_cap_gb`.
    """
    keep, _ = select_tracks(db, cfg)
    return sum(_est_bytes(t, cfg) for t in keep)


def playlist_member_ids(db: Database) -> set[str]:
    """Union of youtube_ids across all *enabled* saved BPM-band playlists."""
    members: set[str] = set()
    for row in db.conn().execute("SELECT youtube_ids FROM saved_playlists WHERE enabled = 1"):
        try:
            members.update(json.loads(row["youtube_ids"]))
        except (json.JSONDecodeError, TypeError):
            continue  # a malformed membership row shouldn't sink the sync
    return members


def _resolve_names(keep: list[dict]) -> dict[str, dict]:
    """Map device filename → track, disambiguating collisions with a ` [youtube_id]` suffix.

    Two distinct tracks can clean to the same `Artist - Title`; appending the always-unique
    youtube_id keeps both on the device deterministically (same track → same name every sync).
    """
    by_name: dict[str, dict] = {}
    for track in keep:
        name = fat32_safe_name(track)
        if name in by_name and by_name[name]["youtube_id"] != track["youtube_id"]:
            stem, ext = name[: -len(_DEVICE_EXT)], _DEVICE_EXT
            name = f"{stem} [{track['youtube_id']}]{ext}"
        by_name[name] = track
    return by_name


# ---- staleness: has the row been edited since the device copy was baked? --------


# FAT32 stores mtime at 2-second granularity, so require the edit to be *clearly* newer than the
# device file before re-baking — otherwise rounding could trigger a needless re-encode every sync.
_STALE_EPS_S = 2.0


def _is_stale(device_file: Path, updated_at: str | None) -> bool:
    """True if the track row changed after its device copy was written (⇒ re-bake on this sync).

    Compares the row's `updated_at` (bumped by any trim/tag/art edit) to the device file's mtime.
    Any parse/stat error → treat as fresh (don't churn): a malformed timestamp shouldn't cause a
    re-encode storm. This is what makes a *post-sync* manual trim take effect automatically on the
    next sync, instead of being masked by filename-idempotency.
    """
    if not updated_at:
        return False
    try:
        edited = datetime.fromisoformat(updated_at).timestamp()
        written = device_file.stat().st_mtime
    except (ValueError, OSError):
        return False
    return edited > written + _STALE_EPS_S


# ---- reconcile an already-mounted directory to the desired set -----------------


def sync_to_device(
    db: Database, cfg: Config, dest_dir: Path, *,
    export=pipeline.export_for_device, tmp_dir: Path | None = None,
) -> SyncResult:
    """Make `dest_dir` (an already-mounted device) hold exactly the kept ready tracks.

    Reconcile, not append: export tracks that are missing, **re-bake those edited since their
    device copy was written** (a trim/tag/art change bumps the row's `updated_at` past the file's
    mtime — see `_is_stale`), leave unchanged present files untouched (idempotent — no wasted
    re-encode on every plug-in), and delete device files no longer in the kept set (rotated out,
    demoted to duplicate, or deleted from the library). A single track's export failure is
    isolated, logged, and recorded — it never aborts the rest of the sync.

    `tmp_dir` (same filesystem as `dest_dir`): bake each file there and move it in whole, so a
    watcher on `dest_dir` (the phone's Syncthing folder) never sees a half-written mp3.
    """
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    if tmp_dir is not None:
        tmp_dir = Path(tmp_dir)
        tmp_dir.mkdir(parents=True, exist_ok=True)

    keep, dropped = select_tracks(db, cfg)
    desired = _resolve_names(keep)
    result = SyncResult(dropped_over_cap=[d["youtube_id"] for d in dropped])

    existing = {p.name for p in dest_dir.glob(f"*{_DEVICE_EXT}")}

    # Remove anything on the device that isn't in the desired set (rotation / demotion / delete).
    for name in existing - set(desired):
        try:
            (dest_dir / name).unlink()
            result.deleted.append(name)
        except OSError as e:
            result.errors.append(f"delete {name}: {e}")
            log.warning("could not delete %s from device: %s", name, e)

    # Export the missing ones; re-bake the edited ones; skip the unchanged-present ones.
    for name, track in desired.items():
        present = name in existing
        if present and not _is_stale(dest_dir / name, track["updated_at"]):
            result.skipped.append(name)
            continue
        src = Path(track["filepath"])
        if not src.exists():
            result.errors.append(f"{track['youtube_id']}: source file missing ({src})")
            log.warning("track %s source file missing: %s", track["youtube_id"], src)
            continue
        out = (tmp_dir or dest_dir) / name
        try:
            export(
                src, out, cfg,
                trim_start_sec=track["trim_start_sec"],
                trim_end_sec=track["trim_end_sec"],
            )
            if tmp_dir is not None:
                out.replace(dest_dir / name)
            (result.rebaked if present else result.copied).append(name)
            log.info("%s %s -> %s", "re-baked" if present else "exported",
                     track["youtube_id"], name)
        except (PipelineError, OSError) as e:  # OSError: the tmp → dest move
            result.errors.append(f"{track['youtube_id']}: {e}")
            log.warning("export failed for %s: %s", track["youtube_id"], e)

    # Write/reconcile the BPM-band playlist `.m3u` files from the kept set's device names.
    _reconcile_playlists(db, dest_dir, desired, result)

    log.info("device sync complete: %s", result.summary())
    return result


# ---- BPM-band playlist `.m3u` files (written from the kept set's device names) --


def _reconcile_playlists(db: Database, dest_dir: Path, desired: dict[str, dict], result: SyncResult) -> None:
    """Make `dest_dir` hold one `.m3u` per enabled saved playlist; remove stale ones.

    Each playlist's frozen member youtube_ids are mapped to the device filenames just resolved
    for this sync (`desired`), so an `.m3u` only ever references files actually on the device —
    a member rotated out by the cap, demoted, or deleted is simply omitted. Like the mp3s this
    is a reconcile: playlist files no longer backed by an enabled row are deleted.
    """
    by_youtube_id = {track["youtube_id"]: name for name, track in desired.items()}

    rows = db.conn().execute(
        "SELECT id, name, youtube_ids FROM saved_playlists WHERE enabled = 1 ORDER BY id"
    ).fetchall()

    wanted: dict[str, str] = {}  # m3u filename -> file contents
    used_names: set[str] = set()
    for row in rows:
        try:
            member_ids = json.loads(row["youtube_ids"])
        except (json.JSONDecodeError, TypeError):
            continue
        fname = _m3u_name(row["name"], row["id"], used_names)
        used_names.add(fname)
        wanted[fname] = _m3u_body(member_ids, desired, by_youtube_id)

    existing = {p.name for p in dest_dir.glob(f"*{_M3U_EXT}")}
    for name in existing - set(wanted):
        try:
            (dest_dir / name).unlink()
            result.m3u_deleted.append(name)
        except OSError as e:
            result.errors.append(f"delete playlist {name}: {e}")
            log.warning("could not delete playlist %s from device: %s", name, e)

    for fname, body in wanted.items():
        try:
            (dest_dir / fname).write_text(body, encoding="utf-8")
            result.m3u_written.append(fname)
            log.info("wrote playlist %s", fname)
        except OSError as e:
            result.errors.append(f"write playlist {fname}: {e}")
            log.warning("could not write playlist %s: %s", fname, e)


def _m3u_name(name: str, playlist_id: int, used: set[str]) -> str:
    """A FAT32-safe `.m3u` filename for a playlist, disambiguated by id on a name collision."""
    base = _sanitize(name or f"playlist-{playlist_id}")
    fname = base + _M3U_EXT
    if fname in used:
        fname = f"{base} [{playlist_id}]{_M3U_EXT}"
    return fname


def _m3u_body(member_ids: list, desired: dict[str, dict], by_youtube_id: dict[str, str]) -> str:
    """Render an Extended-M3U listing the members present on the device, in saved order."""
    lines = ["#EXTM3U"]
    for yid in member_ids:
        fname = by_youtube_id.get(yid)
        if fname is None:
            continue  # member not on the device this sync (rotated/demoted/deleted) — skip
        track = desired[fname]
        secs = int(round(played_seconds(track)))
        label = _track_label(track)
        lines.append(f"#EXTINF:{secs},{label}")
        lines.append(fname)
    return "\n".join(lines) + "\n"


def _track_label(track: dict) -> str:
    """`Artist - Title` for the EXTINF line, falling back to the youtube_id when tags are absent."""
    if track.get("artist") and track.get("title"):
        return f"{track['artist']} - {track['title']}"
    return str(track["youtube_id"])


# ---- the self-contained systemd-oneshot entry point ----------------------------


def _run_root(cmd: list[str]) -> None:
    """Run a privileged mount-helper command, raising PipelineError with stderr on failure."""
    import subprocess

    try:
        subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=120)
    except subprocess.CalledProcessError as e:
        raise PipelineError(f"{' '.join(cmd)} failed (exit {e.returncode}): {e.stderr.strip()}") from e
    except FileNotFoundError as e:
        raise PipelineError(f"binary not found: {cmd[0]}") from e


def main() -> None:
    """udev → systemd oneshot entry point (`cadence-sync`). Runs as root.

    Mounts the RUNPLAYER device by label, reconciles it to the ready library, and unmounts —
    no automounter involved. The unmount runs in a `finally` so a sync error still releases
    the device cleanly.
    """
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    cfg = load_config()
    db = Database(cfg.paths.db_path)

    dev = f"/dev/disk/by-label/{cfg.device.label}"
    mount_point = Path(cfg.device.mount_point)
    mount_point.mkdir(parents=True, exist_ok=True)

    log.info("mounting %s at %s", dev, mount_point)
    _run_root(["mount", "-t", "vfat", dev, str(mount_point)])
    try:
        result = sync_to_device(db, cfg, mount_point)
        log.info("sync result: %s", result.summary())
    finally:
        _run_root(["sync"])  # flush page cache before pulling the FS out from under it
        _run_root(["umount", str(mount_point)])
        log.info("unmounted %s", mount_point)


if __name__ == "__main__":
    main()
