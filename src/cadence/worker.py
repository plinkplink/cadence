"""The single background worker thread — serial queue drain (§8 Phase 1, §11).

The API only writes `queued` rows; this thread is the *only* writer of status transitions
and derived fields. yt-dlp/ffprobe run here as blocking subprocesses, never on the event
loop. Serial drain = zero contention to reason about (GPU/network are the bottleneck).

Status machine per track:
    queued -> downloading -> downloaded -> processing -> ready
On transient failure: increment `attempts`, exponential backoff, retry; only after
`[worker].max_attempts` set status='error' with captured stderr in `error_msg`. The worker
never crashes on a track failure.

Phase 2 adds a second drain tier: once the queue is empty, the worker enriches `ready`
tracks (loudness measure, BPM, LLM tag cleanup, album art, dedup), keyed off the §6
flags/values so it's idempotent and self-healing. Phase 3 adds auto-silence-trim detection
to the same tier; R2 adds LLM characterization + Last.fm tags; R3 adds drop detection
(`preview_start_sec`). `ready` stays the terminal status — enrichment fills nullable columns
without a new state. Downloads are prioritized over enrichment.

When even enrichment is idle, the worker tops up the R3 audition queue from the discovery
generator if it's run below the low-water mark (cooldown-guarded; off unless configured).

Pipeline seams (`download`/`probe`/`measure_loudness`/`detect_bpm`/`detect_silence`/
`detect_drop`/`clean_tags`/`write_tags`/`characterize`/`lastfm_tags`/`fetch_art`/`embed_art`)
and `sleep` are injected so the gate test can substitute deterministic fakes.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Callable

from . import art, dedup, discover, eval, lastfm, librarian, monitor, pipeline, taste
from .config import Config
from .db import Database, get_setting, set_setting
from .librarian import Characterization, TagSet

# settings key holding the dashboard-editable librarian system prompt (see db.settings table).
LIBRARIAN_PROMPT_KEY = "librarian_system_prompt"
from .pipeline import AudioFacts, DownloadResult, PipelineError

log = logging.getLogger("cadence.worker")

_POLL_INTERVAL_S = 5.0  # fallback wakeup if a notify() is ever missed

# One-shot, settings-gated: re-distill the 106 rated tracks whose prose notes were distilled under
# the pre-v2 freeform chip regime, so they benefit from the canonical-vocabulary + tag-targeted
# distillation prompt (chip-vocab-v2). Fires once (key absent), then never again.
CHIPS_V2_REDISTILL_KEY = "chips_v2_redistilled"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def redistill_notes_for_chips_v2(db: Database) -> int:
    """One-shot at startup: mark rated+noted tracks for re-characterization under the v2 prompt.

    Idempotent + settings-gated (the same pattern as other one-time passes): if `chips_v2_redistilled`
    is already set, this is a no-op and returns 0. Otherwise it resets ``chars_done = 0`` for every
    RATED (🔥/👍/👎) track carrying a non-empty note, and stamps the key so a later restart never
    re-fires. The worker's existing characterize idle pass then re-distills those notes against the v2
    canonical/tag-targeted prompt using the real LAN Ollama — no new write path, the worker owns
    enrichment, and `_merge_reason_tags` UNIONS the fresh chips with any user-tapped ones (never
    clobbers them). Only `chars_done` is touched here (not `updated_at`); the subsequent worker pass
    bumps `updated_at` exactly as an ordinary note-edit re-distill already does. Returns the row count.
    """
    conn = db.conn()
    if get_setting(conn, CHIPS_V2_REDISTILL_KEY) is not None:
        return 0
    cur = conn.execute(
        "UPDATE tracks SET chars_done = 0 "
        "WHERE feedback IN (-1, 1, 2) AND notes IS NOT NULL AND TRIM(notes) != ''"
    )
    n = cur.rowcount
    set_setting(conn, CHIPS_V2_REDISTILL_KEY, _utc_now_iso())
    conn.commit()
    log.info("chips-v2 one-shot: reset chars_done for %d rated+noted track(s) to re-distill", n)
    return n


class Worker:
    def __init__(
        self,
        db: Database,
        cfg: Config,
        *,
        download: Callable[..., DownloadResult] = pipeline.download,
        probe: Callable[..., AudioFacts] = pipeline.probe,
        measure_loudness: Callable[..., float] = pipeline.measure_loudness,
        detect_bpm: Callable[..., float] = pipeline.detect_bpm,
        extract_features: Callable[..., list[float]] = pipeline.extract_audio_features,
        detect_silence: Callable[..., tuple[float, float]] = pipeline.detect_silence_trim,
        detect_drop: Callable[..., float] = pipeline.detect_drop,
        clean_tags: Callable[..., TagSet] = librarian.clean_tags,
        write_tags: Callable[..., None] = librarian.write_tags,
        characterize: Callable[..., Characterization] = librarian.characterize,
        lastfm_tags: Callable[..., list[str]] = lastfm.top_tags,
        fetch_art: Callable[..., bytes | None] = art.fetch_art,
        embed_art: Callable[..., None] = art.embed_art,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.db = db
        self.cfg = cfg
        self._download = download
        self._probe = probe
        self._measure_loudness = measure_loudness
        self._detect_bpm = detect_bpm
        self._extract_features = extract_features
        self._detect_silence = detect_silence
        self._detect_drop = detect_drop
        self._clean_tags = clean_tags
        self._write_tags = write_tags
        self._characterize = characterize
        self._lastfm_tags = lastfm_tags
        self._fetch_art = fetch_art
        self._embed_art = embed_art
        self._sleep = sleep
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_refill_at: float | None = None  # monotonic clock of the last auto-refill
        self._last_monitor_at: float | None = None  # monotonic clock of the last playlist check

    # ---- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="cadence-worker", daemon=True)
        self._thread.start()
        log.info("worker thread started")

    def notify(self) -> None:
        """Wake the worker (called by /enqueue after inserting a queued row)."""
        self._wake.set()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=timeout)
        log.info("worker thread stopped")

    # ---- main loop ----------------------------------------------------------

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                processed = self.process_one()
            except Exception:  # belt-and-braces: a track must never kill the worker
                log.exception("unexpected error draining queue")
                processed = False
            if not processed:
                self._wake.wait(timeout=_POLL_INTERVAL_S)
                self._wake.clear()

    def process_one(self) -> bool:
        """Advance the queue by one unit of work. Returns False when nothing was done.

        Two-tier serial drain: new downloads are prioritized over enrichment (drain fresh
        work first, enrich when idle). Synchronous and self-contained so tests can drive it
        without threads. A False return puts the worker to sleep on `_POLL_INTERVAL_S`,
        which is also the gentle retry cadence for a stuck enrichment (e.g. Ollama down).
        """
        row = self._claim_next()
        if row is not None:
            self._process(dict(row))
            return True

        row = self._claim_enrichable()
        if row is not None:
            return self._enrich(dict(row))

        # Fully idle: rebuild the taste profile first if enough new ratings have accrued (R4a),
        # then score any freshly-enriched auditions against it (R4b), then top up the audition queue
        # if it's run low (R3). A rebuild nulls audition scores, so the next iteration's scoring pass
        # re-ranks the whole queue against the new profile. Each step enqueues/writes work the next
        # loop iterations pick up.
        if self._maybe_refresh_taste_profile():
            return True
        if self._maybe_score_auditions():
            return True
        if self._maybe_check_playlists():
            return True
        if self._maybe_fetch_disliked_similar():
            return True
        return self._maybe_refill_auditions()

    def _maybe_refresh_taste_profile(self) -> bool:
        """Rebuild the R4a taste profile when `ratings_since_profile` hits the configured threshold.

        Idle-tier only (called after downloads + enrichment are drained). The deterministic floor
        in `taste.build_profile` means this still settles the counter even with Ollama down, so it
        never re-fires on the same backlog. Best-effort: a failure must never kill the worker.
        Returns True iff a rebuild ran (so the loop comes back around)."""
        n = self.cfg.discovery.profile_refresh_every_n
        if n <= 0 or taste.ratings_since_profile(self.db.conn()) < n:
            return False
        try:
            taste.build_profile(self.db, self.cfg)
            # The weights just changed — every cached audition score is stale. Null them so the
            # R4b scoring pass re-ranks the queue against the fresh profile on the next iteration.
            discover.clear_audition_scores(self.db)
            # Roadmap #1: re-grade the scorer against the rated tracks at the same seam. The
            # back-test is cheap + deterministic, so recompute the AUC/calibration on every rebuild.
            eval.recompute_and_store(self.db, self.cfg)
        except Exception:  # taste build is best-effort — a failure must never kill the worker
            log.exception("taste profile refresh failed")
            # Settle the counter anyway so a persistent failure doesn't refire every idle pass.
            set_setting(self.db.conn(), taste.COUNTER_KEY, "0")
        return True

    def _maybe_score_auditions(self) -> bool:
        """Score freshly-enriched, unscored auditions against the taste profile (R4b idle pass).

        Idle-tier only (auditions aren't time-critical, and scoring needs the BPM/tags enrichment
        fills in). Best-effort: a failure must never kill the worker. Returns True iff it scored at
        least one row (so the loop comes back around). Gated on discovery being enabled — a non-
        discovery install has no audition queue to rank."""
        if not self.cfg.discovery.enabled:
            return False
        try:
            return discover.score_auditions(self.db, self.cfg) > 0
        except Exception:  # scoring is best-effort — a failure must never kill the worker
            log.exception("audition scoring failed")
            return False

    def _maybe_refill_auditions(self) -> bool:
        """Auto-refill the audition queue when it's run below the low-water mark (R3).

        Only fires when the worker is fully idle (called last in `process_one`), discovery is on
        with at least one candidate provider reachable (`discover.sources_available` — Last.fm keyed
        or ListenBrainz enabled), auto-refill is on, and a cooldown has elapsed. The cooldown is
        stamped *before* the refill runs — so even a dry run (no new candidates found) holds off the
        next attempt, the backstop against hammering the source APIs/yt-dlp when discovery is tapped
        out. Returns True iff it enqueued something (so the loop comes back around to drain it).
        """
        d = self.cfg.discovery
        if not (d.enabled and d.auto_refill and discover.sources_available(self.cfg)):
            return False
        now = time.monotonic()
        if self._last_refill_at is not None and now - self._last_refill_at < d.cooldown_sec:
            return False
        if discover.count_unrated_auditions(self.db) >= d.low_water_mark:
            return False
        self._last_refill_at = now
        try:
            result = discover.refill_auditions(self.db, self.cfg)
        except Exception:  # discovery is best-effort — a failure must never kill the worker
            log.exception("audition auto-refill failed")
            return False
        return result.enqueued > 0

    def _maybe_fetch_disliked_similar(self) -> bool:
        """Seed disliked artists' similar lists into the cache — the graph-affinity unlock (idle tier).

        Populates the *negative* side of `build_neighbor_affinity` so the graph term can clear its
        self-gate. Idle-tier only (never time-critical) and gated on discovery being on with Last.fm
        reachable — a keyless install has nothing to fetch. `discover.fetch_disliked_similar` bounds
        itself to `[discovery].disliked_seed_batch` calls per pass (0 disables), so coverage drips in
        over successive idle cycles without starving the queue (downloads are re-checked first every
        loop) or hammering Last.fm. Best-effort: a failure must never kill the worker. Returns True
        iff it fetched at least one list (so the loop comes back around for the next batch)."""
        if not (self.cfg.discovery.enabled and self.cfg.lastfm.active):
            return False
        try:
            return discover.fetch_disliked_similar(self.db, self.cfg) > 0
        except Exception:  # best-effort — a failure must never kill the worker
            log.exception("disliked-seed similar fetch failed")
            return False

    def _maybe_check_playlists(self) -> bool:
        """Diff enabled monitored playlists against the archive and enqueue the delta (Phase 4).

        Idle-tier only (the user's own playlists aren't time-critical). A cheap monotonic throttle
        keeps the pass from re-querying the DB / reading the archive every idle wakeup; the *real*
        per-playlist cooldown is the persistent `last_checked_at` inside `check_playlists`, so it
        survives restarts. Best-effort: a failure must never kill the worker. Returns True iff it
        enqueued something (so the loop comes back around to drain the new downloads)."""
        m = self.cfg.monitor
        if not m.enabled:
            return False
        now = time.monotonic()
        if self._last_monitor_at is not None and now - self._last_monitor_at < m.interval_sec:
            return False
        self._last_monitor_at = now
        try:
            result = monitor.check_playlists(self.db, self.cfg)
        except Exception:  # monitoring is best-effort — a failure must never kill the worker
            log.exception("playlist monitor check failed")
            return False
        return result.enqueued > 0

    # ---- per-track processing ----------------------------------------------

    def _process(self, row: dict) -> None:
        track_id = row["id"]
        youtube_id = row["youtube_id"]
        url = row["source_url"]
        max_attempts = self.cfg.worker.max_attempts

        for attempt in range(1, max_attempts + 1):
            try:
                self._run_pipeline(track_id, youtube_id, url)
                log.info("track %s (%s) ready", track_id, youtube_id)
                return
            except PipelineError as e:
                self._set(track_id, attempts=attempt, error_msg=str(e))
                log.warning("track %s attempt %d/%d failed: %s",
                            track_id, attempt, max_attempts, e)
                if attempt >= max_attempts:
                    self._set(track_id, status="error")
                    log.error("track %s gave up after %d attempts", track_id, max_attempts)
                    return
                self._sleep(self.cfg.worker.backoff_base_s * (2 ** (attempt - 1)))

    def _run_pipeline(self, track_id: int, youtube_id: str, url: str) -> None:
        self._set(track_id, status="downloading", error_msg=None)
        result = self._download(youtube_id, url, self.cfg.paths.library_dir, self.cfg)
        self._set(
            track_id,
            status="downloaded",
            raw_title=result.raw_title,
            channel=result.channel,
            filepath=str(result.path),
        )

        self._set(track_id, status="processing")
        facts = self._probe(result.path)
        self._set(
            track_id,
            status="ready",
            duration_sec=facts.duration_sec,
            audio_format=facts.audio_format,
            audio_codec=facts.audio_codec,
            bitrate_kbps=facts.bitrate_kbps,
        )

    # ---- per-track enrichment (Phase 2) -------------------------------------

    def _enrich(self, row: dict) -> bool:
        """Run the pending enrichment processors for one `ready` track.

        Each processor is independent and fault-isolated: a failure in one is logged and
        recorded in error_msg but does NOT block the others. Each is keyed off its §6
        flag/value so the pass is idempotent and only does outstanding work. Returns True
        iff at least one field was populated this pass (so the worker keeps moving); a
        no-progress pass returns False, throttling stuck work to the poll interval.
        """
        track_id = row["id"]
        path = row["filepath"]
        progress = False

        if not path:
            log.warning("track %s is ready but has no filepath; skipping enrichment", track_id)
            return False

        # Art and dedup depend on clean tags (§8 mini-DAG). Track the cleaned artist/title
        # so a track whose tags land *this* pass can also get art/dedup next pass.
        tags_ok = bool(row["tags_cleaned"])
        artist, title = row["artist"], row["title"]

        # Loudness: measure + store (gain is baked in at Phase 4 export, not here).
        if not row["loudness_done"]:
            try:
                lufs = self._measure_loudness(path, self.cfg)
                self._set(track_id, loudness_lufs=lufs, loudness_done=1)
                log.info("track %s loudness measured: %.1f LUFS", track_id, lufs)
                progress = True
            except PipelineError as e:
                self._set(track_id, error_msg=f"loudness: {e}")
                log.warning("track %s loudness measurement failed: %s", track_id, e)

        # BPM: librosa tempo estimate.
        if row["bpm"] is None:
            try:
                bpm = self._detect_bpm(path)
                self._set(track_id, bpm=bpm)
                log.info("track %s BPM detected: %.1f", track_id, bpm)
                progress = True
            except PipelineError as e:
                self._set(track_id, error_msg=f"bpm: {e}")
                log.warning("track %s BPM detection failed: %s", track_id, e)

        # Roadmap #8 acoustic taste vector: the compact librosa content descriptor, from the same
        # ffmpeg→WAV path BPM uses. Best-effort and fault-isolated like the others — `features_done`
        # flips only on a successful extraction; a transient DSP failure is logged and retried on a
        # later idle pass (mirrors the BPM pass, its closest sibling). The vector is stored as JSON;
        # the nearest-centroid `acoustic_term` reads it at scoring time. Never bakes audio → the
        # library stays a pristine bitstream.
        if not row["features_done"]:
            try:
                features = self._extract_features(path)
                self._set(track_id, audio_features=json.dumps(features), features_done=1)
                log.info("track %s acoustic features extracted (%d dims)", track_id, len(features))
                progress = True
            except PipelineError as e:
                self._set(track_id, error_msg=f"features: {e}")
                log.warning("track %s feature extraction failed: %s", track_id, e)

        # Auto-silence-trim: detect leading/trailing silence and store the trim points
        # (measure-only; the cut is applied at Phase 4 export, like loudness gain). Tag-
        # independent and order-free, alongside loudness/BPM. `trim_start_sec IS NULL` is the
        # done-flag — the §6 column doubles as the flag, like dedup's `fingerprint` — so it
        # runs exactly once and a later manual trim (Phase 4 dashboard) is never clobbered.
        if row["trim_start_sec"] is None and row["duration_sec"] is not None:
            try:
                start, end = self._detect_silence(path, row["duration_sec"], self.cfg)
                self._set(track_id, trim_start_sec=start, trim_end_sec=end)
                log.info("track %s trim window: [%.2f, %.2f]", track_id, start, end)
                progress = True
            except PipelineError as e:
                self._set(track_id, error_msg=f"trim: {e}")
                log.warning("track %s silence detection failed: %s", track_id, e)

        # R3 preview start ("the drop"): where the audition preview should open, so the buildup
        # the user wants to skip is skipped. `preview_start_sec IS NULL` is the done-flag (the §6
        # column doubles as the flag, like trim). Real librosa RMS-step detection with a cheap
        # positional fallback so the flag ALWAYS settles in one pass — never requeues, never loops.
        if row["preview_start_sec"] is None and row["duration_sec"] is not None:
            try:
                start = self._detect_drop(path)
            except PipelineError as e:
                start = max(row["trim_start_sec"] or 0.0, 0.25 * row["duration_sec"])
                log.info("track %s drop inconclusive (%s); heuristic start=%.2f",
                         track_id, e, start)
            self._set(track_id, preview_start_sec=start)
            log.info("track %s preview start: %.2f sec", track_id, start)
            progress = True

        # LLM tag cleanup: raw_title -> structured tags, embedded in the file.
        if not row["tags_cleaned"]:
            tags = None
            seed_artist = (row["artist"] or "").strip()
            seed_title = (row["title"] or "").strip()
            if seed_artist and seed_title:
                # The row was seeded with canonical names by the discovery generator (it searched
                # YouTube for this exact Last.fm artist/title). Trust them — skip the LLM parse,
                # which tends to mangle the bare song titles of '– Topic' uploads into an empty
                # artist. Still written to the file below so a promoted audition exports clean ID3.
                tags = TagSet(artist=seed_artist, title=seed_title)
                log.info("track %s tags seeded from discovery: %s — %s",
                         track_id, seed_artist, seed_title)
            else:
                try:
                    # The channel/uploader is a hint: it's often the artist (esp. YouTube-Music
                    # '<Artist> - Topic' uploads), so feeding it lets the model resolve a real
                    # name for many otherwise-unparseable titles. The system prompt is whatever the
                    # user last saved in the dashboard (falls back to the built-in default).
                    tags = self._clean_tags(
                        row["raw_title"], self.cfg,
                        channel=row["channel"],
                        system_prompt=self._librarian_prompt(),
                    )
                except librarian.TagValidationError as e:
                    # Deterministic failure: the model can't parse this title into valid tags
                    # (e.g. a bare/non-music title). Re-queuing it would hammer the LLM every
                    # idle pass forever and block later tracks. Give up with the channel as the
                    # artist (far better than 'Unknown Artist' for by-artist browsing) so the
                    # track still gets a name + thumbnail art and leaves the enrich queue.
                    tags = TagSet(artist=row["channel"] or "Unknown Artist", title=row["raw_title"])
                    log.info("track %s: tags unfixable (%s); fallback artist=%r",
                             track_id, e, tags.artist)
                except PipelineError as e:  # transient (transport/shape) — retry on a later pass
                    self._set(track_id, error_msg=f"tags: {e}")
                    log.warning("track %s tag cleanup failed (will retry): %s", track_id, e)
            if tags is not None:
                try:
                    self._write_tags(path, tags)
                    self._set(
                        track_id,
                        artist=tags.artist,
                        title=tags.title,
                        album=tags.album,
                        year=tags.year,
                        tags_cleaned=1,
                    )
                    log.info("track %s tags set: %s — %s", track_id, tags.artist, tags.title)
                    tags_ok, artist, title = True, tags.artist, tags.title
                    progress = True
                except PipelineError as e:
                    self._set(track_id, error_msg=f"tags: write failed: {e}")
                    log.warning("track %s tag write failed: %s", track_id, e)

        # Dedup: three escalating tiers keyed on cleaned tags + (when fpcalc is present) audio.
        # Needs clean tags. A non-null `fingerprint` (the exact tag key) is the done-flag, so
        # this whole block runs exactly once per track. Run before art so a demoted duplicate
        # skips the pointless cover fetch. See dedup.py for the tier rationale.
        is_duplicate = False
        if tags_ok and row["fingerprint"] is None:
            key = dedup.dedup_key(artist, title)
            updates: dict = {"fingerprint": key}     # exact key doubles as the done-flag
            conn = self.db.conn()

            # Tier 1: exact normalized-key collision → auto-demote (highest confidence).
            original = dedup.find_duplicate(conn, track_id, key)

            # Tier 3 print: compute + store the acoustic fingerprint whenever fpcalc can produce
            # one (best-effort; None when the binary is absent or the clip is too short). Stored
            # even on a tier-1 hit so it's never re-run, and so later tracks can match this row.
            fp = None
            if self.cfg.dedup.acoustic_enabled:
                fp = dedup.fpcalc_fingerprint(path, length_sec=self.cfg.dedup.acoustic_length_sec)
                if fp is not None:
                    updates["acoustid_fingerprint"] = dedup.encode_fp(fp)

            # Tier 3 match: audio proof of the same recording → auto-demote (only if tier 1 didn't
            # already catch it). More reliable than tags, so auto-demote at a high threshold.
            if original is None and fp is not None:
                original = dedup.find_acoustic_duplicate(
                    conn, track_id, fp, threshold=self.cfg.dedup.acoustic_threshold)
                if original is not None:
                    log.info("track %s acoustically matches track %s", track_id, original)

            if original is not None:
                is_duplicate = True
                updates.update(status="duplicate", error_msg=f"duplicate of track {original}")
                log.info("track %s is a duplicate of track %s", track_id, original)
            else:
                # Tier 2: rapidfuzz tag near-match → FLAG for review, do NOT demote. A tags-only
                # guess is too weak to silently pull a track off the device; the row stays ready.
                if self.cfg.dedup.fuzzy_enabled:
                    suspect = dedup.find_fuzzy_duplicate(
                        conn, track_id, artist, title,
                        threshold=self.cfg.dedup.fuzzy_threshold)
                    if suspect is not None:
                        updates["dup_review"] = suspect
                        log.info("track %s flagged as a possible duplicate of track %s "
                                 "(fuzzy tag match, kept ready for review)", track_id, suspect)
                if "dup_review" not in updates:
                    log.info("track %s dedup key recorded", track_id)
            self._set(track_id, **updates)
            progress = True

        # Album art: real cover (MusicBrainz/CAA) when tags are clean, else YouTube
        # thumbnail. Needs clean tags (mini-DAG); art_done flips only on a successful embed,
        # so a transient network miss just retries on a later idle pass.
        if tags_ok and not is_duplicate and not row["art_done"]:
            try:
                image = self._fetch_art(row["youtube_id"], artist, title, self.cfg)
                if image:
                    self._embed_art(path, image)
                    self._set(track_id, art_done=1)
                    log.info("track %s art embedded (%d bytes)", track_id, len(image))
                    progress = True
                else:
                    log.info("track %s: no art found this pass; will retry", track_id)
            except PipelineError as e:
                self._set(track_id, error_msg=f"art: {e}")
                log.warning("track %s art embedding failed: %s", track_id, e)

        # R2 characterize: LLM infers genre/subgenre/mood and distills the user's notes into
        # reason_tags. Needs clean tags (artist/title feed the prompt). `chars_done` flips on a
        # successful pass OR a deterministic validation failure (terminal, like clean_tags) so it
        # never loops. A note added later via the feedback endpoint resets chars_done=0, so the
        # distilled chips pick up new notes on a subsequent pass.
        if tags_ok and not is_duplicate and not row["chars_done"]:
            try:
                chars = self._characterize(
                    row["raw_title"], self.cfg,
                    artist=artist, title=title,
                    channel=row["channel"], notes=row["notes"],
                )
            except librarian.TagValidationError as e:
                # Deterministic: the model can't characterize this. Mark done with nulls rather
                # than re-asking every idle pass (mirrors the clean_tags fallback).
                chars = Characterization()
                log.info("track %s: uncharacterizable (%s); marking done", track_id, e)
            except PipelineError as e:  # transient (transport/shape) — retry on a later pass
                chars = None
                self._set(track_id, error_msg=f"characterize: {e}")
                log.warning("track %s characterize failed (will retry): %s", track_id, e)
            if chars is not None:
                merged = self._merge_reason_tags(row["reason_tags"], chars.reason_tags)
                self._set(
                    track_id,
                    genre=chars.genre, subgenre=chars.subgenre, mood=chars.mood,
                    reason_tags=json.dumps(merged) if merged else None,
                    chars_done=1,
                )
                log.info("track %s characterized: genre=%s subgenre=%s mood=%s (+%d chips)",
                         track_id, chars.genre, chars.subgenre, chars.mood, len(chars.reason_tags))
                progress = True

        # R2 Last.fm: crowd tags for the cleaned artist. Only runs when a key is configured
        # (cfg.lastfm.active). A completed query (even an empty one — many artists, incl. combined
        # "A, B, C" credits and the "Unknown Artist" placeholder, simply have no tags) flips
        # lastfm_done so the track settles; only a transient HTTP failure (None) is left for a later
        # retry. Flipping on empty is what stops a no-tags artist from looping forever and starving
        # every track behind it (the worker claims the oldest enrichable row first).
        if tags_ok and not is_duplicate and self.cfg.lastfm.active and not row["lastfm_done"]:
            tags = self._lastfm_tags(artist, self.cfg)
            if tags is None:
                log.info("track %s: Last.fm fetch failed this pass; will retry", track_id)
            else:
                self._set(track_id, lastfm_tags=json.dumps(tags) if tags else None, lastfm_done=1)
                log.info("track %s Last.fm tags: %s", track_id, ", ".join(tags) or "(none)")
                progress = True

        return progress

    @staticmethod
    def _merge_reason_tags(existing_json: str | None, distilled: list[str]) -> list[str]:
        """Union the user's clicked chips (stored JSON) with the LLM-distilled ones, order-stable.

        User chips come first and are never dropped; distilled chips are appended if new. Returns
        a plain list (the caller re-encodes to JSON), [] when both are empty."""
        out: list[str] = []
        try:
            for chip in json.loads(existing_json) if existing_json else []:
                if chip not in out:
                    out.append(chip)
        except (ValueError, TypeError):
            pass  # corrupt JSON — treat as no existing chips rather than crash the pass
        for chip in distilled:
            if chip not in out:
                out.append(chip)
        return out

    # ---- db helpers ---------------------------------------------------------

    def _librarian_prompt(self) -> str:
        """The effective librarian system prompt: the user's saved override, else the default.

        Read fresh each cleanup so a dashboard edit takes effect on the next track without a
        restart. Edits only affect tracks cleaned *after* the change (already-cleaned tracks
        have `tags_cleaned=1` and never re-run).
        """
        return get_setting(self.db.conn(), LIBRARIAN_PROMPT_KEY, librarian._SYSTEM)

    def _claim_next(self):
        conn = self.db.conn()
        return conn.execute(
            "SELECT id, youtube_id, source_url FROM tracks "
            "WHERE status = 'queued' ORDER BY id LIMIT 1"
        ).fetchone()

    def _claim_enrichable(self):
        """Oldest ready track still missing any enrichment (loudness/BPM/tags/art/dedup/R2).

        The Last.fm clause is only added when a key is configured — a keyless install never
        selects a track for a pass that would no-op (and adding a key later naturally backfills
        old tracks, since the predicate then starts matching their `lastfm_done = 0`)."""
        pending = [
            "loudness_done = 0", "bpm IS NULL", "tags_cleaned = 0", "art_done = 0",
            "fingerprint IS NULL", "trim_start_sec IS NULL", "preview_start_sec IS NULL",
            "chars_done = 0", "features_done = 0",
        ]
        if self.cfg.lastfm.active:
            pending.append("lastfm_done = 0")
        conn = self.db.conn()
        return conn.execute(
            "SELECT id, youtube_id, filepath, raw_title, channel, artist, title, duration_sec, "
            "loudness_done, bpm, tags_cleaned, art_done, fingerprint, trim_start_sec, "
            "preview_start_sec, notes, reason_tags, chars_done, lastfm_done, features_done "
            "FROM tracks "
            "WHERE status = 'ready' AND (" + " OR ".join(pending) + ") "
            "ORDER BY id LIMIT 1"
        ).fetchone()

    def _set(self, track_id: int, **fields) -> None:
        """Update arbitrary track columns + updated_at in one statement."""
        fields["updated_at"] = _utc_now_iso()
        cols = ", ".join(f"{k} = ?" for k in fields)
        conn = self.db.conn()
        conn.execute(f"UPDATE tracks SET {cols} WHERE id = ?",
                     (*fields.values(), track_id))
        conn.commit()
