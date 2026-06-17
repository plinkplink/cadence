# Cadence — Passdown notes

Operational handoff between build sessions. **Frozen design:** [Cadence.md](Cadence.md).
**Full detail of any past phase:** git history + the file itself. **This file** = current state,
the standing contracts/gotchas that still bite, and open deferred work. Compressed 2026-06-06
(the per-phase narratives were collapsed into the Release ledger below; recover prose from git).

---

## NOW / NEXT — UI/UX batch SHIPPED; next = ListenBrainz (R4 core is DONE)

**R4b shipped + deployed — the core recommendation engine is complete**
(R1→R5→R2→R3→R3-followup→R4a→**R4b**). The two R-phase axes are both live: **sources** surface
candidates (similar + tag round-robin in `discover.py`), **R4 ranks/filters** them by taste. New
sources still just drop into the #22 round-robin and get ranked for free — keep that source-agnostic
contract.

**▶ UI/UX batch SHIPPED 2026-06-08 — `PR #30` merged (`ui-ux-batch`) + a confirm-dialog follow-up
(`ui-confirm-dialog`).** The pre-ListenBrainz UX polish the user wanted before adding a source
(they're test-driving the recommender for a few days). All **UI-layer only, zero engine risk.**
Suite **183 pass / 5 smoke deselected** (+3 in `test_dashboard.py`). What landed:

1. **Auditions out of the Library — Audition tab only.** New `exclude_auditions: bool=False` param on
   `GET /api/tracks` → `(source_kind IS NULL OR source_kind != 'audition')`; `loadLibrary` always
   sends it. Retired the redundant PR #28 Library stopgaps (the `🎧 audition` `srcBadge`/`.src-badge`
   and the `#f-source` select + listener). Promotion now also **nulls `candidate_score`** (a kept
   track joins the Library, where a stale audition rank is meaningless). The server `source_kind`
   filter param stays (Audition tab + future sources use it).

2. **Audition cards open the shared `#edit-modal`** (player + feedback + delete). New **"why this
   track" panel** (`#edit-why`, `renderWhyPanel`): score · provenance · `score_why` reasoning, shown
   only when `candidate_score` is non-null — built as its own extensible block (the seam to grow
   later into a verbose reranker / chat over a music model; out of scope now). `get_track` now
   attaches the derived `score_why` too (factored into `app._attach_score_why`, shared with the
   list). Card keeps its inline player + thumbs for triage (both `stopPropagation`). Modal feedback
   in the audition context refreshes the queue + closes.

3. **Dropped the auto preview-from-the-drop.** Audition player plays from 0:00 (no `#t=` fragment);
   trim editor (`#trim-editor`) hidden for auditions, kept for Library/manual (cuts the *device*
   export). `detect_drop`/`preview_start_sec` now unused by the UI — data left as-is (retire the pass
   in a later cleanup; not load-bearing).

4. **Unrated-audition count badge on the Audition nav tab** via new `GET /api/discover/pending`
   (`count_unrated_auditions`); `updateAuditionBadge()` runs on app start + after refill/rating. The
   in-tab `#aud-count` "N waiting" stays.

5. **Custom confirm dialog** (`ui-confirm-dialog` branch — the follow-up): replaced `window.confirm`
   in `deleteTrack` with our own styled modal (`#confirm-modal` + `confirmDialog()` → `Promise<bool>`,
   Esc/backdrop = cancel, Enter = OK). Firefox lets you permanently silence the native dialog ("don't
   show again"), which silently breaks destructive confirms — the user hit exactly that. Also fixed a
   latent bug from item 2: deleting an audition from the shared modal now refreshes the audition list
   + badge (not the Library, which excludes it).

6. **Cadence favicon + header logo mark** (`branding-favicon-logo` branch, `PR #32`): added
   `src/cadence/static/favicon.svg` — a beat/pulse spike glyph (navy `#06243a` polyline) on an
   accent-blue rounded tile (`cad-tile` gradient `#54b3ff`→`#3ea6ff`, matching the "Sync now" button)
   — and wired a matching header logo mark into `index.html`. Pure branding, no behaviour change.

**✅ SHIPPED + DEPLOYED.** All three UI PRs are merged to `main` — `PR #30` (`ui-ux-batch`),
`PR #31` (`ui-confirm-dialog`), `PR #32` (`branding-favicon-logo`) — and the live service was
**restarted 2026-06-14** (`systemctl` active since), so the whole batch is running in production. The
deploy was static assets + a little Python; the §6 `no-cache` middleware forces browser revalidation,
so no hard-refresh was needed. **Smoke for any future static change** (`sudo systemctl restart
cadence`, user-run — sudoers blocks the agent): auditions vanish from the Library (Audition tab only),
an audition card click opens the modal with the "why this track" panel, the nav-tab count badge
shows, a Delete pops our own styled box (no native confirm), and the favicon/header logo render.

**▶ THEN = ListenBrainz candidate source.** User is manually re-cleaning the handful of pre-seeding
auditions that got channel-as-artist names — no backfill code needed.

**Next chunk = candidate-source diversification → ListenBrainz** (the planned post-R4 chunk — see
Deferred for the full decision). It's a new `discover.py` generator yielding `(artist, title,
"listenbrainz:…")` tuples into the existing round-robin; R4b ranks its output with zero new scoring
code, and `enqueue(..., artist=, title=)` seeding works for it for free. CC0, different Cloudflare
graph than Last.fm; Deezer is the fallback. YouTube/Spotify rec APIs are closed (dead). After that:
playlist monitoring (last Phase 4 leftover, also Deferred).

**R4b — how the scorer works** (`discover.py`, for when you extend it):
`score = Σ tag_weight(candidate tags) + artist_weight(artist) + harmonic-fit + novelty`, written to
the **`candidate_score`** column (R1-reserved — no migration). The taste terms are signed, so
"− disliked" is just the profile's negative weights (no separate term). Read the R4a profile via
**`taste.load_profile(conn)`**; `discover.build_scoring_context(conn, cfg)` bundles it with the
dominant tempo bands + library tag-counts into a `ScoringContext`, and `score_candidate(*, tags,
artist, bpm, ctx)` is the pure, testable core.
- *Sequencing:* a candidate has no `bpm`/tags until enriched, so the full score is a **post-
  enrichment worker idle pass** (`discover.score_auditions`, gated on bpm+tags_cleaned+chars_done
  [+lastfm_done when keyed]; `candidate_score IS NULL` is the done-flag). Harmonic-fit reuses R5's
  `_HARMONIC_FACTORS` against the user's dominant tempo bands (busiest band = weight 1.0).
- *Rescore on taste change:* the worker nulls all audition scores after a profile rebuild
  (`discover.clear_audition_scores`) so the next idle pass re-ranks against the fresh profile.
- *Refill drops sub-threshold junk:* a cheap pre-download `_prescore` (artist + provenance tag, no
  bpm) drops candidates below `[discovery].score_floor` (default 0.0 → only actively-disliked)
  before a download is spent.
- *Novelty* = liked tags the **non-audition library under-represents** (`weight/(1+count)`), the
  counter-echo-chamber lever. Config: `harmonic_bonus` (1.0) / `novelty_bonus` (0.5) / `score_floor`.
- Audition tab + `/api/tracks?source_kind=audition` default-order by `candidate_score DESC` (NULLs
  last); the API attaches a derived `score_why` line (read-only, never stored, like `library_bytes`).

**Signal volume (checked 2026-06-06):** live DB has **52 rated tracks** (11 👍 / 12 🔥 / 29 👎) over
242 total — enough for ranking to bite.

**Deploy status:** everything R-phase (R4a + R4b ranking + the audition badge/filter + the seeding
fix, #26/#27/#28) is **merged and deployed** — live as of the 2026-06-06 restart. **PENDING deploy:**
the UI/UX batch (`PR #30`, merged to `main`) and the `ui-confirm-dialog` follow-up (not yet merged) —
see the NOW/NEXT block: merge `ui-confirm-dialog`, then `sudo systemctl restart cadence`. (Reminder
for static-asset changes: the §6 `no-cache` middleware forces browser revalidation, so a hard-refresh
shouldn't be needed if the UI looks stale — check that middleware first.)

---

## Standing contracts & invariants (read before touching the spine)

- **§11 single enqueue path is law.** Every ingest (incl. the unbuilt playlist monitor, and every
  discovery source) goes through `enqueue()` / `/enqueue` / `/enqueue_playlist` — never a second
  DB-insert path. `enqueue(..., source_kind=, discovered_via=)` sets provenance on INSERT only
  (re-enqueue keeps the original — a manual track re-surfaced by discovery is never demoted).
- **Discovery seeds canonical artist/title; the worker skips the LLM for seeded rows.** A discovery
  candidate is a Last.fm `(artist, title)` we searched YouTube for, so `discover` passes them to
  `enqueue(..., artist=, title=)` and the worker's clean_tags step uses them verbatim (still
  writing file ID3) instead of LLM-parsing the YouTube `raw_title`. Audition hits are usually
  '– Topic' auto-uploads whose title is a bare song name with no "Artist - Title" — the LLM
  mangles those into an empty artist (the "— —" symptom) and burns 3 validation retries. Manual
  enqueue leaves artist/title null → LLM derives them as before. Seed presence (both non-empty),
  not `source_kind`, is the switch.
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

- **Branding — favicon + header logo.** `PR #32` (`branding-favicon-logo`). Added
  `static/favicon.svg` (beat/pulse spike glyph, navy `#06243a` on the `cad-tile` accent-blue gradient)
  + a matching header logo mark in `index.html`. Branding only, zero behaviour change. Deployed via
  restart 2026-06-14.
- **UI/UX batch — pre-ListenBrainz UX polish.** `PR #30` (`ui-ux-batch`, off `main` `3312528`) +
  `ui-confirm-dialog` follow-up. UI-layer only, zero engine risk. (1) Auditions out of the Library
  via `exclude_auditions` param on `/api/tracks`; retired the PR #28 `srcBadge`/`#f-source` stopgaps;
  promotion nulls `candidate_score`. (2) Audition cards open the shared `#edit-modal` + a "why this
  track" panel (`renderWhyPanel`/`_attach_score_why`, now also on `get_track`). (3) Dropped auto
  preview-from-drop (`#t=` gone, play from 0:00); trim editor hidden for auditions. (4) Unrated-count
  badge on the Audition nav tab via `GET /api/discover/pending`. (5) Custom `confirmDialog()` modal
  replacing `window.confirm` (Firefox can permanently silence the native one → silent broken deletes).
  Suite **183**. `PR #31` (`ui-confirm-dialog`) merged; whole batch deployed via restart 2026-06-14.
- **R4b — candidate ranking.** Branch `recommender-r4b-ranking` (off `main` `5adc2ec`). Scorer in
  `discover.py`: `ScoringContext`/`build_scoring_context` + pure `score_candidate` = Σ signed
  tag/artist weights + harmonic-fit (R5 `_HARMONIC_FACTORS` vs dominant tempo bands) + novelty
  (liked-but-rare tags). Worker idle pass `score_auditions` writes `candidate_score` post-enrichment
  (done-flag = `candidate_score IS NULL`); `clear_audition_scores` re-ranks after a profile rebuild;
  pre-download `_prescore` drops sub-`score_floor` junk. API orders auditions by score DESC + derived
  `score_why`; UI shows `★ score` + why line. Config `[discovery].{harmonic_bonus,novelty_bonus,
  score_floor}`. No migration (`candidate_score` was R1-reserved). Suite 178 (`tests/test_ranking.py`).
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
