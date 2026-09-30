"""Phone sync over WLAN — the device copy, mirrored to the phone by Syncthing.

The RUNPLAYER is mounted and reconciled on plug-in (`sync.main`). The phone instead gets a
*local staging dir* reconciled by the very same `sync_to_device` (mp3, loudness + trim baked,
reconcile deletions, `.m3u` playlists), and Syncthing — already paired with the phone — mirrors
that dir as a send-only folder whenever the phone is on the WLAN. No cable, no adb, no mount.

Runs as the service user (not root) on a systemd timer (`cadence-phone-sync.timer`); every run
is idempotent, so a quiet library costs a DB read and a directory stat. Exports are baked in a
sibling `<staging>.tmp` dir and moved in whole, so Syncthing never ships a half-written file.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path

from . import pipeline
from .config import Config, load_config
from .db import Database
from .sync import SyncResult, sync_to_device

log = logging.getLogger("cadence.phone_sync")


def tmp_dir_for(staging_dir: Path) -> Path:
    """The bake dir: a sibling of the staging dir (same FS for the atomic move, outside Syncthing)."""
    staging_dir = Path(staging_dir)
    return staging_dir.parent / f"{staging_dir.name}.tmp"


def run(db: Database, cfg: Config, *, export=pipeline.export_for_device) -> SyncResult | None:
    """Reconcile the phone staging dir under the phone's size cap; None when `[phone]` is off."""
    if not cfg.phone.enabled:
        log.info("phone sync disabled ([phone].enabled = false)")
        return None

    tmp = tmp_dir_for(cfg.phone.staging_dir)
    if tmp.exists():
        for leftover in tmp.iterdir():  # a bake interrupted by a stop/crash — never moved in
            leftover.unlink(missing_ok=True)

    # select_tracks reads the cap from [device]; hand it the phone's cap instead.
    phone_cfg = replace(cfg, device=replace(cfg.device, size_cap_gb=cfg.phone.size_cap_gb))
    return sync_to_device(db, phone_cfg, cfg.phone.staging_dir, export=export, tmp_dir=tmp)


def main() -> None:
    """systemd oneshot entry point (`cadence-phone-sync`)."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    cfg = load_config()
    result = run(Database(cfg.paths.db_path), cfg)
    if result is not None:
        log.info("phone sync result: %s", result.summary())


if __name__ == "__main__":
    main()
