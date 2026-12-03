"""Phase 2 verification gate (a) — DEFAULT suite for enrichment (Cadence.md §8).

Deterministic, mirroring the Phase 1 split: the only *network* dependency (the LLM call to
Ollama) is mocked, while the real *local DSP* runs — real ffmpeg loudness measurement, real
librosa BPM, real mutagen tag-embedding — against the committed fixture. Asserts a ready
track gets its loudness/BPM/cleaned-tags columns + flags populated, the tags land in the
file, the pass is idempotent, and one processor failing doesn't block the others.
"""

from __future__ import annotations

import dataclasses
import json
import shutil
import subprocess
from pathlib import Path

import mutagen
import pytest

from cadence import art, dedup, pipeline
from cadence.config import Config
from cadence.enqueue import enqueue
from cadence.librarian import (
    Characterization,
    LLMError,
    TagSet,
    TagValidationError,
    characterize,
    clean_tags,
    write_tags,
)
from cadence.pipeline import DownloadResult
from cadence.worker import Worker

RICK = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
RAW_TITLE = "Rick Astley - Never Gonna Give You Up (Official Video)"
CLEAN = TagSet(artist="Rick Astley", title="Never Gonna Give You Up",
               album="Whenever You Need Somebody", year=1987)

# A stand-in cover: a JPEG magic header + filler. mutagen embeds arbitrary bytes, so the
# default gate runs real embed/readback without needing a real encoder (that's smoke turf).
FAKE_ART = b"\xff\xd8\xff\xe0" + b"\x00" * 256


def _fake_fetch_art(youtube_id, artist, title, cfg):
    return FAKE_ART


# ---- test helpers ------------------------------------------------------------

def _fake_download(fixture_audio: Path, channel: str | None = None):
    """Stand in for yt-dlp: drop the fixture as {youtube_id}.opus with a raw, dirty title."""
    def _download(youtube_id, url, dest_dir, cfg):
        dest = Path(dest_dir) / f"{youtube_id}.opus"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(fixture_audio, dest)
        return DownloadResult(path=dest, raw_title=RAW_TITLE, channel=channel)
    return _download


def _fake_clean_tags(raw_title, cfg, channel=None, system_prompt=None):
    return CLEAN


def _insert(db, *, youtube_id, feedback=None, notes=None, chars_done=1,
            status="ready", tags_cleaned=1) -> int:
    """Minimal ready-track insert for the one-shot backfill test (no DSP, just the columns it reads)."""
    conn = db.conn()
    cur = conn.execute(
        "INSERT INTO tracks (youtube_id, source_url, raw_title, status, tags_cleaned, "
        "feedback, notes, chars_done, created_at, updated_at) "
        "VALUES (?, ?, 'raw', ?, ?, ?, ?, ?, '2026-01-01', '2026-01-01')",
        (youtube_id, f"https://youtu.be/{youtube_id}", status, tags_cleaned,
         feedback, notes, chars_done),
    )
    conn.commit()
    return cur.lastrowid


# R2 stand-ins: characterization infers attributes + distills notes; Last.fm returns crowd tags.
def _fake_characterize(raw_title, cfg, *, artist=None, title=None, channel=None, notes=None,
                       system_prompt=None):
    # Distill a chip only when there are notes (the real prompt's contract).
    return Characterization(genre="pop", subgenre="synthpop", mood="upbeat",
                            reason_tags=["great_highs"] if notes else [])


def _fake_lastfm(artist, cfg):
    return ["pop", "80s", "dance"]


def _active_lastfm(cfg: Config) -> Config:
    """A copy of cfg with the Last.fm pass active (key present), for the populate-tags tests."""
    return dataclasses.replace(cfg, lastfm=dataclasses.replace(cfg.lastfm, api_key="k", enabled=True))


def _worker(db, cfg, fixture_audio, *, clean_tags_fn=_fake_clean_tags,
            fetch_art_fn=_fake_fetch_art, characterize_fn=_fake_characterize,
            lastfm_fn=_fake_lastfm, channel: str | None = None) -> Worker:
    """A worker with real DSP seams but mocked (offline) network: LLM librarian + art + Last.fm."""
    return Worker(
        db, cfg,
        download=_fake_download(fixture_audio, channel=channel),
        probe=pipeline.probe,
        measure_loudness=pipeline.measure_loudness,
        detect_bpm=pipeline.detect_bpm,
        clean_tags=clean_tags_fn,
        write_tags=write_tags,
        characterize=characterize_fn,
        lastfm_tags=lastfm_fn,
        fetch_art=fetch_art_fn,
        embed_art=art.embed_art,
        sleep=lambda _s: None,
    )


def _drain(worker: Worker, limit: int = 20) -> None:
    """Run process_one until it settles (returns False)."""
    for _ in range(limit):
        if not worker.process_one():
            return
    raise AssertionError("worker did not settle within the step limit")


# ---- the gate: ready -> fully enriched --------------------------------------

def test_enrichment_drives_ready_track_to_fully_enriched(db, cfg, fixture_audio):
    worker = _worker(db, cfg, fixture_audio)
    result = enqueue(db, RICK)
    _drain(worker)

    row = db.conn().execute("SELECT * FROM tracks WHERE id = ?", (result["id"],)).fetchone()
    assert row["status"] == "ready"
    # loudness measured (gain baked in at Phase 4 export, not here)
    assert isinstance(row["loudness_lufs"], float)
    assert row["loudness_done"] == 1
    # BPM populated (real librosa on the fixture)
    assert row["bpm"] is not None and row["bpm"] > 0
    # tags cleaned + persisted to columns
    assert row["artist"] == "Rick Astley"
    assert row["title"] == "Never Gonna Give You Up"
    assert row["album"] == "Whenever You Need Somebody"
    assert row["year"] == 1987
    assert row["tags_cleaned"] == 1
    # album art embedded + dedup key recorded (the deferred Phase 2 features)
    assert row["art_done"] == 1
    assert row["fingerprint"]  # normalized artist+title key
    # R2 characterization populated the descriptive attributes + its done-flag
    assert row["genre"] == "pop"
    assert row["subgenre"] == "synthpop"
    assert row["mood"] == "upbeat"
    assert row["chars_done"] == 1
    # no notes on this track → no distilled chips (reason_tags untouched / NULL)
    assert row["reason_tags"] is None

    # ...and embedded in the file on disk
    audio = mutagen.File(row["filepath"], easy=True)
    assert audio["artist"] == ["Rick Astley"]
    assert audio["title"] == ["Never Gonna Give You Up"]
    assert audio["date"] == ["1987"]
    # the cover rode along into the opus container (Vorbis metadata_block_picture)
    assert mutagen.File(row["filepath"]).get("metadata_block_picture")


def test_enrichment_is_idempotent(db, cfg, fixture_audio):
    worker = _worker(db, cfg, fixture_audio)
    enqueue(db, RICK)
    _drain(worker)
    # nothing left to enrich, nothing left to do
    assert worker._claim_enrichable() is None
    assert worker.process_one() is False


# ---- fault isolation: a failing processor doesn't block the others ----------

def test_enrichment_fault_isolation(db, cfg, fixture_audio):
    def _boom(raw_title, cfg, channel=None, system_prompt=None):
        raise LLMError("ollama unreachable")

    worker = _worker(db, cfg, fixture_audio, clean_tags_fn=_boom)
    result = enqueue(db, RICK)

    assert worker.process_one() is True   # download -> ready
    assert worker.process_one() is True   # enrich: loudness + bpm flip (progress), tags fail

    row = db.conn().execute("SELECT * FROM tracks WHERE id = ?", (result["id"],)).fetchone()
    assert row["status"] == "ready"       # still playable; enrichment is non-fatal
    assert row["loudness_done"] == 1
    assert row["bpm"] is not None and row["bpm"] > 0
    assert row["tags_cleaned"] == 0
    assert "tags" in (row["error_msg"] or "")

    # only tags remain pending; it fails again -> no progress -> worker settles
    assert worker.process_one() is False


def _unfixable(raw_title, cfg, channel=None, system_prompt=None):
    raise TagValidationError("model returned null artist after 3 attempts")


def test_unfixable_tags_fall_back_to_channel_and_settle(db, cfg, fixture_audio):
    """A deterministic TagValidationError must NOT re-queue forever (it would hammer the LLM
    every idle pass and starve later tracks). The worker gives up with the channel as artist,
    flips tags_cleaned=1, and the track leaves the enrichment queue."""
    worker = _worker(db, cfg, fixture_audio, clean_tags_fn=_unfixable, channel="Rick Astley")
    result = enqueue(db, RICK)
    _drain(worker)   # would never settle if the failure re-queued forever

    row = db.conn().execute("SELECT * FROM tracks WHERE id = ?", (result["id"],)).fetchone()
    assert row["status"] == "ready"
    assert row["tags_cleaned"] == 1                 # give-up is recorded as done, not retried
    assert row["artist"] == "Rick Astley"           # the channel, not "Unknown Artist"
    assert row["title"] == RAW_TITLE                # fall back to the raw title verbatim
    assert row["art_done"] == 1                     # downstream art/dedup still proceed
    assert row["fingerprint"]
    # and it's truly settled — no work left, no LLM re-hammering
    assert worker._claim_enrichable() is None
    assert worker.process_one() is False


def test_unfixable_tags_without_channel_use_unknown_artist(db, cfg, fixture_audio):
    """No channel captured (older track / missing metadata) → the literal placeholder."""
    worker = _worker(db, cfg, fixture_audio, clean_tags_fn=_unfixable, channel=None)
    result = enqueue(db, RICK)
    _drain(worker)

    row = db.conn().execute("SELECT * FROM tracks WHERE id = ?", (result["id"],)).fetchone()
    assert row["tags_cleaned"] == 1
    assert row["artist"] == "Unknown Artist"


def test_seeded_audition_skips_llm_and_uses_known_names(db, cfg, fixture_audio):
    """A row seeded with a known artist/title (R3 discovery searched YouTube for these exact
    Last.fm names) must use them verbatim and NEVER call the LLM clean pass — which tends to mangle
    the bare song titles of '– Topic' auto-uploads into an empty artist. The seed is still written
    to the file so a promoted audition exports clean ID3."""
    def _must_not_run(raw_title, cfg, channel=None, system_prompt=None):
        raise AssertionError("seeded row must not invoke the LLM tag-cleanup")

    worker = _worker(db, cfg, fixture_audio, clean_tags_fn=_must_not_run, channel="OPENERS")
    result = enqueue(db, RICK, source_kind="audition", discovered_via="lastfm:tag:techno",
                     artist="Durante", title="Split Wick")
    _drain(worker)

    row = db.conn().execute("SELECT * FROM tracks WHERE id = ?", (result["id"],)).fetchone()
    assert row["tags_cleaned"] == 1
    assert row["artist"] == "Durante"               # the Last.fm name, not the YouTube title/channel
    assert row["title"] == "Split Wick"
    assert row["fingerprint"]                        # dedup still keys off the canonical names
    audio = mutagen.File(row["filepath"], easy=True)
    assert audio["artist"] == ["Durante"] and audio["title"] == ["Split Wick"]   # written to file


def test_successful_clean_does_not_leak_channel(db, cfg, fixture_audio):
    """When cleanup succeeds, the cleaned artist wins — the channel hint never overrides it."""
    worker = _worker(db, cfg, fixture_audio, channel="SomeVEVOChannel")  # default fake = CLEAN
    enqueue(db, RICK)
    _drain(worker)

    row = db.conn().execute("SELECT artist FROM tracks WHERE youtube_id = ?",
                            ("dQw4w9WgXcQ",)).fetchone()
    assert row["artist"] == "Rick Astley"           # CLEAN.artist, not the channel


# ---- R2 characterization + Last.fm enrichment -------------------------------

def test_lastfm_tags_populate_when_active(db, cfg, fixture_audio):
    """With a key configured (cfg.lastfm.active), the worker stores the crowd tags + flag."""
    active = _active_lastfm(cfg)
    worker = _worker(db, active, fixture_audio)
    enqueue(db, RICK)
    _drain(worker)

    row = db.conn().execute("SELECT lastfm_tags, lastfm_done FROM tracks "
                            "WHERE youtube_id = ?", ("dQw4w9WgXcQ",)).fetchone()
    assert json.loads(row["lastfm_tags"]) == ["pop", "80s", "dance"]
    assert row["lastfm_done"] == 1


def test_lastfm_skipped_when_inactive(db, cfg, fixture_audio):
    """No key (default test cfg) → the pass never runs and never wedges the enrich queue:
    lastfm_done stays 0, lastfm_tags NULL, and the track still settles (the dynamic predicate
    omits the lastfm clause, so it isn't re-selected forever for a no-op pass)."""
    worker = _worker(db, cfg, fixture_audio)
    enqueue(db, RICK)
    _drain(worker)

    row = db.conn().execute("SELECT lastfm_tags, lastfm_done FROM tracks "
                            "WHERE youtube_id = ?", ("dQw4w9WgXcQ",)).fetchone()
    assert row["lastfm_tags"] is None
    assert row["lastfm_done"] == 0
    assert worker._claim_enrichable() is None      # not wedged
    assert worker.process_one() is False


def test_lastfm_empty_result_marks_done_and_settles(db, cfg, fixture_audio):
    """A *completed* but empty query (artist Last.fm has no tags for) is terminal: flip
    lastfm_done so it doesn't loop forever and starve the rest of the enrich queue."""
    active = _active_lastfm(cfg)
    worker = _worker(db, active, fixture_audio, lastfm_fn=lambda artist, cfg: [])
    enqueue(db, RICK)
    _drain(worker)   # would never settle if empty kept re-queuing

    row = db.conn().execute("SELECT lastfm_tags, lastfm_done FROM tracks WHERE youtube_id = ?",
                            ("dQw4w9WgXcQ",)).fetchone()
    assert row["lastfm_done"] == 1                  # completed → done
    assert row["lastfm_tags"] is None              # nothing stored for an empty result
    assert worker._claim_enrichable() is None       # not wedged
    assert worker.process_one() is False


def test_lastfm_transient_failure_retries_next_pass(db, cfg, fixture_audio):
    """A transient HTTP failure (None) must leave lastfm_done=0 to retry on a later pass."""
    active = _active_lastfm(cfg)
    worker = _worker(db, active, fixture_audio, lastfm_fn=lambda artist, cfg: None)
    enqueue(db, RICK)
    _drain(worker)

    row = db.conn().execute("SELECT lastfm_done FROM tracks WHERE youtube_id = ?",
                            ("dQw4w9WgXcQ",)).fetchone()
    assert row["lastfm_done"] == 0                  # not marked done → a later pass re-fetches


def test_notes_distill_unions_into_reason_tags(db, cfg, fixture_audio):
    """Adding notes (what the feedback endpoint does: set chips + notes, reset chars_done) makes
    the worker re-characterize and UNION the distilled chips with the user's chips — never dropping
    the user's."""
    worker = _worker(db, cfg, fixture_audio)
    result = enqueue(db, RICK)
    _drain(worker)   # first pass: no notes → no distilled chips

    # Mimic POST /feedback with a note + a user chip, which resets chars_done.
    db.conn().execute(
        "UPDATE tracks SET reason_tags = ?, notes = ?, chars_done = 0 WHERE id = ?",
        (json.dumps(["too_poppy"]), "loved the breakdown", result["id"]),
    )
    db.conn().commit()
    _drain(worker)

    row = db.conn().execute("SELECT reason_tags, chars_done FROM tracks WHERE id = ?",
                            (result["id"],)).fetchone()
    assert row["chars_done"] == 1
    # user chip preserved + the distilled chip appended (order-stable union)
    assert json.loads(row["reason_tags"]) == ["too_poppy", "great_highs"]


def _uncharacterizable(raw_title, cfg, *, artist=None, title=None, channel=None, notes=None,
                       system_prompt=None):
    raise TagValidationError("model returned junk after retries")


def test_uncharacterizable_marks_done_with_nulls_and_settles(db, cfg, fixture_audio):
    """A deterministic characterization failure must mark the track done (nulls), not loop the LLM."""
    worker = _worker(db, cfg, fixture_audio, characterize_fn=_uncharacterizable)
    result = enqueue(db, RICK)
    _drain(worker)

    row = db.conn().execute("SELECT genre, mood, chars_done FROM tracks WHERE id = ?",
                            (result["id"],)).fetchone()
    assert row["genre"] is None and row["mood"] is None
    assert row["chars_done"] == 1                   # give-up recorded as done, not retried
    assert worker._claim_enrichable() is None
    assert worker.process_one() is False


def test_characterize_unfixable_does_not_block_lastfm(db, cfg, fixture_audio):
    """Fault isolation across the two R2 processors: a dead characterizer still lets Last.fm run."""
    active = _active_lastfm(cfg)
    worker = _worker(db, active, fixture_audio, characterize_fn=_uncharacterizable)
    enqueue(db, RICK)
    _drain(worker)

    row = db.conn().execute("SELECT chars_done, lastfm_done FROM tracks "
                            "WHERE youtube_id = ?", ("dQw4w9WgXcQ",)).fetchone()
    assert row["chars_done"] == 1                   # terminal give-up
    assert row["lastfm_done"] == 1                  # the other processor still completed


def test_merge_reason_tags_unions_order_stable():
    assert Worker._merge_reason_tags(json.dumps(["a", "b"]), ["b", "c"]) == ["a", "b", "c"]
    assert Worker._merge_reason_tags(None, ["x"]) == ["x"]
    assert Worker._merge_reason_tags(json.dumps(["a"]), []) == ["a"]
    assert Worker._merge_reason_tags("not json", ["a"]) == ["a"]   # corrupt JSON tolerated


def test_characterize_validate_retry_then_succeeds(cfg):
    replies = iter([
        "not json at all",
        '{"genre":"electronic","subgenre":"drum and bass","mood":"dark","reason_tags":[]}',
    ])
    chars = characterize("Noisia - Stigma", cfg, chat=lambda m, c: next(replies), retries=2)
    assert chars.genre == "electronic"
    assert chars.subgenre == "drum and bass"
    assert chars.reason_tags == []


def test_characterize_distills_notes_into_chips(cfg):
    seen = {}

    def chat(messages, cfg):
        seen["user"] = messages[-1]["content"]
        return '{"genre":"electronic","subgenre":null,"mood":"dark","reason_tags":["great_highs"]}'

    chars = characterize("raw", cfg, chat=chat, notes="amazing high frequencies")
    assert chars.reason_tags == ["great_highs"]
    assert "amazing high frequencies" in seen["user"]   # the notes actually reached the prompt


def test_characterize_raises_tag_validation_error_after_exhausting_retries(cfg):
    with pytest.raises(TagValidationError):
        characterize("raw", cfg, chat=lambda m, c: "never valid", retries=2)


def test_characterize_accepts_canonical_freeform_and_tag_targeted_chips(cfg):
    """chip-vocab-v2 distill: the prompt steers toward canonical + tag-targeted chips, but the schema
    still accepts a mix of canonical (`too_mellow`), free-form (`wonky_mix`), and tag-targeted
    (`tag:-soundtrack`) forms — all are just strings, so `_validate_retry` passes them through."""
    seen = {}

    def chat(messages, cfg):
        seen["system"] = messages[0]["content"]
        return ('{"genre":"electronic","subgenre":"neurofunk","mood":"dark",'
                '"reason_tags":["too_mellow","tag:-soundtrack","tag:+neurofunk","wonky_mix"]}')

    chars = characterize("raw", cfg, chat=chat, notes="too chilled, sounds like a film score")
    assert chars.reason_tags == ["too_mellow", "tag:-soundtrack", "tag:+neurofunk", "wonky_mix"]
    # The v2 prompt actually names the canonical vocab + the tag-targeted grammar.
    assert "too_mellow" in seen["system"] and "tag:-" in seen["system"]


def test_redistill_notes_one_shot_fires_once_and_is_idempotent(db):
    """chip-vocab-v2 one-shot: reset chars_done only for RATED + NOTED tracks, once, settings-gated."""
    from cadence import worker as worker_mod
    from cadence.db import get_setting

    rated_noted = _insert(db, youtube_id="ratednote01", feedback=1,
                          notes="loved the drop", chars_done=1)
    rated_nonote = _insert(db, youtube_id="ratednonote", feedback=-1, chars_done=1)
    unrated_noted = _insert(db, youtube_id="unratednote", feedback=None,
                            notes="some prose", chars_done=1)
    blank_note = _insert(db, youtube_id="blanknote01", feedback=2, notes="   ", chars_done=1)

    n = worker_mod.redistill_notes_for_chips_v2(db)
    assert n == 1                                            # only the rated + real-note row
    assert get_setting(db.conn(), worker_mod.CHIPS_V2_REDISTILL_KEY) is not None

    def _chars(tid):
        return db.conn().execute("SELECT chars_done FROM tracks WHERE id = ?", (tid,)).fetchone()[0]

    assert _chars(rated_noted) == 0                          # marked for re-distill
    assert _chars(rated_nonote) == 1                         # no note → untouched
    assert _chars(unrated_noted) == 1                        # unrated → untouched
    assert _chars(blank_note) == 1                           # whitespace-only note → untouched

    # Re-firing is a no-op even after the flags were re-set — settings-gated idempotency.
    db.conn().execute("UPDATE tracks SET chars_done = 1 WHERE id = ?", (rated_noted,))
    db.conn().commit()
    assert worker_mod.redistill_notes_for_chips_v2(db) == 0
    assert _chars(rated_noted) == 1                          # not touched the second time


# ---- LLM librarian: structured-output validate-and-retry (never regex) ------

def test_clean_tags_retries_then_succeeds(cfg):
    replies = iter([
        "here you go: not actually json",                                  # unparseable
        '{"artist":"Daft Punk","title":"Around the World","album":null,"year":null}',
    ])

    def chat(messages, cfg):
        return next(replies)

    tags = clean_tags("Daft Punk - Around the World", cfg, chat=chat, retries=2)
    assert tags.artist == "Daft Punk"
    assert tags.title == "Around the World"
    assert tags.album is None and tags.year is None


def test_clean_tags_retries_on_schema_violation(cfg):
    replies = iter([
        '{"artist":"A"}',                              # valid JSON, missing required `title`
        '{"artist":"A","title":"T","album":null,"year":null}',
    ])

    def chat(messages, cfg):
        return next(replies)

    tags = clean_tags("raw", cfg, chat=chat, retries=2)
    assert tags.title == "T"


def test_clean_tags_raises_tag_validation_error_after_exhausting_retries(cfg):
    # A deterministic schema failure raises the *specific* TagValidationError (a LLMError
    # subclass) so the worker can tell it apart from a transient transport error and give up.
    def chat(messages, cfg):
        return "never valid"

    with pytest.raises(TagValidationError):
        clean_tags("raw", cfg, chat=chat, retries=2)


def test_clean_tags_transport_error_stays_plain_llmerror(cfg):
    # A transport/shape failure must NOT be a TagValidationError — it's transient, the worker
    # should keep retrying it rather than fall back to placeholder tags.
    def chat(messages, cfg):
        raise LLMError("ollama unreachable")

    with pytest.raises(LLMError) as exc:
        clean_tags("raw", cfg, chat=chat, retries=2)
    assert not isinstance(exc.value, TagValidationError)


def test_clean_tags_passes_channel_hint_into_prompt(cfg):
    # The channel reaches the model as a hint so it can resolve the artist from a bare title.
    seen = {}

    def chat(messages, cfg):
        seen["user"] = messages[-1]["content"]
        return '{"artist":"Ratatat","title":"Neckbrace","album":null,"year":null}'

    tags = clean_tags("NECKBRACE", cfg, chat=chat, channel="Ratatat")
    assert tags.artist == "Ratatat"
    assert "Ratatat" in seen["user"]          # the hint was actually sent
    assert "NECKBRACE" in seen["user"]


def test_clean_tags_without_channel_omits_hint(cfg):
    seen = {}

    def chat(messages, cfg):
        seen["user"] = messages[-1]["content"]
        return '{"artist":"A","title":"T","album":null,"year":null}'

    clean_tags("A - T", cfg, chat=chat)       # no channel
    assert "channel" not in seen["user"].lower()


# ---- pipeline: channel extraction from yt-dlp metadata ----------------------

def test_pick_channel_prefers_channel_then_uploader():
    assert pipeline._pick_channel({"channel": "Ratatat", "uploader": "x"}) == "Ratatat"
    assert pipeline._pick_channel({"uploader": "Fallback Chan"}) == "Fallback Chan"
    assert pipeline._pick_channel({}) is None


def test_strip_topic_suffix():
    # YouTube-Music auto-channels are "<Artist> - Topic"; the suffix must go.
    assert pipeline._strip_topic("Daft Punk - Topic") == "Daft Punk"
    assert pipeline._strip_topic("Ratatat") == "Ratatat"
    assert pipeline._strip_topic(None) is None
    assert pipeline._strip_topic("") is None
    assert pipeline._strip_topic("   ") is None
    assert pipeline._pick_channel({"channel": "Daft Punk - Topic"}) == "Daft Punk"


# ---- tag embedding dispatches on container (opus / m4a / mp3) ---------------

def test_write_tags_across_containers(tmp_path, fixture_audio):
    tags = TagSet(artist="A", title="T", album="Alb", year=2001)

    opus = tmp_path / "x.opus"
    shutil.copy(fixture_audio, opus)
    write_tags(opus, tags)
    a = mutagen.File(str(opus), easy=True)
    assert a["artist"] == ["A"] and a["title"] == ["T"]
    assert a["album"] == ["Alb"] and a["date"] == ["2001"]

    m4a = tmp_path / "x.m4a"
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error",
                    "-i", str(fixture_audio), "-c:a", "aac", "-b:a", "128k", str(m4a)], check=True)
    write_tags(m4a, tags)
    a = mutagen.File(str(m4a), easy=True)
    assert a["artist"] == ["A"] and a["title"] == ["T"]

    mp3 = tmp_path / "x.mp3"
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error",
                    "-i", str(fixture_audio), "-c:a", "libmp3lame", str(mp3)], check=True)
    write_tags(mp3, tags)
    a = mutagen.File(str(mp3), easy=True)
    assert a["artist"] == ["A"] and a["title"] == ["T"]


# ---- real-DSP BPM sanity on a synthesized known-tempo signal ----------------

def test_detect_bpm_on_known_click_train(tmp_path):
    import numpy as np
    import soundfile as sf

    sr, bpm, dur = 22050, 120, 12
    y = np.zeros(int(sr * dur), dtype="float32")
    step = int(sr * 60 / bpm)
    click = np.hanning(220).astype("float32")
    for i in range(0, len(y) - len(click), step):
        y[i:i + len(click)] += click
    wav = tmp_path / "clicks.wav"
    sf.write(str(wav), y, sr)

    detected = pipeline.detect_bpm(wav)
    # tempo estimators land on a metrical multiple; accept the 120 family.
    assert detected > 0
    assert any(abs(detected - t) < 8 for t in (60, 120, 240))


# ---- dedup: a re-ingested duplicate is caught (§8 P2 gate) -------------------

SECOND = "https://youtu.be/abcdefghijk"  # different youtube_id, same song after cleanup


def test_dedup_catches_reingested_duplicate(db, cfg, fixture_audio):
    # Both URLs clean to the SAME tags (the librarian is mocked to CLEAN), so the second
    # ingest collides on the normalized artist+title key and gets demoted.
    worker = _worker(db, cfg, fixture_audio)
    first = enqueue(db, RICK)
    second = enqueue(db, SECOND)
    _drain(worker)

    r1 = db.conn().execute("SELECT * FROM tracks WHERE id = ?", (first["id"],)).fetchone()
    r2 = db.conn().execute("SELECT * FROM tracks WHERE id = ?", (second["id"],)).fetchone()

    assert r1["status"] == "ready"          # earliest ingest stays canonical
    assert r2["status"] == "duplicate"      # later copy demoted (excluded from P4 sync)
    assert r1["fingerprint"] == r2["fingerprint"]
    assert str(first["id"]) in (r2["error_msg"] or "")
    # a demoted duplicate skips the pointless art fetch
    assert r2["art_done"] == 0


def test_dedup_key_folds_case_accents_and_feat_clutter():
    assert dedup.dedup_key("Sigur Rós", "Hoppípolla") == dedup.dedup_key("sigur ros", "HOPPIPOLLA")
    assert (dedup.dedup_key("Eminem", "Lose Yourself (feat. Foo)")
            == dedup.dedup_key("EMINEM", "Lose Yourself"))
    # "with" is a title word, not a feat marker — must NOT be stripped
    assert dedup.dedup_key("X", "Gone with the Wind") != dedup.dedup_key("X", "Gone")
    assert dedup.dedup_key("A", "B") != dedup.dedup_key("A", "C")


# ---- album art: source ordering + container-agnostic embedding --------------

def test_fetch_art_prefers_cover_art_archive_when_tags_clean(cfg):
    calls = []

    def http_get(url, *, headers=None, params=None):
        calls.append(url)
        if "musicbrainz.org" in url:
            return b'{"recordings":[{"releases":[{"id":"REL-MBID"}]}]}'
        if "coverartarchive.org" in url:
            return b"COVERBYTES"
        return b"THUMB"

    img = art.fetch_art("vid12345678", "Daft Punk", "Around the World", cfg, http_get=http_get)
    assert img == b"COVERBYTES"
    assert not any("ytimg" in u for u in calls)  # never fell back to the thumbnail


def test_fetch_art_falls_back_to_youtube_thumbnail(cfg):
    def http_get(url, *, headers=None, params=None):
        if "musicbrainz.org" in url:
            return b'{"recordings":[]}'           # no MB match
        if "maxresdefault" in url:
            return None                           # not generated for this video
        if "hqdefault" in url:
            return b"THUMB"
        return None

    img = art.fetch_art("vid12345678", "Nobody", "Nothing", cfg, http_get=http_get)
    assert img == b"THUMB"


def test_embed_art_across_containers(tmp_path, fixture_audio):
    import mutagen.mp4

    opus = tmp_path / "x.opus"
    shutil.copy(fixture_audio, opus)
    art.embed_art(opus, FAKE_ART)
    assert mutagen.File(str(opus)).get("metadata_block_picture")

    m4a = tmp_path / "x.m4a"
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error",
                    "-i", str(fixture_audio), "-c:a", "aac", "-b:a", "128k", str(m4a)], check=True)
    art.embed_art(m4a, FAKE_ART)
    assert mutagen.mp4.MP4(str(m4a)).get("covr")

    mp3 = tmp_path / "x.mp3"
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error",
                    "-i", str(fixture_audio), "-c:a", "libmp3lame", str(mp3)], check=True)
    art.embed_art(mp3, FAKE_ART)
    assert mutagen.File(str(mp3)).tags.getall("APIC")
