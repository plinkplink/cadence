"""Dedup escalation — tiers 2 (rapidfuzz) and 3 (Chromaprint), plus graceful degradation.

Tier 1 (exact normalized tag key) is already gated by test_enrich's
`test_dedup_catches_reingested_duplicate`. Here we cover the two harder tiers added on top:

  * rapidfuzz near-match over cleaned tags — positive + negative thresholds, and the worker
    wiring that *flags* (`dup_review`) rather than demoting.
  * Chromaprint acoustic dedup — the pure comparison math (identical / offset-shifted / unrelated),
    the fpcalc-absent degradation path (dedup behaves exactly as tag-only), and — when the real
    `fpcalc` binary is on PATH — a real end-to-end acoustic match against synthesized audio.

The committed fixture (`sample.opus`) is ~1.5s — too short for Chromaprint to fingerprint — so the
real-fpcalc tests synthesize a few seconds of richer audio with the real ffmpeg the suite already
uses. They skip cleanly when `fpcalc` is not installed.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from cadence import art, dedup, pipeline
from cadence.enqueue import enqueue
from cadence.librarian import Characterization, TagSet, write_tags
from cadence.pipeline import DownloadResult
from cadence.worker import Worker

FPCALC = pytest.mark.skipif(not dedup.fpcalc_available(), reason="fpcalc (Chromaprint) not on PATH")

# A stand-in cover: a JPEG magic header + filler (mutagen embeds arbitrary bytes). Returning it
# from fetch_art lets `art_done` flip so a canonical row finishes enriching instead of looping.
_FAKE_ART = b"\xff\xd8\xff\xe0" + b"\x00" * 256


# ---- unit: tier 2 rapidfuzz near-match --------------------------------------

def test_fuzzy_ratio_scores_remaster_variants_high_and_distinct_songs_low():
    # A remaster/edit tag survives the exact normaliser (so tier 1 misses it) but is a near-match.
    assert dedup.fuzzy_ratio("Boards of Canada", "Roygbiv",
                             "Boards of Canada", "Roygbiv (Remastered)") >= 92
    # Same artist, genuinely different songs must stay well below the threshold.
    assert dedup.fuzzy_ratio("The Beatles", "Yesterday",
                             "The Beatles", "Let It Be") < 92
    # An unnamed side never matches (guards against a wall of "" keys colliding).
    assert dedup.fuzzy_ratio("", "", "Anyone", "Anything") == 0.0
    # And these two are NOT an exact-key collision — proving the tier is additive over tier 1.
    assert dedup.dedup_key("Boards of Canada", "Roygbiv") != \
        dedup.dedup_key("Boards of Canada", "Roygbiv (Remastered)")


def test_find_fuzzy_duplicate_backward_ready_only(db):
    conn = db.conn()
    _seq = iter(range(1000))

    def _row(artist, title, status="ready"):
        cur = conn.execute(
            "INSERT INTO tracks (youtube_id, source_url, raw_title, artist, title, status, "
            "tags_cleaned, created_at, updated_at) VALUES (?,?,?,?,?,?,1,'t','t')",
            (f"yt{next(_seq)}", "u", "r", artist, title, status),
        )
        return cur.lastrowid

    first = _row("Aphex Twin", "Xtal")
    conn.commit()
    later = _row("Aphex Twin", "Xtal (Remastered)")
    conn.commit()

    # Positive: the later near-match finds the earlier canonical row.
    assert dedup.find_fuzzy_duplicate(conn, later, "Aphex Twin", "Xtal (Remastered)",
                                      threshold=90) == first
    # Negative: a distinct song finds nothing.
    unrelated = _row("Aphex Twin", "Windowlicker")
    conn.commit()
    assert dedup.find_fuzzy_duplicate(conn, unrelated, "Aphex Twin", "Windowlicker",
                                      threshold=90) is None
    # Backward-only: the *earlier* row never points forward at the later near-match.
    assert dedup.find_fuzzy_duplicate(conn, first, "Aphex Twin", "Xtal", threshold=90) is None
    # A demoted row is not a valid canonical target.
    dupe = _row("Aphex Twin", "Xtal", status="duplicate")
    conn.commit()
    fresh = _row("Aphex Twin", "Xtal (Remaster)")
    conn.commit()
    # `first` (ready) is still the match, never the 'duplicate' row.
    assert dedup.find_fuzzy_duplicate(conn, fresh, "Aphex Twin", "Xtal (Remaster)",
                                      threshold=90) == first


# ---- unit: tier 3 Chromaprint comparison math -------------------------------

def test_encode_decode_fingerprint_roundtrip():
    ints = [0, 1, 2**31, 2**32 - 1, 694810999, 558758263]
    assert dedup.decode_fp(dedup.encode_fp(ints)) == ints
    assert dedup.decode_fp(None) == []
    assert dedup.decode_fp("") == []


def test_fingerprint_similarity_identical_offset_and_unrelated():
    a = [694810999] * 40 + [123456789] * 40
    # Identical prints → perfect match.
    assert dedup.fingerprint_similarity(a, a) == 1.0
    # The same print shifted by a few frames still matches via the offset search — a naive
    # head-to-head compare would tank on the misalignment.
    shifted = [0, 0, 0] + a
    assert dedup.fingerprint_similarity(a, shifted) >= 0.99
    # Bit-inverted (maximally unlike at zero offset) sits well under the match threshold — the
    # offset search can find some partial constant-block alignment, but nowhere near a match.
    inverted = [x ^ 0xFFFFFFFF for x in a]
    assert dedup.fingerprint_similarity(a, inverted) < 0.6
    # Empty on either side is never a match.
    assert dedup.fingerprint_similarity(a, []) == 0.0


# ---- unit: fpcalc-absent degradation ----------------------------------------

def test_fpcalc_fingerprint_returns_none_when_binary_absent(monkeypatch, fixture_audio):
    monkeypatch.setattr(dedup.shutil, "which", lambda _name: None)
    assert dedup.fpcalc_available() is False
    assert dedup.fpcalc_fingerprint(fixture_audio) is None


def test_fpcalc_fingerprint_returns_none_on_too_short_clip(fixture_audio):
    # The committed 1.5s fixture is below Chromaprint's minimum → "Empty fingerprint" → None,
    # NOT an exception. This is exactly what makes the acoustic tier no-op on the fixture.
    assert dedup.fpcalc_fingerprint(fixture_audio) is None


# ---- real fpcalc: synthesized audio -----------------------------------------

def _synth(path: Path, expr: str, *, seconds: int = 9, roundtrip: bool = False,
           delay_ms: int = 0) -> Path:
    """Synthesize `seconds` of richer-than-a-tone audio to an opus file via the real ffmpeg.

    `roundtrip`/`delay_ms` simulate a re-upload: a lossy pass + a small leading offset, which
    perturbs the fingerprint the way a second YouTube upload of the same song would.
    """
    src = f"aevalsrc='{expr}':d={seconds}:s=22050"
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-y", "-loglevel", "error", "-f", "lavfi", "-i", src]
    if delay_ms:
        cmd += ["-af", f"adelay={delay_ms}"]
    if roundtrip:
        cmd += ["-b:a", "96k"]
    cmd += ["-c:a", "libopus", str(path)]
    subprocess.run(cmd, check=True)
    return path


_SONG = "0.5*sin(2*PI*(200+200*t)*t)+0.3*sin(2*PI*(500+80*t)*t)"
_OTHER = "0.5*sin(2*PI*(800-40*t)*t)+0.3*sin(2*PI*(300+150*t)*t)"


@FPCALC
def test_fpcalc_fingerprints_real_audio(tmp_path):
    fp = dedup.fpcalc_fingerprint(_synth(tmp_path / "s.opus", _SONG))
    assert fp is not None and len(fp) > 20
    assert all(0 <= x <= 0xFFFFFFFF for x in fp)


@FPCALC
def test_acoustic_similarity_same_song_vs_different(tmp_path):
    base = dedup.fpcalc_fingerprint(_synth(tmp_path / "base.opus", _SONG))
    # Same song, lossy re-encode + 0.4s leading offset (a realistic re-upload).
    variant = dedup.fpcalc_fingerprint(
        _synth(tmp_path / "var.opus", _SONG, roundtrip=True, delay_ms=400))
    other = dedup.fpcalc_fingerprint(_synth(tmp_path / "other.opus", _OTHER))
    assert base and variant and other
    assert dedup.fingerprint_similarity(base, variant) >= 0.90   # same recording
    assert dedup.fingerprint_similarity(base, other) < 0.90      # different recording


@FPCALC
def test_find_acoustic_duplicate_matches_stored_print(db, tmp_path):
    conn = db.conn()
    base = dedup.fpcalc_fingerprint(_synth(tmp_path / "base.opus", _SONG))
    variant = dedup.fpcalc_fingerprint(
        _synth(tmp_path / "var.opus", _SONG, roundtrip=True, delay_ms=400))
    other = dedup.fpcalc_fingerprint(_synth(tmp_path / "other.opus", _OTHER))
    conn.execute(
        "INSERT INTO tracks (id, youtube_id, source_url, raw_title, status, acoustid_fingerprint, "
        "created_at, updated_at) VALUES (1,'a','u','r','ready',?, 't','t')",
        (dedup.encode_fp(base),),
    )
    conn.commit()
    assert dedup.find_acoustic_duplicate(conn, 2, variant, threshold=0.90) == 1
    assert dedup.find_acoustic_duplicate(conn, 2, other, threshold=0.90) is None


# ---- worker wiring ----------------------------------------------------------

def _download_map(mapping: dict[str, Path]):
    """A yt-dlp stand-in that drops a caller-chosen audio file per youtube_id."""
    def _download(youtube_id, url, dest_dir, cfg):
        dest = Path(dest_dir) / f"{youtube_id}.opus"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(mapping[youtube_id], dest)
        return DownloadResult(path=dest, raw_title="raw", channel=None)
    return _download


def _worker(db, cfg, mapping):
    return Worker(
        db, cfg,
        download=_download_map(mapping),
        probe=pipeline.probe,
        measure_loudness=pipeline.measure_loudness,
        detect_bpm=pipeline.detect_bpm,
        clean_tags=lambda *a, **k: TagSet(artist="x", title="y"),  # never hit (rows are seeded)
        write_tags=write_tags,
        characterize=lambda *a, **k: Characterization(),   # benign (LLM is not under test here)
        lastfm_tags=lambda *a, **k: None,
        fetch_art=lambda *a, **k: _FAKE_ART,   # lets art_done flip so a canonical row settles
        embed_art=art.embed_art,
        sleep=lambda _s: None,
    )


def _drain(worker, limit=40):
    for _ in range(limit):
        if not worker.process_one():
            return
    raise AssertionError("worker did not settle")


def test_worker_fuzzy_near_match_flags_for_review_not_demoted(db, cfg, fixture_audio):
    """A tags-only near-match must be flagged (`dup_review`), never silently demoted off device."""
    m = {"dQw4w9WgXcQ": fixture_audio, "abcdefghijk": fixture_audio}
    worker = _worker(db, cfg, m)
    first = enqueue(db, "https://youtu.be/dQw4w9WgXcQ",
                    artist="Boards of Canada", title="Roygbiv")
    second = enqueue(db, "https://youtu.be/abcdefghijk",
                     artist="Boards of Canada", title="Roygbiv (Remastered)")
    _drain(worker)

    r1 = db.conn().execute("SELECT * FROM tracks WHERE id=?", (first["id"],)).fetchone()
    r2 = db.conn().execute("SELECT * FROM tracks WHERE id=?", (second["id"],)).fetchone()
    assert r1["status"] == "ready"
    assert r2["status"] == "ready"                 # NOT demoted — stays on the device
    assert r2["dup_review"] == first["id"]         # but flagged for a human to confirm
    assert r1["dup_review"] is None                # canonical row is not flagged
    assert r1["fingerprint"] != r2["fingerprint"]  # tier 1 (exact) genuinely did not fire


def test_worker_distinct_songs_are_not_flagged(db, cfg, fixture_audio):
    m = {"dQw4w9WgXcQ": fixture_audio, "abcdefghijk": fixture_audio}
    worker = _worker(db, cfg, m)
    a = enqueue(db, "https://youtu.be/dQw4w9WgXcQ", artist="The Beatles", title="Yesterday")
    b = enqueue(db, "https://youtu.be/abcdefghijk", artist="The Beatles", title="Let It Be")
    _drain(worker)
    r2 = db.conn().execute("SELECT * FROM tracks WHERE id=?", (b["id"],)).fetchone()
    assert r2["status"] == "ready"
    assert r2["dup_review"] is None


def test_worker_degrades_gracefully_when_fpcalc_absent(db, cfg, fixture_audio, monkeypatch):
    """fpcalc absent ⇒ no acoustic print stored, and exact-tag dedup still demotes as before."""
    monkeypatch.setattr(dedup, "fpcalc_available", lambda: False)
    m = {"dQw4w9WgXcQ": fixture_audio, "abcdefghijk": fixture_audio}
    worker = _worker(db, cfg, m)
    first = enqueue(db, "https://youtu.be/dQw4w9WgXcQ", artist="Autechre", title="Gantz Graf")
    second = enqueue(db, "https://youtu.be/abcdefghijk", artist="Autechre", title="Gantz Graf")
    _drain(worker)
    r1 = db.conn().execute("SELECT * FROM tracks WHERE id=?", (first["id"],)).fetchone()
    r2 = db.conn().execute("SELECT * FROM tracks WHERE id=?", (second["id"],)).fetchone()
    assert r1["status"] == "ready"
    assert r2["status"] == "duplicate"                       # tier 1 still catches it
    assert r1["acoustid_fingerprint"] is None                # acoustic tier truly no-op'd
    assert r2["acoustid_fingerprint"] is None


@FPCALC
def test_worker_acoustic_match_demotes_despite_different_tags(db, cfg, tmp_path):
    """The whole point of the acoustic tier: two uploads of one song with *different* tags
    (so tiers 1+2 both miss) are caught by audio and the later copy is demoted."""
    base = _synth(tmp_path / "base.opus", _SONG)
    variant = _synth(tmp_path / "variant.opus", _SONG, roundtrip=True, delay_ms=400)
    m = {"dQw4w9WgXcQ": base, "abcdefghijk": variant}
    worker = _worker(db, cfg, m)
    first = enqueue(db, "https://youtu.be/dQw4w9WgXcQ",
                    artist="Real Artist", title="The Actual Song")
    second = enqueue(db, "https://youtu.be/abcdefghijk",
                     artist="Some Reupload Channel", title="song audio 320kbps HQ")
    _drain(worker)
    r1 = db.conn().execute("SELECT * FROM tracks WHERE id=?", (first["id"],)).fetchone()
    r2 = db.conn().execute("SELECT * FROM tracks WHERE id=?", (second["id"],)).fetchone()
    assert r1["status"] == "ready"
    assert r2["status"] == "duplicate"                       # caught by audio alone
    assert str(first["id"]) in (r2["error_msg"] or "")
    assert r1["fingerprint"] != r2["fingerprint"]            # tags never collided
    assert r1["acoustid_fingerprint"] and r2["acoustid_fingerprint"]
