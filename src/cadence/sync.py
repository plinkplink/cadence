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

import logging
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from . import pipeline
from .config import Config, load_config
from .db import Database
from .pipeline import PipelineError

log = logging.getLogger("cadence.sync")

# FAT32/VFAT forbids these in names; also strip control chars and trailing dots/spaces.
_FAT32_FORBIDDEN = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_DEVICE_EXT = ".mp3"  # v1 device format (§2 / [device].format); see pipeline.export_for_device


@dataclass
class SyncResult:
    copied: list[str] = field(default_factory=list)      # names freshly exported to the device
    skipped: list[str] = field(default_factory=list)     # already present (idempotent)
    deleted: list[str] = field(default_factory=list)     # removed from device (rotated/demoted)
    dropped_over_cap: list[str] = field(default_factory=list)  # ready but didn't fit under cap
    errors: list[str] = field(default_factory=list)      # per-track export failures (isolated)

    def summary(self) -> str:
        return (
            f"copied={len(self.copied)} skipped={len(self.skipped)} "
            f"deleted={len(self.deleted)} dropped_over_cap={len(self.dropped_over_cap)} "
            f"errors={len(self.errors)}"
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
    """Return `(keep, dropped)` ready tracks, newest first, greedily filling the size cap.

    Only `status='ready'` is eligible — `duplicate`/`error`/`queued`/in-flight rows are
    excluded by the query, so a still-downloading file can never be picked up. When the ready
    set exceeds `[device].size_cap_gb`, the *oldest* tracks are rotated out (we keep newest by
    `created_at`); sizes are estimated from duration so we never have to encode-then-discard.
    """
    rows = db.conn().execute(
        "SELECT id, youtube_id, filepath, artist, title, tags_cleaned, duration_sec, "
        "trim_start_sec, trim_end_sec, created_at FROM tracks "
        "WHERE status = 'ready' AND filepath IS NOT NULL "
        "ORDER BY created_at DESC, id DESC"
    ).fetchall()

    cap_bytes = int(cfg.device.size_cap_gb * 1_000_000_000)
    keep: list[dict] = []
    dropped: list[dict] = []
    used = 0
    for row in rows:
        track = dict(row)
        size = _est_bytes(track, cfg)
        if used + size <= cap_bytes:
            keep.append(track)
            used += size
        else:
            dropped.append(track)
    return keep, dropped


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


# ---- reconcile an already-mounted directory to the desired set -----------------


def sync_to_device(db: Database, cfg: Config, dest_dir: Path, *, export=pipeline.export_for_device) -> SyncResult:
    """Make `dest_dir` (an already-mounted device) hold exactly the kept ready tracks.

    Reconcile, not append: export tracks that are missing, leave present ones untouched
    (idempotent — same name ⇒ already baked; re-baking on every plug-in would be wasteful),
    and delete device files no longer in the kept set (rotated out, demoted to duplicate, or
    deleted from the library). A single track's export failure is isolated, logged, and
    recorded — it never aborts the rest of the sync.
    """
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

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

    # Export the missing ones; skip those already present.
    for name, track in desired.items():
        if name in existing:
            result.skipped.append(name)
            continue
        src = Path(track["filepath"])
        if not src.exists():
            result.errors.append(f"{track['youtube_id']}: source file missing ({src})")
            log.warning("track %s source file missing: %s", track["youtube_id"], src)
            continue
        try:
            export(
                src, dest_dir / name, cfg,
                trim_start_sec=track["trim_start_sec"],
                trim_end_sec=track["trim_end_sec"],
            )
            result.copied.append(name)
            log.info("exported %s -> %s", track["youtube_id"], name)
        except PipelineError as e:
            result.errors.append(f"{track['youtube_id']}: {e}")
            log.warning("export failed for %s: %s", track["youtube_id"], e)

    log.info("device sync complete: %s", result.summary())
    return result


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
