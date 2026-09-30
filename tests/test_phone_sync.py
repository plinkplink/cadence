"""Phone sync (WLAN, via Syncthing) — DEFAULT suite.

The phone path reuses `sync.sync_to_device` against a local staging dir that Syncthing mirrors to
the phone. What's new and asserted here:
  - `[phone]` config parses, and is disabled by default (a config without the section still loads),
  - with `tmp_dir`, exports are baked outside the synced dir and moved in whole, so Syncthing
    never ships a half-written mp3,
  - `phone_sync.run` uses the phone's own size cap, not the RUNPLAYER's, and clears leftover temp
    files from an interrupted run,
  - a disabled `[phone]` is a no-op.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from cadence import phone_sync, sync
from cadence.config import Config, Phone, load_config
from cadence.db import Database

from test_sync import _fake_export, _insert_ready, _stub_library_file


def _phone_cfg(cfg: Config, tmp_path: Path, *, size_cap_gb: float = 60, enabled: bool = True) -> Config:
    return replace(cfg, phone=Phone(enabled=enabled, staging_dir=tmp_path / "phone",
                                     size_cap_gb=size_cap_gb))


def test_phone_config_defaults_to_disabled(cfg):
    assert cfg.phone.enabled is False
    assert cfg.phone.staging_dir == cfg.paths.library_dir.parent / "phone"


def test_phone_config_parses(tmp_path, cfg):
    path = tmp_path / "config.toml"
    path.write_text(path.read_text() + f"""
[phone]
enabled     = true
staging_dir = "{tmp_path / 'stage'}"
size_cap_gb = 100
""")
    loaded = load_config(path)
    assert loaded.phone == Phone(enabled=True, staging_dir=tmp_path / "stage", size_cap_gb=100.0)


def test_sync_with_tmp_dir_bakes_outside_dest_then_moves_in(db, cfg, tmp_path):
    _insert_ready(db, youtube_id="songaaaaaaa", filepath=_stub_library_file(tmp_path, "s.opus"),
                  created_at="2026-01-01", artist="Parov Stelar", title="Booty Swing")
    dest, tmp = tmp_path / "phone", tmp_path / "phone.tmp"
    baked_in: list[Path] = []

    def _export(src, out, cfg, *, trim_start_sec=None, trim_end_sec=None):
        baked_in.append(Path(out).parent)
        Path(out).write_bytes(b"\x00" * 8)

    r = sync.sync_to_device(db, cfg, dest, export=_export, tmp_dir=tmp)
    assert r.copied == ["Parov Stelar - Booty Swing.mp3"]
    assert baked_in == [tmp]  # never written inside the Syncthing-watched dir
    assert (dest / "Parov Stelar - Booty Swing.mp3").exists()
    assert list(tmp.iterdir()) == []


def test_run_uses_phone_size_cap(db, cfg, tmp_path):
    # Two 100s tracks @256k ≈ 3.2 MB each. The RUNPLAYER cap (60 GB) would fit both; the
    # phone's 5 MB cap fits only the newer one — proving run() applies [phone].size_cap_gb.
    _insert_ready(db, youtube_id="olderaaaaaa", filepath=_stub_library_file(tmp_path, "o.opus"),
                  created_at="2026-01-01", artist="A", title="Older")
    _insert_ready(db, youtube_id="newerbbbbbb", filepath=_stub_library_file(tmp_path, "n.opus"),
                  created_at="2026-03-01", artist="B", title="Newer")
    pcfg = _phone_cfg(cfg, tmp_path, size_cap_gb=0.005)

    r = phone_sync.run(db, pcfg, export=_fake_export([]))
    assert r.copied == ["B - Newer.mp3"]
    assert r.dropped_over_cap == ["olderaaaaaa"]


def test_run_clears_leftover_temp_files(db, cfg, tmp_path):
    pcfg = _phone_cfg(cfg, tmp_path)
    tmp = phone_sync.tmp_dir_for(pcfg.phone.staging_dir)
    tmp.mkdir(parents=True)
    (tmp / "half-baked.mp3").write_bytes(b"\x00")

    phone_sync.run(db, pcfg, export=_fake_export([]))
    assert list(tmp.iterdir()) == []


def test_run_is_noop_when_disabled(db, cfg, tmp_path):
    _insert_ready(db, youtube_id="songaaaaaaa", filepath=_stub_library_file(tmp_path, "s.opus"),
                  created_at="2026-01-01")
    pcfg = _phone_cfg(cfg, tmp_path, enabled=False)

    assert phone_sync.run(db, pcfg, export=_fake_export([])) is None
    assert not pcfg.phone.staging_dir.exists()
