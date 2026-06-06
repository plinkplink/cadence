"""Phase 4 verification gate (a) — DEFAULT suite for device sync (Cadence.md §8 P4).

Deterministic, mirroring the Phase 1–3 split. The real *local DSP* runs — a genuine ffmpeg
bake of the committed fixture proves the trim cut + transcode actually happen — while the
reconcile/selection logic is exercised against a temp dir with an injected fake export (no
mounting, no real device). Asserts:
  - FAT32-safe `Artist - Title.mp3` names, with a `youtube_id` fallback when tags never cleaned,
  - the export bake applies the trim window and transcodes to mp3,
  - only `status='ready'` tracks are copied (duplicate/queued/in-flight excluded),
  - the size cap rotates the *oldest* ready tracks out,
  - sync is idempotent (present files skipped) and reconciles deletions (rotated/demoted files removed).
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from cadence import sync
from cadence.config import Config
from cadence.db import Database

FIXTURE_AUDIO = Path(__file__).parent / "fixtures" / "sample.opus"


# ---- helpers -----------------------------------------------------------------


def _insert_ready(
    db: Database,
    *,
    youtube_id: str,
    filepath: str,
    created_at: str,
    artist: str | None = "Artist",
    title: str | None = "Title",
    tags_cleaned: int = 1,
    duration_sec: float = 100.0,
    trim_start_sec: float | None = 0.0,
    trim_end_sec: float | None = 100.0,
    status: str = "ready",
    feedback: int | None = None,
    source_kind: str = "manual",
) -> int:
    conn = db.conn()
    cur = conn.execute(
        "INSERT INTO tracks (youtube_id, source_url, raw_title, artist, title, tags_cleaned, "
        "duration_sec, filepath, trim_start_sec, trim_end_sec, status, feedback, source_kind, "
        "created_at, updated_at) "
        "VALUES (?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (youtube_id, f"https://youtu.be/{youtube_id}", artist, title, tags_cleaned,
         duration_sec, filepath, trim_start_sec, trim_end_sec, status, feedback, source_kind,
         created_at, created_at),
    )
    conn.commit()
    return cur.lastrowid


def _stub_library_file(tmp_path: Path, name: str) -> str:
    """A dummy library file that merely needs to exist (the real export is faked)."""
    p = tmp_path / "library" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\x00" * 16)
    return str(p)


def _fake_export(written: list[str]):
    """An injected export seam: records the dest and writes a small stand-in file."""
    def _export(src, dest, cfg, *, trim_start_sec=None, trim_end_sec=None):
        Path(dest).write_bytes(b"\x00" * 8)
        written.append(Path(dest).name)
    return _export


def _device_cfg(cfg: Config, *, size_cap_gb: float) -> Config:
    return replace(cfg, device=replace(cfg.device, size_cap_gb=size_cap_gb))


# ---- FAT32-safe naming -------------------------------------------------------


def test_fat32_safe_name_from_clean_tags():
    name = sync.fat32_safe_name(
        {"tags_cleaned": 1, "artist": "AC/DC", "title": 'Back: In "Black"?', "youtube_id": "abc12345678"}
    )
    assert name.endswith(".mp3")
    assert not (set(name) & set('<>:"/\\|?*'))   # no FAT32-illegal chars survive
    assert name == "ACDC - Back In Black.mp3"


def test_fat32_safe_name_folds_accents():
    name = sync.fat32_safe_name(
        {"tags_cleaned": 1, "artist": "Beyoncé", "title": "Déjà Vu", "youtube_id": "x"}
    )
    assert name == "Beyonce - Deja Vu.mp3"


def test_fat32_safe_name_falls_back_to_youtube_id_when_unclean():
    # tags_cleaned=0 → use the always-present library identifier, not the (untrusted) tags.
    assert sync.fat32_safe_name(
        {"tags_cleaned": 0, "artist": "x", "title": "y", "youtube_id": "dQw4w9WgXcQ"}
    ) == "dQw4w9WgXcQ.mp3"
    # tags_cleaned=1 but missing artist also falls back.
    assert sync.fat32_safe_name(
        {"tags_cleaned": 1, "artist": None, "title": "y", "youtube_id": "vid11chars1"}
    ) == "vid11chars1.mp3"


# ---- the real ffmpeg bake (trim + transcode applied) -------------------------


def test_export_bakes_trim_and_transcodes_to_mp3(cfg, tmp_path):
    assert FIXTURE_AUDIO.exists(), "fixture sample.opus missing"
    from cadence import pipeline

    # Probe the fixture's true duration so we can assert the trim window shortened it.
    full = pipeline.probe(FIXTURE_AUDIO).duration_sec
    assert full > 1.0, "fixture too short to meaningfully trim"

    dest = tmp_path / "out.mp3"
    pipeline.export_for_device(
        FIXTURE_AUDIO, dest, cfg, trim_start_sec=0.5, trim_end_sec=full - 0.5
    )
    assert dest.exists() and dest.stat().st_size > 0

    facts = pipeline.probe(dest)
    assert facts.audio_format == "mp3"                       # transcoded off opus
    assert facts.duration_sec == pytest.approx(full - 1.0, abs=0.3)  # trim window honored


def test_export_without_trim_keeps_full_length(cfg, tmp_path):
    from cadence import pipeline

    full = pipeline.probe(FIXTURE_AUDIO).duration_sec
    dest = tmp_path / "full.mp3"
    pipeline.export_for_device(FIXTURE_AUDIO, dest, cfg, trim_start_sec=None, trim_end_sec=None)
    assert pipeline.probe(dest).duration_sec == pytest.approx(full, abs=0.3)


# ---- selection + size-cap rotation -------------------------------------------


def test_select_tracks_rotates_oldest_out_over_cap(db, cfg, tmp_path):
    # Three 100s tracks @256k ≈ 3.2 MB each. A 0.005 GB (5 MB) cap fits only the newest one.
    for i, ts in enumerate(["2026-01-01", "2026-02-01", "2026-03-01"]):
        _insert_ready(db, youtube_id=f"vid{i}aaaaaaa", filepath=_stub_library_file(tmp_path, f"{i}.opus"),
                      created_at=ts, duration_sec=100.0, trim_start_sec=0.0, trim_end_sec=100.0)
    keep, dropped = sync.select_tracks(db, _device_cfg(cfg, size_cap_gb=0.005))
    assert [k["created_at"] for k in keep] == ["2026-03-01"]          # newest kept
    assert sorted(d["created_at"] for d in dropped) == ["2026-01-01", "2026-02-01"]


def test_select_tracks_excludes_non_ready(db, cfg, tmp_path):
    _insert_ready(db, youtube_id="readyaaaaaa", filepath=_stub_library_file(tmp_path, "r.opus"),
                  created_at="2026-01-01")
    _insert_ready(db, youtube_id="dupbbbbbbbb", filepath=_stub_library_file(tmp_path, "d.opus"),
                  created_at="2026-01-02", status="duplicate")
    _insert_ready(db, youtube_id="queuedcccc1", filepath=_stub_library_file(tmp_path, "q.opus"),
                  created_at="2026-01-03", status="queued")
    keep, _ = sync.select_tracks(db, _device_cfg(cfg, size_cap_gb=60))
    assert [k["youtube_id"] for k in keep] == ["readyaaaaaa"]


def test_select_tracks_excludes_downvoted_and_auditions(db, cfg, tmp_path):
    # R1: a downvote stays in the library (negative signal) but leaves the player; an unrated
    # audition is vetted at the desk before it can sync. Both are excluded from the device set.
    _insert_ready(db, youtube_id="keepaaaaaaa", filepath=_stub_library_file(tmp_path, "k.opus"),
                  created_at="2026-01-01")
    _insert_ready(db, youtube_id="upvotedbbbb", filepath=_stub_library_file(tmp_path, "u.opus"),
                  created_at="2026-01-02", feedback=1)
    _insert_ready(db, youtube_id="downvotedcc", filepath=_stub_library_file(tmp_path, "d.opus"),
                  created_at="2026-01-03", feedback=-1)
    _insert_ready(db, youtube_id="auditioneee", filepath=_stub_library_file(tmp_path, "a.opus"),
                  created_at="2026-01-04", source_kind="audition")
    keep, _ = sync.select_tracks(db, _device_cfg(cfg, size_cap_gb=60))
    assert sorted(k["youtube_id"] for k in keep) == ["keepaaaaaaa", "upvotedbbbb"]


# ---- reconcile: copy / skip / delete -----------------------------------------


def test_sync_copies_then_is_idempotent(db, cfg, tmp_path):
    _insert_ready(db, youtube_id="songaaaaaaa", filepath=_stub_library_file(tmp_path, "s.opus"),
                  created_at="2026-01-01", artist="Daft Punk", title="Around the World")
    dest = tmp_path / "device"
    written: list[str] = []
    cap = _device_cfg(cfg, size_cap_gb=60)

    r1 = sync.sync_to_device(db, cap, dest, export=_fake_export(written))
    assert r1.copied == ["Daft Punk - Around the World.mp3"]
    assert (dest / "Daft Punk - Around the World.mp3").exists()

    # Second run: nothing new to bake, the present file is skipped (no wasted re-encode).
    written.clear()
    r2 = sync.sync_to_device(db, cap, dest, export=_fake_export(written))
    assert r2.copied == [] and written == []
    assert r2.skipped == ["Daft Punk - Around the World.mp3"]


def test_sync_rebakes_track_edited_after_export(db, cfg, tmp_path):
    # A post-sync trim/tag/art edit (bumps updated_at) must re-bake the device copy on the next
    # sync, instead of being masked by filename-idempotency.
    tid = _insert_ready(db, youtube_id="editedaaaaa", filepath=_stub_library_file(tmp_path, "e.opus"),
                        created_at="2026-01-01", artist="A", title="B")
    dest = tmp_path / "device"
    cap = _device_cfg(cfg, size_cap_gb=60)
    written: list[str] = []
    sync.sync_to_device(db, cap, dest, export=_fake_export(written))
    assert written == ["A - B.mp3"]

    # Unedited → next sync skips (no re-encode).
    written.clear()
    r = sync.sync_to_device(db, cap, dest, export=_fake_export(written))
    assert r.skipped == ["A - B.mp3"] and r.rebaked == [] and written == []

    # Edit: updated_at jumps past the device file's mtime → re-bake (overwrite).
    db.conn().execute("UPDATE tracks SET updated_at='2099-01-01T00:00:00+00:00' WHERE id=?", (tid,))
    db.conn().commit()
    written.clear()
    r = sync.sync_to_device(db, cap, dest, export=_fake_export(written))
    assert r.rebaked == ["A - B.mp3"]
    assert r.skipped == [] and written == ["A - B.mp3"]


def test_sync_deletes_files_for_removed_tracks(db, cfg, tmp_path):
    tid = _insert_ready(db, youtube_id="goneaaaaaaa", filepath=_stub_library_file(tmp_path, "g.opus"),
                        created_at="2026-01-01", artist="A", title="B")
    dest = tmp_path / "device"
    cap = _device_cfg(cfg, size_cap_gb=60)
    sync.sync_to_device(db, cap, dest, export=_fake_export([]))
    assert (dest / "A - B.mp3").exists()

    # Demote the track to 'duplicate' — next sync must rotate its file off the device.
    db.conn().execute("UPDATE tracks SET status='duplicate' WHERE id=?", (tid,))
    db.conn().commit()
    r = sync.sync_to_device(db, cap, dest, export=_fake_export([]))
    assert r.deleted == ["A - B.mp3"]
    assert not (dest / "A - B.mp3").exists()


def test_sync_leaves_stray_non_mp3_files_alone(db, cfg, tmp_path):
    # Reconcile only governs *.mp3 — a user's stray file on the device is not our business.
    dest = tmp_path / "device"
    dest.mkdir()
    (dest / "NOTES.txt").write_text("hi")
    sync.sync_to_device(db, _device_cfg(cfg, size_cap_gb=60), dest, export=_fake_export([]))
    assert (dest / "NOTES.txt").exists()


def test_sync_disambiguates_name_collision(db, cfg, tmp_path):
    # Two distinct tracks that clean to the same Artist - Title must both survive on disk.
    _insert_ready(db, youtube_id="firstaaaaaa", filepath=_stub_library_file(tmp_path, "1.opus"),
                  created_at="2026-01-01", artist="X", title="Y")
    _insert_ready(db, youtube_id="secondbbbbb", filepath=_stub_library_file(tmp_path, "2.opus"),
                  created_at="2026-01-02", artist="X", title="Y")
    dest = tmp_path / "device"
    r = sync.sync_to_device(db, _device_cfg(cfg, size_cap_gb=60), dest, export=_fake_export([]))
    names = sorted(p.name for p in dest.glob("*.mp3"))
    assert len(names) == 2                       # both tracks landed, neither overwrote the other
    assert "X - Y.mp3" in names                  # one keeps the plain name
    assert any(n.startswith("X - Y [") for n in names)  # the colliding one gets an id suffix


# ---- BPM-band playlist .m3u: write / reconcile / member priority -------------


import json  # noqa: E402  (kept beside the M3U tests it serves)


def _save_playlist(db: Database, *, name: str, youtube_ids: list[str], enabled: int = 1) -> int:
    conn = db.conn()
    cur = conn.execute(
        "INSERT INTO saved_playlists (name, bpm_min, bpm_max, target_min, youtube_ids, enabled, "
        "created_at) VALUES (?, 165, 175, 40, ?, ?, '2026-01-01')",
        (name, json.dumps(youtube_ids), enabled),
    )
    conn.commit()
    return cur.lastrowid


def test_sync_writes_m3u_referencing_present_members(db, cfg, tmp_path):
    _insert_ready(db, youtube_id="trackaaaaaa", filepath=_stub_library_file(tmp_path, "a.opus"),
                  created_at="2026-01-01", artist="Daft Punk", title="Aerodynamic")
    _save_playlist(db, name="Long Run", youtube_ids=["trackaaaaaa"])

    dest = tmp_path / "device"
    r = sync.sync_to_device(db, _device_cfg(cfg, size_cap_gb=60), dest, export=_fake_export([]))
    assert r.m3u_written == ["Long Run.m3u"]
    body = (dest / "Long Run.m3u").read_text()
    assert body.startswith("#EXTM3U")
    assert "Daft Punk - Aerodynamic" in body                  # EXTINF label
    assert "Daft Punk - Aerodynamic.mp3" in body              # references the device filename


def test_m3u_omits_members_not_on_device(db, cfg, tmp_path):
    # Member exists in the playlist snapshot but isn't a ready track on the device → skipped,
    # never a dangling reference.
    _insert_ready(db, youtube_id="presentaaaa", filepath=_stub_library_file(tmp_path, "p.opus"),
                  created_at="2026-01-01", artist="A", title="B")
    _save_playlist(db, name="Mix", youtube_ids=["presentaaaa", "absentxxxxx"])

    dest = tmp_path / "device"
    sync.sync_to_device(db, _device_cfg(cfg, size_cap_gb=60), dest, export=_fake_export([]))
    body = (dest / "Mix.m3u").read_text()
    assert "A - B.mp3" in body
    assert "absentxxxxx" not in body


def test_sync_reconciles_away_stale_m3u(db, cfg, tmp_path):
    _insert_ready(db, youtube_id="songaaaaaaa", filepath=_stub_library_file(tmp_path, "s.opus"),
                  created_at="2026-01-01", artist="A", title="B")
    pid = _save_playlist(db, name="Gone", youtube_ids=["songaaaaaaa"])
    dest = tmp_path / "device"
    cap = _device_cfg(cfg, size_cap_gb=60)
    sync.sync_to_device(db, cap, dest, export=_fake_export([]))
    assert (dest / "Gone.m3u").exists()

    db.conn().execute("DELETE FROM saved_playlists WHERE id=?", (pid,))
    db.conn().commit()
    r = sync.sync_to_device(db, cap, dest, export=_fake_export([]))
    assert r.m3u_deleted == ["Gone.m3u"]
    assert not (dest / "Gone.m3u").exists()


def test_playlist_members_kept_first_under_tight_cap(db, cfg, tmp_path):
    # Two 100s tracks @256k ≈ 3.2 MB each; a 5 MB cap fits only one. The OLDER track is a
    # playlist member, so it must be kept over the newer non-member (priority beats recency).
    _insert_ready(db, youtube_id="memberaaaaa", filepath=_stub_library_file(tmp_path, "m.opus"),
                  created_at="2026-01-01", duration_sec=100.0, trim_start_sec=0.0, trim_end_sec=100.0)
    _insert_ready(db, youtube_id="newerbbbbbb", filepath=_stub_library_file(tmp_path, "n.opus"),
                  created_at="2026-03-01", duration_sec=100.0, trim_start_sec=0.0, trim_end_sec=100.0)
    _save_playlist(db, name="Pri", youtube_ids=["memberaaaaa"])

    keep, dropped = sync.select_tracks(db, _device_cfg(cfg, size_cap_gb=0.005))
    assert [k["youtube_id"] for k in keep] == ["memberaaaaa"]
    assert [d["youtube_id"] for d in dropped] == ["newerbbbbbb"]
