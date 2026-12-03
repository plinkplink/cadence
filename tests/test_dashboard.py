"""Phase 4 verification gate (a) — DEFAULT suite for the dashboard (Cadence.md §8 P4).

Deterministic: a TestClient over `create_app` with a no-op worker (no real downloads), rows
inserted directly as test setup (not the production enqueue path), and the one subprocess seam
— the `sudo systemctl` of "Sync now" — monkeypatched (never actually shelled out). Asserts:
  - queue summary counts per status (zero-filled known keys),
  - the library list endpoint filters by status / BPM band / search text,
  - track detail backs the trim UI (and 404s an unknown id),
  - the BPM-band playlist builder selects in-band ready tracks and fills to target,
  - saved playlists round-trip (membership frozen as JSON),
  - the librarian prompt persists and the worker threads the edited prompt into cleanup,
  - "Sync now" invokes exactly the scoped systemctl command.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cadence import app as app_module
from cadence import art, playlist
from cadence.app import create_app
from cadence.db import Database, get_setting, set_setting
from cadence.librarian import _SYSTEM, TagSet, clean_tags
from cadence.worker import LIBRARIAN_PROMPT_KEY, Worker

FIXTURE_AUDIO = Path(__file__).parent / "fixtures" / "sample.opus"
FAKE_ART = b"\xff\xd8\xff\xe0" + b"\x00" * 256   # JPEG magic so mime sniffs to image/jpeg


class _NoopWorker:
    def start(self): ...
    def stop(self, timeout=10.0): ...
    def notify(self): ...


def _insert(db: Database, *, youtube_id, status="ready", artist="Artist", title="Title",
            raw_title="raw", bpm=None, loudness_lufs=None, duration_sec=100.0,
            audio_format="opus", created_at="2026-01-01", trim_start_sec=None,
            trim_end_sec=None, tags_cleaned=1, filepath="/lib/x.opus", channel=None,
            **extra) -> int:
    cols = dict(
        youtube_id=youtube_id, source_url=f"https://youtu.be/{youtube_id}", raw_title=raw_title,
        artist=artist, title=title, channel=channel, status=status, bpm=bpm,
        loudness_lufs=loudness_lufs, duration_sec=duration_sec, audio_format=audio_format,
        tags_cleaned=tags_cleaned, filepath=filepath, trim_start_sec=trim_start_sec,
        trim_end_sec=trim_end_sec, created_at=created_at, updated_at=created_at, **extra,
    )
    placeholders = ", ".join("?" for _ in cols)
    conn = db.conn()
    cur = conn.execute(
        f"INSERT INTO tracks ({', '.join(cols)}) VALUES ({placeholders})",
        tuple(cols.values()),
    )
    conn.commit()
    return cur.lastrowid


@pytest.fixture
def client(cfg):
    app = create_app(cfg, worker=_NoopWorker())
    with TestClient(app) as c:
        c.db = app.state.db
        yield c


# ---- queue summary -----------------------------------------------------------


def test_queue_summary_counts(client):
    _insert(client.db, youtube_id="readya11111", status="ready")
    _insert(client.db, youtube_id="readyb22222", status="ready")
    _insert(client.db, youtube_id="erroredc333", status="error")
    _insert(client.db, youtube_id="queuedd4444", status="queued")

    data = client.get("/api/stats/queue-summary").json()
    assert data["counts"]["ready"] == 2
    assert data["counts"]["error"] == 1
    assert data["counts"]["queued"] == 1
    assert data["counts"]["duplicate"] == 0   # zero-filled known key
    assert data["total"] == 4


# ---- library list + filters --------------------------------------------------


def test_tracks_list_and_filters(client):
    _insert(client.db, youtube_id="aaaaaaaaaaa", artist="Daft Punk", title="Aerodynamic", bpm=123)
    _insert(client.db, youtube_id="bbbbbbbbbbb", artist="Ratatat", title="Wildcat", bpm=170)
    _insert(client.db, youtube_id="ccccccccccc", artist="Ratatat", title="Loud", status="error", bpm=171)

    all_tracks = client.get("/api/tracks").json()
    assert all_tracks["total"] == 3

    ready = client.get("/api/tracks", params={"status": "ready"}).json()
    assert {t["youtube_id"] for t in ready["tracks"]} == {"aaaaaaaaaaa", "bbbbbbbbbbb"}

    band = client.get("/api/tracks", params={"bpm_min": 165, "bpm_max": 175}).json()
    assert {t["youtube_id"] for t in band["tracks"]} == {"bbbbbbbbbbb", "ccccccccccc"}

    search = client.get("/api/tracks", params={"q": "aero"}).json()
    assert [t["youtube_id"] for t in search["tracks"]] == ["aaaaaaaaaaa"]


def test_track_detail_and_404(client):
    tid = _insert(client.db, youtube_id="detailxxxxx", duration_sec=200.0,
                  trim_start_sec=5.0, trim_end_sec=180.0)
    detail = client.get(f"/api/tracks/{tid}").json()
    assert detail["duration_sec"] == 200.0
    assert detail["trim_start_sec"] == 5.0
    assert detail["trim_end_sec"] == 180.0

    assert client.get("/api/tracks/999999").status_code == 404


# ---- R1 feedback: capture + filter ------------------------------------------


def test_feedback_roundtrip_persists_rating_chips_notes(client):
    tid = _insert(client.db, youtube_id="feedbackaaa")
    resp = client.post(f"/api/tracks/{tid}/feedback",
                       json={"feedback": 2, "reason_tags": ["great_highs"], "notes": "  the drop  "})
    assert resp.status_code == 200

    detail = client.get(f"/api/tracks/{tid}").json()
    assert detail["feedback"] == 2
    assert detail["reason_tags"] == ["great_highs"]    # JSON-array column decoded back to a list
    assert detail["notes"] == "the drop"               # trimmed server-side


def test_feedback_clears_to_null_and_drops_empty_tags(client):
    tid = _insert(client.db, youtube_id="feedbackbbb")
    client.post(f"/api/tracks/{tid}/feedback", json={"feedback": 1, "reason_tags": ["too_poppy"]})
    # An empty rating + empty chips/notes round-trips to NULLs (unrated and rated-no-chips differ).
    client.post(f"/api/tracks/{tid}/feedback", json={"feedback": None, "reason_tags": [], "notes": ""})
    detail = client.get(f"/api/tracks/{tid}").json()
    assert detail["feedback"] is None
    assert detail["reason_tags"] == []
    assert detail["notes"] is None


def test_feedback_stamps_feedback_at_and_never_bumps_updated_at(client):
    """Roadmap #3: rating a track stamps `feedback_at` (recency signal) but MUST NOT bump
    `updated_at` — a bump would mark the baked audio stale and force a needless device re-bake."""
    tid = _insert(client.db, youtube_id="fbatstamp11", created_at="2026-01-01")

    def _row():
        return client.db.conn().execute(
            "SELECT feedback, feedback_at, updated_at FROM tracks WHERE id = ?", (tid,)
        ).fetchone()

    assert _row()["feedback_at"] is None                       # unrated → no stamp
    client.post(f"/api/tracks/{tid}/feedback", json={"feedback": 1})
    first = _row()
    assert first["feedback_at"] is not None                    # rating set → stamped (UTC ISO)
    assert first["updated_at"] == "2026-01-01"                 # invariant: no re-bake trigger

    # Changing the rating re-stamps feedback_at (still no updated_at bump).
    client.post(f"/api/tracks/{tid}/feedback", json={"feedback": 2})
    changed = _row()
    assert changed["feedback_at"] >= first["feedback_at"]
    assert changed["updated_at"] == "2026-01-01"

    # Clearing the rating nulls feedback_at.
    client.post(f"/api/tracks/{tid}/feedback", json={"feedback": None})
    cleared = _row()
    assert cleared["feedback"] is None and cleared["feedback_at"] is None
    assert cleared["updated_at"] == "2026-01-01"


def test_feedback_rerating_same_value_preserves_original_stamp(client):
    """Re-submitting the SAME rating (e.g. only editing notes/chips) keeps the original
    `feedback_at` — a note edit must not reset the recency-decay clock."""
    tid = _insert(client.db, youtube_id="fbatkeep111")
    client.post(f"/api/tracks/{tid}/feedback", json={"feedback": 1})
    original = client.db.conn().execute(
        "SELECT feedback_at FROM tracks WHERE id = ?", (tid,)).fetchone()["feedback_at"]
    # Same rating, new notes — feedback value unchanged, so the stamp is preserved.
    client.post(f"/api/tracks/{tid}/feedback", json={"feedback": 1, "notes": "still great"})
    kept = client.db.conn().execute(
        "SELECT feedback_at FROM tracks WHERE id = ?", (tid,)).fetchone()["feedback_at"]
    assert kept == original


def test_feedback_rejects_bad_rating_and_unknown_id(client):
    tid = _insert(client.db, youtube_id="feedbackccc")
    assert client.post(f"/api/tracks/{tid}/feedback", json={"feedback": 5}).status_code == 400
    assert client.post("/api/tracks/999999/feedback", json={"feedback": 1}).status_code == 404


def test_tracks_filter_by_feedback_and_hide_downvoted(client):
    _insert(client.db, youtube_id="unratedaaaa")
    up = _insert(client.db, youtube_id="upvotedbbbb")
    down = _insert(client.db, youtube_id="downvotcccc")
    client.post(f"/api/tracks/{up}/feedback", json={"feedback": 1})
    client.post(f"/api/tracks/{down}/feedback", json={"feedback": -1})

    bangers = client.get("/api/tracks", params={"feedback": 1}).json()
    assert {t["youtube_id"] for t in bangers["tracks"]} == {"upvotedbbbb"}

    # hide_downvoted keeps unrated + non-downvoted, drops only feedback = -1 (NULL-safe).
    shown = client.get("/api/tracks", params={"hide_downvoted": True}).json()
    assert {t["youtube_id"] for t in shown["tracks"]} == {"unratedaaaa", "upvotedbbbb"}


# ---- R2 characterization: attribute filters + notes re-distill ---------------


def test_tracks_filter_by_genre(client):
    _insert(client.db, youtube_id="dnbaaaaaaaa", genre="electronic", subgenre="drum and bass")
    _insert(client.db, youtube_id="popbbbbbbbb", genre="pop", subgenre="synthpop")

    dnb = client.get("/api/tracks", params={"genre": "electronic"}).json()
    assert {t["youtube_id"] for t in dnb["tracks"]} == {"dnbaaaaaaaa"}

    sp = client.get("/api/tracks", params={"subgenre": "synthpop"}).json()
    assert {t["youtube_id"] for t in sp["tracks"]} == {"popbbbbbbbb"}


def test_feedback_with_notes_resets_chars_done_for_redistill(client):
    """Notes present → chars_done flips to 0 so the worker re-characterizes and distills them."""
    tid = _insert(client.db, youtube_id="redistillaa", chars_done=1)
    client.post(f"/api/tracks/{tid}/feedback",
                json={"feedback": 1, "reason_tags": ["too_poppy"], "notes": "great breakdown"})
    row = client.db.conn().execute("SELECT chars_done FROM tracks WHERE id = ?", (tid,)).fetchone()
    assert row["chars_done"] == 0


def test_feedback_without_notes_leaves_chars_done(client):
    """No notes → nothing to distill → don't waste a re-characterization pass."""
    tid = _insert(client.db, youtube_id="nochangeeaa", chars_done=1)
    client.post(f"/api/tracks/{tid}/feedback", json={"feedback": 1, "reason_tags": ["wrong_energy"]})
    row = client.db.conn().execute("SELECT chars_done FROM tracks WHERE id = ?", (tid,)).fetchone()
    assert row["chars_done"] == 1


def test_set_tags_updates_name_and_triggers_reenrich(client):
    """Inline artist/title edit: corrects the name, keeps tags_cleaned (no LLM clobber), and
    resets chars_done/lastfm_done so R2 re-enriches for the corrected name + bumps updated_at."""
    tid = _insert(client.db, youtube_id="renametrack", artist="Unknown Artist", title="CERTAINTY",
                  tags_cleaned=1, chars_done=1, lastfm_done=1, created_at="2026-01-01")
    resp = client.post(f"/api/tracks/{tid}/tags", json={"artist": "  Skee Mask ", "title": " 50 Barhocker "})
    assert resp.status_code == 200
    assert resp.json() == {"id": tid, "artist": "Skee Mask", "title": "50 Barhocker"}

    row = client.db.conn().execute(
        "SELECT artist, title, tags_cleaned, chars_done, lastfm_done, updated_at "
        "FROM tracks WHERE id = ?", (tid,)).fetchone()
    assert row["artist"] == "Skee Mask"          # trimmed
    assert row["title"] == "50 Barhocker"
    assert row["tags_cleaned"] == 1              # manual fix is never re-run by the LLM
    assert row["chars_done"] == 0               # re-characterize for the new name
    assert row["lastfm_done"] == 0              # re-fetch crowd tags for the new artist
    assert row["updated_at"] != "2026-01-01"    # bumped → device renames/re-bakes next sync


def test_set_tags_reembeds_into_library_file(client, tmp_path):
    """The corrected tags land in the library file too, so the device export (-map_metadata)
    carries them forward."""
    import mutagen
    lib = tmp_path / "track.opus"
    shutil.copy(FIXTURE_AUDIO, lib)
    tid = _insert(client.db, youtube_id="embedtrackk", filepath=str(lib))

    client.post(f"/api/tracks/{tid}/tags", json={"artist": "Burial", "title": "Archangel"})
    audio = mutagen.File(str(lib), easy=True)
    assert audio["artist"] == ["Burial"]
    assert audio["title"] == ["Archangel"]


def test_set_tags_rejects_duplicate_artist_title(client):
    """A rename that would collide with another track's artist/title is rejected (409), using the
    same normalization as dedup — so a case/punctuation variant still clashes."""
    _insert(client.db, youtube_id="originaltrk", artist="Aphex Twin", title="Xtal")
    other = _insert(client.db, youtube_id="othertrackk", artist="Boards of Canada", title="Roygbiv")

    # exact clash
    resp = client.post(f"/api/tracks/{other}/tags", json={"artist": "Aphex Twin", "title": "Xtal"})
    assert resp.status_code == 409
    # normalized clash (different case/punctuation folds to the same key)
    resp = client.post(f"/api/tracks/{other}/tags", json={"artist": "APHEX TWIN", "title": "Xtal!!!"})
    assert resp.status_code == 409
    # the row was not modified by the rejected calls
    row = client.db.conn().execute("SELECT artist, title FROM tracks WHERE id = ?", (other,)).fetchone()
    assert (row["artist"], row["title"]) == ("Boards of Canada", "Roygbiv")


def test_set_tags_allows_recapitalizing_same_track(client):
    """Re-saving the same track (self is excluded) is fine — e.g. just fixing capitalization."""
    tid = _insert(client.db, youtube_id="selfedittrk", artist="aphex twin", title="xtal")
    resp = client.post(f"/api/tracks/{tid}/tags", json={"artist": "Aphex Twin", "title": "Xtal"})
    assert resp.status_code == 200
    row = client.db.conn().execute("SELECT artist, title FROM tracks WHERE id = ?", (tid,)).fetchone()
    assert (row["artist"], row["title"]) == ("Aphex Twin", "Xtal")


def test_set_tags_rejects_empty_and_unknown(client):
    tid = _insert(client.db, youtube_id="emptytagss")
    assert client.post(f"/api/tracks/{tid}/tags", json={"artist": "  ", "title": "x"}).status_code == 400
    assert client.post(f"/api/tracks/{tid}/tags", json={"artist": "x", "title": ""}).status_code == 400
    assert client.post("/api/tracks/999999/tags", json={"artist": "a", "title": "b"}).status_code == 404


def test_tracks_report_library_bytes(client, tmp_path):
    real = tmp_path / "lib" / "real.opus"
    real.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_AUDIO, real)
    _insert(client.db, youtube_id="hasfileaaaa", filepath=str(real))
    _insert(client.db, youtube_id="nofilebbbbb", filepath="/does/not/exist.opus")

    rows = {t["youtube_id"]: t for t in client.get("/api/tracks").json()["tracks"]}
    assert rows["hasfileaaaa"]["library_bytes"] == real.stat().st_size
    assert rows["nofilebbbbb"]["library_bytes"] is None       # missing file → null, not a crash


# ---- delete (hard) -----------------------------------------------------------


def test_delete_track_hard_removes_row_file_and_archive(client, cfg, tmp_path):
    lib = tmp_path / "lib" / "gone.opus"
    lib.parent.mkdir(parents=True, exist_ok=True)
    lib.write_bytes(b"\x00" * 16)
    cfg.download.yt_dlp_archive.write_text("youtube keepmeaaaaa\nyoutube delmebbbbbb\n")
    tid = _insert(client.db, youtube_id="delmebbbbbb", filepath=str(lib), status="ready")

    resp = client.delete(f"/api/tracks/{tid}")
    assert resp.status_code == 200
    assert not lib.exists()                                    # library file removed
    assert client.db.conn().execute(
        "SELECT COUNT(*) AS n FROM tracks WHERE id=?", (tid,)).fetchone()["n"] == 0
    archive = cfg.download.yt_dlp_archive.read_text()
    assert "delmebbbbbb" not in archive and "keepmeaaaaa" in archive   # only its line stripped


def test_delete_refuses_in_flight(client):
    tid = _insert(client.db, youtube_id="busycccccc1", status="downloading")
    resp = client.delete(f"/api/tracks/{tid}")
    assert resp.status_code == 409
    assert client.db.conn().execute(
        "SELECT COUNT(*) AS n FROM tracks WHERE id=?", (tid,)).fetchone()["n"] == 1


def test_delete_unknown_404(client):
    assert client.delete("/api/tracks/999999").status_code == 404


# ---- storage summary ---------------------------------------------------------


def test_storage_summary(client, cfg, tmp_path):
    f = tmp_path / "lib" / "a.opus"
    f.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_AUDIO, f)
    _insert(client.db, youtube_id="storeaaaaaa", filepath=str(f), duration_sec=100.0,
            trim_start_sec=0.0, trim_end_sec=100.0)

    s = client.get("/api/stats/storage").json()
    assert s["library_bytes"] == f.stat().st_size
    assert s["device_projected_bytes"] > 0                     # one ready track projects some mp3
    assert s["device_cap_bytes"] == int(cfg.device.size_cap_gb * 1_000_000_000)


# ---- cover art: serve + replace ---------------------------------------------


def _track_with_audio(db, tmp_path, youtube_id="artaaaaaaaa", name="art.opus"):
    f = tmp_path / "lib" / name
    f.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_AUDIO, f)
    tid = _insert(db, youtube_id=youtube_id, filepath=str(f))
    return tid, f


def test_get_art_404_when_none_then_200_after_embed(client, tmp_path):
    tid, f = _track_with_audio(client.db, tmp_path)
    assert client.get(f"/api/tracks/{tid}/art").status_code == 404   # fixture has no cover

    art.embed_art(f, FAKE_ART)
    resp = client.get(f"/api/tracks/{tid}/art")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/jpeg"
    assert resp.content == FAKE_ART


def test_post_art_embeds_and_sets_done(client, tmp_path):
    tid, f = _track_with_audio(client.db, tmp_path)
    resp = client.post(f"/api/tracks/{tid}/art", content=FAKE_ART,
                       headers={"Content-Type": "image/jpeg"})
    assert resp.status_code == 200

    assert art.extract_art(f)[0] == FAKE_ART                   # embedded in the file
    assert client.db.conn().execute(
        "SELECT art_done FROM tracks WHERE id=?", (tid,)).fetchone()["art_done"] == 1
    assert client.get(f"/api/tracks/{tid}/art").content == FAKE_ART  # now served back


def test_post_art_rejects_empty(client, tmp_path):
    tid, _ = _track_with_audio(client.db, tmp_path)
    assert client.post(f"/api/tracks/{tid}/art", content=b"").status_code == 400


# ---- audio preview -----------------------------------------------------------


def test_get_audio_streams_the_file(client, tmp_path):
    tid, f = _track_with_audio(client.db, tmp_path)
    resp = client.get(f"/api/tracks/{tid}/audio")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "audio/ogg"        # .opus → ogg mime
    assert len(resp.content) == f.stat().st_size

    _insert(client.db, youtube_id="missingfff1", filepath="/nope/gone.opus")
    missing = client.db.conn().execute(
        "SELECT id FROM tracks WHERE youtube_id='missingfff1'").fetchone()["id"]
    assert client.get(f"/api/tracks/{missing}/audio").status_code == 404


# ---- BPM-band playlist builder -----------------------------------------------


def test_build_band_playlist_selection(db):
    # In-band ready tracks fill to target; out-of-band and non-ready excluded.
    _insert(db, youtube_id="inband1aaaa", bpm=168, duration_sec=600.0)   # 10 min
    _insert(db, youtube_id="inband2bbbb", bpm=172, duration_sec=600.0)   # 10 min
    _insert(db, youtube_id="inband3cccc", bpm=170, duration_sec=600.0)   # 10 min (overflow)
    _insert(db, youtube_id="toofastdddd", bpm=200, duration_sec=600.0)   # out of band
    _insert(db, youtube_id="notreadyeee", bpm=170, duration_sec=600.0, status="queued")

    tracks, total = playlist.build_band_playlist(db, 165, 175, 15 * 60)  # target 15 min
    ids = {t["youtube_id"] for t in tracks}
    assert "toofastdddd" not in ids and "notreadyeee" not in ids
    assert total >= 15 * 60                 # filled past the target
    assert len(tracks) == 2                  # two 10-min tracks cross 15 min


def test_build_band_playlist_harmonic_matching(db):
    # Harmonic mode (Part A1): a track fits a band if bpm, bpm×2, bpm÷2, or bpm×1.5 lands in it.
    _insert(db, youtube_id="native17000", bpm=174)   # ×1   → in 170–190 either way
    _insert(db, youtube_id="halfoctave0", bpm=87)    # ×2   = 174, octave-error recovery
    _insert(db, youtube_id="techno12000", bpm=120)   # ×1.5 = 180, 3:2 techno feel
    _insert(db, youtube_id="unrelated00", bpm=140)   # no multiple (140/280/70/210) lands in band

    exact, _ = playlist.build_band_playlist(db, 170, 190, 999 * 60)
    assert {t["youtube_id"] for t in exact} == {"native17000"}

    harm, _ = playlist.build_band_playlist(db, 170, 190, 999 * 60, harmonic=True)
    assert {t["youtube_id"] for t in harm} == {"native17000", "halfoctave0", "techno12000"}


def test_playlist_preview_endpoint_harmonic_flag(client):
    _insert(client.db, youtube_id="halfoctave0", bpm=87, duration_sec=300.0)   # ×2 = 174
    base = {"bpm_min": 170, "bpm_max": 190, "target_minutes": 40}
    exact = client.get("/api/playlist/preview", params=base).json()
    assert exact["count"] == 0 and exact["harmonic"] is False
    harm = client.get("/api/playlist/preview", params={**base, "harmonic": True}).json()
    assert harm["count"] == 1 and harm["harmonic"] is True


def test_playlist_bands_presets_endpoint(client):
    presets = client.get("/api/playlist/bands").json()["presets"]
    assert presets and all({"name", "bpm_min", "bpm_max", "harmonic"} <= p.keys() for p in presets)


def test_playlist_preview_endpoint_honors_trim(client):
    # Played length uses the trim window: a 600s track trimmed to [0,300] counts as 5 min.
    _insert(client.db, youtube_id="trimmedaaaa", bpm=170, duration_sec=600.0,
            trim_start_sec=0.0, trim_end_sec=300.0)
    data = client.get("/api/playlist/preview",
                      params={"bpm_min": 165, "bpm_max": 175, "target_minutes": 40}).json()
    assert data["count"] == 1
    assert data["total_seconds"] == pytest.approx(300.0)
    assert data["band"] == [165.0, 175.0]


# ---- saved playlists round-trip ----------------------------------------------


def test_save_list_delete_playlist(client):
    resp = client.post("/api/playlists", json={
        "name": "Tempo 170", "bpm_min": 165, "bpm_max": 175, "target_min": 40,
        "youtube_ids": ["vid1aaaaaaa", "vid2bbbbbbb"],
    })
    assert resp.status_code == 200
    pid = resp.json()["id"]

    listed = client.get("/api/playlists").json()["playlists"]
    assert len(listed) == 1
    assert listed[0]["name"] == "Tempo 170"
    assert listed[0]["youtube_ids"] == ["vid1aaaaaaa", "vid2bbbbbbb"]
    assert listed[0]["count"] == 2

    assert client.delete(f"/api/playlists/{pid}").status_code == 200
    assert client.get("/api/playlists").json()["playlists"] == []
    assert client.delete(f"/api/playlists/{pid}").status_code == 404


def test_save_playlist_rejects_empty(client):
    assert client.post("/api/playlists", json={
        "name": "x", "bpm_min": 1, "bpm_max": 2, "target_min": 1, "youtube_ids": [],
    }).status_code == 400
    assert client.post("/api/playlists", json={
        "name": "  ", "bpm_min": 1, "bpm_max": 2, "target_min": 1, "youtube_ids": ["a"],
    }).status_code == 400


# ---- R3 audition loop: refill endpoint + promotion --------------------------


def test_discover_refill_503_when_disabled(client):
    # Default test cfg has discovery off + no Last.fm key — nothing to refill from.
    assert client.post("/api/discover/refill").status_code == 503


def test_discover_refill_runs_when_enabled(cfg, monkeypatch):
    import dataclasses

    from cadence import discover
    from cadence.discover import RefillResult

    active = dataclasses.replace(
        cfg,
        lastfm=dataclasses.replace(cfg.lastfm, api_key="k", enabled=True),
        discovery=dataclasses.replace(cfg.discovery, enabled=True),
    )
    monkeypatch.setattr(
        discover, "refill_auditions",
        lambda db, c, **kw: RefillResult(seeds=2, candidates=5, enqueued=3, skipped=2),
    )
    app = create_app(active, worker=_NoopWorker())
    with TestClient(app) as c:
        resp = c.post("/api/discover/refill")
        assert resp.status_code == 200
        assert resp.json() == {"seeds": 2, "tag_seeds": 0, "candidates": 5,
                               "enqueued": 3, "skipped": 2}


def test_audition_upvote_promotes_to_manual(client):
    tid = _insert(client.db, youtube_id="auditionaaa", source_kind="audition")
    resp = client.post(f"/api/tracks/{tid}/feedback", json={"feedback": 2})
    assert resp.status_code == 200
    body = resp.json()
    assert body["promoted"] is True and body["source_kind"] == "manual"
    row = client.db.conn().execute(
        "SELECT source_kind FROM tracks WHERE id = ?", (tid,)).fetchone()
    assert row["source_kind"] == "manual"   # now baked to the device on the next sync


def test_audition_downvote_stays_an_audition(client):
    tid = _insert(client.db, youtube_id="auditionbbb", source_kind="audition")
    body = client.post(f"/api/tracks/{tid}/feedback", json={"feedback": -1}).json()
    assert body["promoted"] is False
    row = client.db.conn().execute(
        "SELECT source_kind, feedback FROM tracks WHERE id = ?", (tid,)).fetchone()
    assert row["source_kind"] == "audition" and row["feedback"] == -1   # retained as negative signal


def test_manual_track_is_not_demoted_by_feedback(client):
    tid = _insert(client.db, youtube_id="manualaaaaa", source_kind="manual")
    body = client.post(f"/api/tracks/{tid}/feedback", json={"feedback": 2}).json()
    assert body["promoted"] is False and body["source_kind"] == "manual"


def test_exclude_auditions_hides_discovery_candidates_from_the_library(client):
    # The Library view passes exclude_auditions=1 so discovery candidates live only in the Audition
    # tab. The default (column DEFAULT 'manual') and an explicit 'manual' both stay; the IS NULL
    # arm of the filter is defensive (source_kind is NOT NULL in the schema).
    _insert(client.db, youtube_id="manualdef11")                       # source_kind defaults to 'manual'
    _insert(client.db, youtube_id="manualset22", source_kind="manual")
    _insert(client.db, youtube_id="auditional3", source_kind="audition")

    lib = client.get("/api/tracks", params={"exclude_auditions": True}).json()
    kinds = {t["youtube_id"]: t["source_kind"] for t in lib["tracks"]}
    assert "auditional3" not in kinds
    assert {"manualdef11", "manualset22"} <= set(kinds)
    # Without the flag, the audition row is included (the Audition tab's own query path).
    allt = client.get("/api/tracks").json()
    assert any(t["youtube_id"] == "auditional3" for t in allt["tracks"])


def test_promotion_nulls_candidate_score(client):
    # A kept audition joins the Library, where its stale audition rank is meaningless — promotion
    # nulls candidate_score so no "why this track" panel is drawn for it.
    tid = _insert(client.db, youtube_id="scoredaud11", source_kind="audition", candidate_score=1.5)
    body = client.post(f"/api/tracks/{tid}/feedback", json={"feedback": 1}).json()
    assert body["promoted"] is True
    detail = client.get(f"/api/tracks/{tid}").json()
    assert detail["candidate_score"] is None


def test_discover_pending_counts_unrated_auditions(client):
    # Backs the Audition nav-tab badge: unrated, live auditions only.
    _insert(client.db, youtube_id="pendingaud1", source_kind="audition")                       # counts
    _insert(client.db, youtube_id="pendingaud2", source_kind="audition", status="queued")       # counts
    rated = _insert(client.db, youtube_id="pendingaud3", source_kind="audition")
    client.post(f"/api/tracks/{rated}/feedback", json={"feedback": -1})                          # rated → out
    _insert(client.db, youtube_id="pendingaud4", source_kind="audition", status="error")         # dead → out
    _insert(client.db, youtube_id="pendingman5", source_kind="manual")                           # not an audition

    assert client.get("/api/discover/pending").json() == {"count": 2}


# ---- librarian system prompt -------------------------------------------------


def test_librarian_prompt_get_default_then_set(client, cfg):
    got = client.get("/api/settings/librarian-prompt").json()
    assert got["is_default"] is True
    assert got["prompt"] == _SYSTEM

    client.put("/api/settings/librarian-prompt", json={"prompt": "Be terse."})
    got = client.get("/api/settings/librarian-prompt").json()
    assert got["is_default"] is False
    assert got["prompt"] == "Be terse."

    # persisted to the DB, not just in memory: a fresh Database on the same path sees it
    reopened = Database(cfg.paths.db_path)
    assert get_setting(reopened.conn(), LIBRARIAN_PROMPT_KEY) == "Be terse."


def test_librarian_prompt_rejects_empty(client):
    assert client.put("/api/settings/librarian-prompt", json={"prompt": "  "}).status_code == 400


def test_worker_threads_edited_prompt_into_cleanup(db, cfg):
    # A ready track that only needs tag cleanup (everything else marked done), so _enrich runs
    # exactly the librarian branch and we can capture the system_prompt it passes through.
    seen = {}

    def _spy(raw_title, cfg, channel=None, system_prompt=None):
        seen["prompt"] = system_prompt
        return TagSet(artist="A", title="B")

    # artist/title null so the LLM clean branch runs (a seeded row would skip it — see R3 audition
    # seeding); everything else marked done so _enrich exercises exactly the librarian branch.
    _insert(db, youtube_id="cleanmeaaaa", status="ready", tags_cleaned=0, raw_title="raw t",
            artist=None, title=None,
            loudness_done=1, bpm=120.0, art_done=1, fingerprint="k", duration_sec=10.0,
            trim_start_sec=0.0, trim_end_sec=10.0)
    set_setting(db.conn(), LIBRARIAN_PROMPT_KEY, "CUSTOM PROMPT")

    worker = Worker(db, cfg, clean_tags=_spy, write_tags=lambda *a, **k: None,
                    sleep=lambda _s: None)
    assert worker.process_one() is True
    assert seen["prompt"] == "CUSTOM PROMPT"


def test_clean_tags_uses_system_prompt_override(cfg):
    captured = {}

    def _chat(messages, cfg):
        captured["system"] = messages[0]["content"]
        return TagSet(artist="A", title="B").model_dump_json()

    clean_tags("raw", cfg, chat=_chat)                                  # default
    assert captured["system"] == _SYSTEM
    clean_tags("raw", cfg, chat=_chat, system_prompt="OVERRIDE")        # override
    assert captured["system"] == "OVERRIDE"


# ---- "Sync now" --------------------------------------------------------------


def test_sync_now_invokes_systemctl(client, monkeypatch):
    calls = []

    def _fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(app_module.subprocess, "run", _fake_run)
    resp = client.post("/api/sync-now")
    assert resp.status_code == 200
    assert resp.json() == {"status": "started"}
    assert calls == [["sudo", "systemctl", "start", "--no-block", "cadence-sync.service"]]


def test_sync_now_reports_failure(client, monkeypatch):
    def _boom(cmd, **kw):
        raise subprocess.CalledProcessError(1, cmd, stderr="not allowed")

    monkeypatch.setattr(app_module.subprocess, "run", _boom)
    resp = client.post("/api/sync-now")
    assert resp.status_code == 502
    assert "not allowed" in resp.json()["detail"]


# ---- static caching ----------------------------------------------------------


def test_dashboard_assets_revalidate_but_api_does_not(client):
    """The SPA shell + its assets carry `Cache-Control: no-cache` so a browser always revalidates
    (no stale app.js after a UI edit); the JSON API is left untouched."""
    assert client.get("/").headers.get("cache-control") == "no-cache"
    assert client.get("/static/app.js").headers.get("cache-control") == "no-cache"
    assert client.get("/api/stats/queue-summary").headers.get("cache-control") != "no-cache"
