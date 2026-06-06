# Cadence — Passdown notes

Operational handoff between build sessions. **Frozen design:** [Cadence.md](Cadence.md).
**Full detail of any past phase:** git history + the file itself. **This file** = current state,
the standing contracts/gotchas that still bite, and open deferred work. Compressed 2026-06-06
(the per-phase narratives were collapsed into the Release ledger below; recover prose from git).

---

## NOW / NEXT — R4b: candidate_score ranking (rank the audition queue by taste)

**Base:** branch off `main` once PR #26 (R4a) merges — R4a tip is `82a1ad7`. Suite **162 pass / 5
smoke deselected**. R4b is the second of R4's two chunks and the last *core* recommendation phase
(R1→R5→R2→R3→R3-followup→**R4a** all shipped). Full design:
`~/.claude/plans/i-need-help-finding-elegant-newt.md`, Phase R4. R4 is the **multiplier** (it
ranks/filters whatever the sources surface); keep it **source-agnostic + provenance-aware** so new
sources drop into the #22 round-robin and immediately get ranked.

**R4a is done — R4b consumes it.** R4a built the taste profile in `settings`: `taste_profile_md`
(prose) + `taste_weights_json` = `{"tag_weights": {...}, "artist_weights": {...}}` (signed,
normalized to [-1, 1], keys lowercased) + a `ratings_since_profile` counter. Read it with
**`taste.load_profile(conn)`** → dict with `tag_weights`/`artist_weights` already sanitized. The
weights namespace: tag_weights covers crowd `lastfm_tags` + LLM `subgenre`/`genre`/`mood` tokens;
artist_weights covers artist names. Tokens are normalized via `taste._norm` (casefold + collapse
ws) — score a candidate by normalizing *its* tags/artist the same way and summing the lookups.

**What R4b is** (`recommender-r4b-ranking`): a scoring fn in `discover.py`:
`score = Σ tag_weight(candidate tags) + artist_weight(candidate artist) − disliked + harmonic-BPM-
fit bonus + novelty bonus`, written to the **already-migrated `candidate_score` column** (R1
reserved it — no migration).
- *Sequencing subtlety:* auditions have no `bpm` until the worker enriches them, so the
  harmonic-fit term is a **post-enrichment recompute** (a worker idle pass / done-flag), not
  applied at enqueue. Harmonic-fit reuses R5's `_HARMONIC_FACTORS`/band logic against the user's
  dominant tempo bands.
- Novelty rewards under-represented tags/subgenres (the counter-echo-chamber lever).
- Order the audition tab + `/api/tracks?source_kind=audition` by `candidate_score DESC`; refill
  drops sub-threshold junk; UI shows a "why" line. Config additive/defaulted.
- **Tests:** scoring stays **deterministically testable** — inject a fixed `taste_weights_json`
  blob (the exact shape R4a stores) and assert ranking, independent of the LLM. Smoke for live
  profile→score.

**Then:** ListenBrainz candidate source (the planned post-R4 chunk — see Deferred). YouTube/Spotify
rec APIs are closed (dead); Deezer is the LB fallback.

**Signal volume (checked 2026-06-06):** live DB has **52 rated tracks** (11 👍 / 12 🔥 / 29 👎) over
242 total — enough for ranking to bite. The R4a live smoke produced a coherent profile from it.

**⚠️ R4a deploy still pending:** the running service is on the pre-R4a build. Needs `sudo systemctl
restart cadence` (the agent can't — sudoers only allows the sync oneshot; the user must run it).
The R4a profile settings rows are already written to the live DB (from the smoke), so the Settings
panel populates on restart.

---

## Standing contracts & invariants (read before touching the spine)

- **§11 single enqueue path is law.** Every ingest (incl. the unbuilt playlist monitor, and every
  discovery source) goes through `enqueue()` / `/enqueue` / `/enqueue_playlist` — never a second
  DB-insert path. `enqueue(..., source_kind=, discovered_via=)` sets provenance on INSERT only
  (re-enqueue keeps the original — a manual track re-surfaced by discovery is never demoted).
- **The library is a pristine native bitstream.** Loudness (P2) and silence-trim (P3) are
  **measured and stored, never applied to the library.** The Phase 4 device export
  (`pipeline.export_for_device`) is the ONE place they're baked: ffmpeg `loudnorm=I=target` +
  cut to `[trim_start_sec, trim_end_sec]`, re-encoded to **mp3** (device copy only). Both
  null ⇒ no-op. Re-targeting LUFS later is a re-export, not a library reprocess.
- **FAT32 `Artist - Title.mp3` is produced ONLY at sync time** from cleaned tags (NFKD→ascii,
  strip FAT32-illegal chars, collision→` [id]` suffix); falls back to `{youtube_id}` when
  `tags_cleaned=0`. On-disk library name stays `{youtube_id}.{ext}`.
- **Sync is reconcile, not append; idempotent by filename, with auto re-bake on edit.**
  `sync_to_device` exports missing, skips present, deletes no-longer-kept `*.mp3`, and re-exports
  when `row.updated_at` is newer than the device file mtime (`_is_stale`, 2s FAT32 epsilon).
  Reads only `status='ready'`, newest-first, greedy fill of `size_cap_gb`, saved-playlist members
  kept FIRST. DB is read-only here (no "synced" column). Sizes are *estimated*, never measured.
- **Additive migration pattern.** New columns go in BOTH `db.SCHEMA` and the `_ADDED_COLUMNS`
  migration loop (`ALTER TABLE ADD COLUMN`), run by `init()` on restart; idempotent; the §6
  `tracks` spine stays frozen. NOT-NULL columns get a constant DEFAULT (SQLite backfills).
- **Feedback must NOT bump `updated_at`** (it changes no baked audio → must not trigger a re-bake).
  A notes-bearing feedback resets `chars_done=0` (re-distill). A manual artist/title rename
  (`POST /api/tracks/{id}/tags`) DOES bump `updated_at` + resets `chars_done`/`lastfm_done=0`
  (re-enrich for the corrected name) but keeps `tags_cleaned=1` (LLM never re-clobbers a manual
  fix); uniqueness validated up front (409) via `dedup.dedup_key`.
- **`source_kind` semantics.** `'manual'` (default) and `'audition'` (off-device); `'duplicate'`
  is a status, not a source_kind. Sync excludes `feedback = -1` AND `source_kind='audition'`
  (NULL-safe). A downvote stays in the library as permanent negative signal but leaves the device.
  An up/🔥 rating on an `audition` **promotes** it to `'manual'` (moves into the device keep-set).
- **Empty-vs-failed is the done-flag lesson that bit us twice.** A best-effort enricher MUST
  distinguish "completed but empty" (terminal → flip the done flag) from "transient failure"
  (→ retry). Last.fm tags return `list | None` (empty list is terminal, `None` is a transient
  failure); `similar_artists` same; the similar cache stores real empties but never poisons on
  failure. Get this wrong and the oldest-first claim **starves the whole queue forever** on an
  un-enrichable row. Same shape as the LLM give-up below — apply it to R4's profile build.
- **Deterministic LLM failure → give up, don't loop.** `librarian.TagValidationError` (model
  answered but can't produce valid output after retries) is terminal: write fallback (channel as
  artist) + set the done flag, so the track drops out of the enrich queue. Only *transient*
  `LLMError` (transport) is retried. Prevents the GPU-pegging infinite-regen loop + the
  starvation it caused. Structured-output + validate-retry is the shared `librarian._validate_retry`.
- **Dedup:** normalized-exact key on *cleaned* tags stored in `fingerprint`; a collision with an
  earlier `ready` track demotes the **later** copy to `status='duplicate'` (a lifecycle value
  beyond the §6 enum — auto-excluded from sync since sync is ready-only). `fingerprint IS NULL` is
  the done-flag. Scans **backward only** (`id <`); rare miss if tags clean out of id-order.
- **Dashboard is read-only on `tracks` except**: the trim write, `DELETE /api/tracks/{id}` (hard
  delete: row + library file + `archive.txt` line; **409 on in-flight statuses**), and the art
  embed/rename writes. It never inserts a track row or writes a status.
- **Static `no-cache` middleware on `/` and `/static/*`** forces `If-None-Match` revalidation —
  without it browsers reuse stale `app.js`/`style.css` and a dashboard edit *looks broken*. If the
  dashboard looks stale after an edit, it's almost always browser cache, not your code.

## Standing gotchas (env, LLM, tests)

- **`PATH="$HOME/.local/bin:$PATH"` is required** — `uv`, `ffmpeg`, `gh`, `yt-dlp`, and the librosa
  BPM decode all live there; a bare shell lacks it (symptom: `binary not found: ffmpeg` /
  `uv: command not found`). systemd units set it via `Environment=`.
- **After ANY code change: `sudo systemctl restart cadence`** — NOT a hand-launched `uv run
  cadence` (it traps you on stale in-memory code; cost two debugging detours). The dashboard
  can't restart itself (sudoers only allows the sync oneshot).
- **LLM:** model is `qwen3:30b-a3b` (spec's `qwen2.5:7b` isn't pulled; `llama3.3:70b` 500s on the
  OpenAI `response_format` path — avoid). `response_format=json_object`, no `<think>` leakage.
  **Timeout 180s** (cold 30B VRAM load blew past 60s; warm calls are seconds). Schema requires
  string `artist`/`title` → a non-music clip yields `artist: null` → validation give-up.
- **Tests:** `uv run pytest` = default suite (mocks LLM, runs real ffmpeg/librosa/mutagen on the
  fixture). `uv run pytest -m smoke` = opt-in, needs network + LAN Ollama. conftest forces
  `[lastfm] enabled=false` and points `[llm]` at localhost; smoke does
  `replace(cfg, llm=load_config().llm)` to reach the LAN endpoint while keeping tmp paths.
  `PLAYLIST_SMOKE_URL` is a live public playlist (swap if YouTube 404s it).
- **`.env` is gitignored** and holds `LASTFM_API_KEY` (tiny hand-rolled parser in `config.py`; no
  python-dotenv). Resolution: explicit `[lastfm].api_key` → `os.environ` → `.env`. Keep it ignored.
- **`librosa.feature.rhythm.tempo`** (global-tempo) is the right BPM tool, not `beat_track` (which
  returns 0 on signals it can't phase-lock); must be **explicitly imported**. Decode via ffmpeg→WAV
  first (dodges opus-decode flakiness). `mutagen` cover embedding is per-container (not `easy=True`).
- **FastAPI runs sync (`def`) path ops in a threadpool** — that's why `/enqueue`,
  `/enqueue_playlist`, and the refill endpoint can call blocking yt-dlp/subprocess directly. If any
  becomes `async def`, the subprocess must move to an executor.
- **`--download-archive` (`var/archive.txt`)** makes yt-dlp skip a re-download even if the file was
  deleted. Force a clean re-fetch: delete the row, the file, AND its `archive.txt` line.

## Hardware / device notes (RUNPLAYER)

- **Identify the device by FS label (`RUNPLAYER`), never vendor/serial** (cheap players reuse
  those). The sync oneshot is **self-contained** — it mounts/syncs/unmounts itself (no
  udisks/automounter on a headless box). udev matches `ID_FS_LABEL` and only `TAG+="systemd"` /
  `SYSTEMD_WANTS` the oneshot (never inline rsync — udev kills long `RUN=`). Runs as root via
  `.venv/bin/python -m cadence.sync`. Gates (a)+(b) green on real hardware.
- **"Sync now" needs the sudoers drop-in:** install `deploy/cadence-sudoers` →
  `/etc/sudoers.d/cadence` (chmod 0440, `visudo -c`) or the button 502s. `systemctl` is
  `/usr/bin/systemctl` (path-exact match). Device sync also auto-fires on plug-in via udev.
- **BPM-band playlists are written as `.m3u` ON THE DEVICE at sync time** (`#EXTM3U`/`#EXTINF`,
  device basenames), reconciled like the mp3s; references only members actually on the device.
- **⚠️ Deferred verification — does the cheap player *index* a dropped mp3?** It keeps its own
  `*.LIB` DB and may not show a file until it rescans (power-cycle / menu refresh). Sync contract
  (right bytes/name/place) is done; player-side indexing is the player's job. Revisit only if it
  bites — same open question for the M3U.

## Deferred — open

- [ ] **Candidate-source diversification → ListenBrainz (the planned post-R4 chunk).** The
      originally-planned scrapers (RYM/Bandcamp/1001tracklists) are all Cloudflare/JS-gated (probed
      2026-06-06) and were replaced by the Last.fm tag source. The one vector Last.fm can't
      replicate is **1001tracklists DJ-set mining** (curated tracklists). Decision (2026-06-06):
      add **ListenBrainz** (CC0, different CF graph) as a `discover.py` generator after R4; Deezer
      as fallback; YouTube/Spotify rec APIs are closed (dead). A headless browser (Playwright) for
      DJ-set mining stays a last resort — fights the minimal-deps/single-serial-worker ethos. Don't
      build until the tag + LB sources have been used enough to know DJ-set mining is actually missed.
- [ ] **Playlist monitoring (last Phase 4 leftover).** A timer that diffs each enabled YouTube
      playlist vs `archive.txt` and re-enqueues the delta via `/enqueue_playlist` (reuse
      `expand_playlist`). The §6 `playlists` table is reserved for this monitoring source of truth
      (distinct from `saved_playlists`, which is the BPM-band membership store).
- [ ] **Install a JS runtime for yt-dlp (hardening).** yt-dlp warns extraction without a JS runtime
      is deprecated (some formats may be missing). Works today. Fix (no sudo): `curl -fsSL
      https://deno.land/install.sh | sh`, then re-test a download.
- [ ] **Chromaprint / fuzzy dedup (harder path).** v1 catches same-song re-uploads via cleaned
      tags only. Acoustic dedup needs Chromaprint (`pyacoustid` + the `fpcalc` binary — not
      installed, no apt; find a static build like ffmpeg). rapidfuzz near-match is a lighter middle
      option. Store the print in `fingerprint` when built.

---

## Release ledger (newest first — full detail in git / Cadence.md)

- **R4a — taste profile.** PR **#26** (`82a1ad7`, off `main`). New `taste.py` + `librarian.
  TasteProfile`/`summarize_taste`: gather rated tracks → deterministic signed floor (🔥×2/👍×1/👎−1,
  normalized to [-1,1]) → LLM via shared `_validate_retry`, **fall back to floor** on
  `TagValidationError`/`LLMError` (a profile ALWAYS exists). Stored in `settings`
  (`taste_profile_md`/`taste_weights_json`/`ratings_since_profile`) — **no migration**. Worker idle
  tier rebuilds at `[discovery].profile_refresh_every_n` (default 10), counter settles even on
  build failure; feedback endpoint bumps the counter (no `updated_at` bump). `GET/POST /api/
  settings/taste-profile[/rebuild]` + read-only Settings panel. Suite 162. Live-smoked vs the real
  52-rating DB. ⚠️ needs `sudo systemctl restart cadence` to deploy.
- **R3-followup — Last.fm tag candidate source.** PR **#22** (`d3a752e`). `lastfm.tag_top_tracks`
  + multi-source **round-robin** refill in `discover.py` (similar + tag generators drained under
  one budget; `_liked_tags` aggregates 🔥×2-weighted tags, drops `tag_blocklist`). Provenance
  `lastfm:tag:<tag>`. Config `[lastfm].num_tag_tracks`, `[discovery].{tag_seeding,num_tag_seeds,
  tag_blocklist}`. No migration. Suite 144.
- **R3 — audition loop.** PR **#21**. `discover.py` `refill_auditions` (Last.fm similar → top
  tracks → `resolve_youtube_id` → enqueue `source_kind='audition'`); mainstream guard (blocklist ∪
  downvoted ∪ `too_poppy`); `pipeline.detect_drop` (drop-aligned preview); worker drop pass +
  low-water auto-refill (only when fully idle, cooldown-stamped before run); promotion on up/🔥;
  Audition tab. +`lastfm_similar_cache` table. Suite 133.
- **R2 — characterize.** PR **#19**. `librarian.characterize` (genre/subgenre/mood + distill notes
  → `reason_tags`); `lastfm.py` `artist.getTopTags`. +`chars_done`/`lastfm_done` flags; dynamic
  enrichable predicate (lastfm clause only when a key is configured). Inline artist/title edit
  follow-up. Suite 115.
- **R5 — harmonic BPM bands.** PR **#17**. `playlist.build_band_playlist(harmonic=)` —
  `_HARMONIC_FACTORS=(0.5,1.0,1.5,2.0)` (opens techno/halftime zones + cancels librosa octave
  error); `[bpm].presets` + builder UI. Preview-time only, no migration. Suite 88.
- **R1 + follow-ups — feedback capture.** PR **#13** (+ #14 static no-cache, #15 UI tweaks). 12
  nullable columns added (R1 uses `feedback`/`reason_tags`/`notes`/`source_kind`; rest reserved for
  R2–R4 incl. **`candidate_score`**). Feedback endpoint; `GET /api/tracks` filters; sync excludes
  downvoted + auditions. Suite 84.
- **Phase 4 — dashboard.** FastAPI dark SPA at `/` (vanilla JS, no build step) over a new `/api/*`
  surface (ViolentMonkey contract untouched). +`settings` (k/v, editable librarian prompt) and
  `saved_playlists` tables. M3U-on-device at sync; editable future-only librarian prompt; "Sync
  now" via sudoers. Library UI follow-up: hard `DELETE`, cover extract/embed, audio stream, sizes.
- **Phase 4 — device sync.** `export_for_device` bake (loudnorm + trim → mp3) + `sync.py` reconcile
  + udev→systemd self-mounting oneshot. Gates (a)+(b) green on RUNPLAYER.
- **Phase 2 robustness.** PR **#7** (tag-cleanup give-up — was pegging the GPU + starving the
  queue), PR **#8** (channel as artist hint + fallback — kills the "Unknown Artist" clump; new
  `channel` column).
- **Phase 3 — editing & ingestion.** Auto-silence-trim (measure-only `silencedetect`), manual trim
  endpoint, playlist ingestion (`expand_playlist` looped through the one enqueue path).
- **Phase 2 — processors.** Core-3 idle-drain enrichment (loudness measure-only / BPM / LLM tag
  cleanup) + album art (MusicBrainz/CAA → YouTube thumbnail fallback, in-file embed) + dedup. All
  fault-isolated, idempotent off §6 flags.
- **Phase 1 — spine.** `POST /enqueue` → single serial worker → yt-dlp → ffprobe → `status='ready'`.
  Verified end-to-end from the browser button.
