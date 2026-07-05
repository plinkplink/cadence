# Cadence — Passdown notes

Operational handoff between build sessions. **Frozen design:** [Cadence.md](Cadence.md).
**Full detail of any past phase:** git history + the file itself. **This file** = current state,
the standing contracts/gotchas that still bite, and open deferred work. Compressed 2026-06-06
(the per-phase narratives were collapsed into the Release ledger below; recover prose from git).

---

## NOW / NEXT — 2026-07-05 backlog batch MERGED; next = restart + smoke, then the roadmap

**The entire open backlog shipped in one parallel-agent batch (2026-07-05).** Three feature
branches were built concurrently by isolated agents in worktrees off the same `main`, then merged
in order **#33 (docs) → #34 → #35 → #36** — zero manual conflict resolution despite all touching
`config.py`/`config.example.toml`. Combined suite on `main` (`4fe3bf1`): **242 pass / 5 smoke
deselected**. `uv sync` done (new dep: rapidfuzz). What landed:

1. **ListenBrainz candidate source — `PR #34`** (`discover-listenbrainz`, the planned post-R4
   chunk). New `listenbrainz.py` client (mirrors `lastfm.py`: injectable HttpGet seam, best-effort
   `[]`-on-failure) over the unkeyed **LB Radio** endpoint (`GET /1/explore/lb-radio`): a liked
   artist → `artist:(…)` prompt, a liked tag → `tag:(…)` prompt; JSPF `creator`/`title` come back
   name-resolved (no MBID pass needed). Two lazy generators in `discover.py` yield `(artist, title,
   "listenbrainz:artist:<seed>"|"listenbrainz:tag:<tag>")` into the #22 round-robin under the shared
   `refill_batch` budget — R4b ranks them with **zero new scoring code**. New
   `discover.sources_available(cfg)` (Last.fm keyed OR LB enabled) replaced the bare
   `cfg.lastfm.active` refill gate in discover/worker/app, so a Last.fm-less install can still
   discover; `_prescore` generalized to read any `<provider>:tag:<tag>` provenance. `[listenbrainz]`
   config (`enabled`/`radio_mode`/`num_radio_tracks`), **default OFF** (new outbound source = user
   opt-in). No migration; deliberately no HTTP cache (LB Radio is generative per call — no
   empty-vs-failed hazard exists).

2. **Playlist monitoring — `PR #35`** (`playlist-monitoring`, the last Phase 4 leftover). Worker
   idle-pass `_maybe_check_playlists` diffs each enabled playlist (the §6-reserved `playlists`
   table — its reserved shape fit, no migration) against `var/archive.txt` and re-enqueues the delta
   via `pipeline.expand_playlist` → the single §11 enqueue path. R3-refill-style scheduling: a
   monotonic worker throttle + persistent per-playlist `last_checked_at` cooldown, stamped BEFORE
   the expand (a transient failure doesn't re-fire every idle pass). Tracks are ordinary
   `source_kind='manual'` ingest linked by the reserved `playlist_id` FK (`enqueue()` gained the
   additive keyword-only param, set on INSERT only). API `GET/POST/PATCH/DELETE
   /api/monitor/playlists` + `POST /api/monitor/check`; Settings-panel UI; `[monitor]` config
   (`enabled`/`interval_sec`, default OFF). ⚠️ Spec-literal caveat: a **hard-deleted track still in
   a monitored playlist gets re-fetched** (delete removes its archive.txt line) — suppression is a
   deliberate open decision (Deferred).

3. **Fuzzy + acoustic dedup — `PR #36`** (`dedup-fuzzy-chromaprint`). Two escalating tiers above
   the exact-key layer. **Tier 2:** rapidfuzz `WRatio>=92` near-match on the cleaned "artist title"
   key — tags-only evidence is weak and a false positive silently desyncs a track, so a hit only
   **FLAGS** (new `dup_review` column, row stays `ready`), never demotes. **Tier 3:** Chromaprint
   via a static `~/.local/bin/fpcalc` (v1.6.0 official static build — same approach as ffmpeg);
   bit-error-rate compare over a bounded offset search (absorbs leading-silence/trim deltas);
   `>=0.90` is real audio proof → auto-demote the later copy. Key decision: the exact key **stays**
   in `fingerprint` (done-flag / rename-uniqueness semantics untouched); the raw print lives in the
   new additive `acoustid_fingerprint` column. All dedup invariants preserved; fpcalc absent ⇒
   behaves exactly as before. (The 1.5s test fixture is below Chromaprint's minimum length — that
   IS the graceful-degradation path; the acoustic tests synthesize longer audio via ffmpeg.)
   `[dedup]` config with tunable thresholds.

4. **deno 2.9.1 installed** (no PR — the JS-runtime Deferred item, env-only). `~/.deno/bin/deno`
   symlinked into `~/.local/bin/deno`, which is already first on the systemd units'
   `Environment=PATH` — no unit change. The yt-dlp JS-runtime deprecation warning is **gone**
   (verified with a real extraction in /tmp; archive.txt untouched). ⚠️ Surfaced a NEW follow-up:
   this yt-dlp build (2026.03.17) wants the EJS "remote components" solver — "Signature/n challenge
   solving failed: Some formats may be missing" (see Deferred).

**⚠️ PENDING deploy:** needs a user `sudo systemctl restart cadence` — real code plus two new
columns (`dup_review`, `acoustid_fingerprint`) migrate on restart. Live `config.toml` is already
opted into `[listenbrainz].enabled=true` + `[monitor].enabled=true` (2026-07-05, validated via
tomllib + `load_config()`; NB the first hand-edit used `[section] key = v` on ONE line, which
tomllib rejects — table headers must be alone on their line). **Smoke after restart:** Settings
shows the Monitored-playlists panel; a refill yields `listenbrainz:` provenance in the why-panel;
register one playlist and confirm only new videos enqueue; worker log shows the monitor pass.

**▶ THEN = the rec-engine roadmap** (4-lens brainstorm + synthesis, 2026-07-05 — full doc at
`~/cadence-rec-engine-roadmap.md`, keep it out of the repo). Governing constraint: ~52 ratings, so
**instrument before adding cleverness**. Headline sequence: (1) offline back-test/calibration
harness (leave-one-out AUC over the rated set via the pure `score_candidate`; calibrated
percentiles for the why-panel), (2) audition outcome ledger + per-provenance keep-rate — items 1+2
are the instruments that judge whether ListenBrainz converts, so they land FIRST; (3) rating
timestamps + recency decay (fixes a real bug: `taste._gather_rated` uses `id DESC` ingest order as
a recency proxy), (4) Last.fm graph-affinity scoring term (fills the cold-artist `artist_term=0`
hole from the existing `lastfm_similar_cache`), (5) batch triage flow, (6) preview play/skip
telemetry, (7) reason-chip polarity, (8) librosa acoustic taste vector. Explicitly rejected for
now (gated on ledger evidence / more ratings): LLM reranker, explore/exploit tuning, MusicBrainz
label mining, pairwise duels, auto-tuned weights.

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

**Deploy status:** everything through `PR #36` is merged to `main`; the live service is still on
pre-batch code — **restart pending**, see the NOW/NEXT block. (Reminder for static-asset changes:
the §6 `no-cache` middleware forces browser revalidation, so a hard-refresh shouldn't be needed if
the UI looks stale — check that middleware first.)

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

- **`PATH="$HOME/.local/bin:$PATH"` is required** — `uv`, `ffmpeg`, `gh`, `yt-dlp`, `fpcalc`,
  `deno` (symlink → `~/.deno/bin/deno`; must persist), and the librosa BPM decode all live there; a
  bare shell lacks it (symptom: `binary not found: ffmpeg` / `uv: command not found`). systemd
  units set it via `Environment=`.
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

- [ ] **Rec-engine roadmap** (2026-07-05 brainstorm, full doc at `~/cadence-rec-engine-roadmap.md`):
      back-test harness → outcome ledger → rating timestamps/decay → graph-affinity term → batch
      triage → preview telemetry → reason-chip polarity → acoustic taste vector. Harness + ledger
      land first (they're the instruments that judge everything else, incl. ListenBrainz keep-rate).
- [ ] **`dup_review` dashboard surfacing.** PR #36 flags fuzzy near-dupes in the new `dup_review`
      column but nothing shows them yet — needs a "possible duplicate of #N" chip + a resolve
      (dismiss / confirm-demote) action.
- [ ] **Acoustic fingerprint backfill.** Tracks ingested before fpcalc landed have
      `acoustid_fingerprint=NULL` and never acoustically match — a one-shot idle backfill pass
      (same worker done-flag pattern) would cover the existing library.
- [ ] **Monitor vs hard-delete.** Playlist monitoring re-fetches a hard-deleted track that's still
      in a monitored playlist (delete removes its `archive.txt` line — spec-literal behavior).
      Decide whether deleted-track suppression (e.g. a tombstone list) is wanted once monitoring
      has been used for a while.
- [ ] **yt-dlp EJS remote-components solver.** With deno installed the old JS-runtime warning is
      gone, but the 2026.03.17 build reports "Signature/n challenge solving failed: Some formats may
      be missing" — either let the yt-dlp update timer bump to a current release or pass
      `--remote-components ejs:github` in the app's invocation.
- [ ] **1001tracklists DJ-set mining (headless-browser last resort).** Unchanged: RYM/Bandcamp/
      1001tracklists are Cloudflare/JS-gated (probed 2026-06-06); Playwright fights the
      minimal-deps/single-serial-worker ethos. Now additionally gated on the outcome ledger showing
      the LB + tag sources actually miss DJ-set material.

---

## Release ledger (newest first — full detail in git / Cadence.md)

- **Fuzzy + acoustic dedup.** `PR #36` (`dedup-fuzzy-chromaprint`; built in the 2026-07-05
  parallel-agent batch with #34/#35 — merged same day, combined suite **242**). rapidfuzz
  `WRatio>=92` flag-only tier (new `dup_review` column, no auto-demote) + Chromaprint auto-demote
  tier (static fpcalc 1.6.0 in `~/.local/bin`, BER `>=0.90`, bounded offset search). Exact key
  stays in `fingerprint`; raw print in new additive `acoustid_fingerprint`. `[dedup]` config;
  degrades to exact-only without fpcalc. Suite 196 standalone.
- **Playlist monitoring.** `PR #35` (`playlist-monitoring`) — the last Phase 4 leftover. Worker
  idle-pass diffs enabled `playlists` rows vs `archive.txt` → §11 enqueue (additive `playlist_id`
  FK param on `enqueue()`); pre-stamped per-playlist cooldown; `/api/monitor/*` + Settings panel;
  `[monitor]` config, off by default. No migration (reserved table shape fit). Suite 209 standalone.
- **ListenBrainz candidate source.** `PR #34` (`discover-listenbrainz`) — the planned post-R4
  chunk. `listenbrainz.py` (LB Radio `/1/explore/lb-radio`, unkeyed, name-resolved JSPF) + artist/
  tag generators into the #22 round-robin; `discover.sources_available()` replaces the bare lastfm
  refill gate; `_prescore` provider-generalized. `[listenbrainz]` config, off by default. No
  migration, no cache. Suite 203 standalone (20 new).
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
