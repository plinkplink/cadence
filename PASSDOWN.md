# Cadence — Passdown notes

Operational handoff between build sessions. The frozen design lives in [Cadence.md](Cadence.md);
this file is the running log of "done / deferred / gotchas". Newest at top.

## R3 follow-up — RECOMMENDATION ENGINE, tag-based candidate source: COMPLETE — **NEXT SESSION = R4** (this session)

The deferred "scrapers" follow-up to R3. **Pivot, decided live with the user after a feasibility
probe:** all three originally-planned HTML sources are dead from a headless box — **RateYourMusic
403s (Cloudflare), Bandcamp replaced `/tag/` with a React `/discover/` SPA + undocumented JSON API
over a fixed taxonomy that omits niche subgenres, and 1001tracklists serves a JS/Cloudflare shell**
(57 KB of `enable JavaScript`, no track markup) — i.e. the "fragile half" is fragile because it's
Cloudflare/JS-gated, not because the HTML is messy. So instead of fragile scrapers we shipped the
**robust, API-backed replacement for the same "browse by micro-genre" intent: a Last.fm
`tag.getTopTracks` source.** Branch `recommender-r3-followup-tagsource` off `main` (tip `7ef8b9c`).
Suite **144 pass / 5 smoke deselected** (added 11 unit: 4 lastfm + 7 discover). **No schema
migration** — the tag source reads the R1/R2 columns that already exist (`lastfm_tags`/`subgenre`/
`genre`). Verified live read-only on the box: `neurofunk`/`halftime` returned dead-on-taste pairs
(Noisia/Sewerslvt/Ekcle); `industrial techno` leaked poppy artists (Charli xcx) — which is exactly
what the mainstream guard is for (now extended to tags).

- **`lastfm.py` — `tag_top_tracks(tag, cfg)`.** `tag.getTopTracks` → best-effort
  `list[(artist, title)]` (the `[]`-on-any-failure contract, like `top_tracks`), capped at the new
  `[lastfm].num_tag_tracks`. Ready-made candidate pairs — no resolve-by-artist step like the
  similar source needs.
- **`discover.py` — multi-source, round-robin.** `refill_auditions` was monolithic Last.fm-similar;
  now it builds candidate **generators** (similar + tag) and drains them **round-robin** in a new
  `_consume` under one shared `refill_batch` budget, so neither source starves the other (one liked
  artist's 24 similar-candidates can't crowd out the tags). Each generator yields
  `(artist, title, discovered_via)`; `_consume` applies the artist guard + a per-run `(artist,title)`
  dedup + resolve + enqueue uniformly. New `_liked_tags(conn, cfg)` aggregates tags from
  `lastfm_tags`+`subgenre`+`genre` of 👍/🔥 tracks, **🔥 weighted ×2**, drops `tag_blocklist`, returns
  the top `num_tag_seeds` by weight (ties alphabetical). Provenance `lastfm:tag:<tag>` (parallels
  `lastfm:similar:<seed>`). `RefillResult` gained `tag_seeds`. The similar source's behaviour/tests
  are unchanged (with no liked tags, the tag generator yields nothing → identical to before).
- **Mainstream guard now covers tags** two ways: `[discovery].tag_blocklist` (don't browse a tag at
  all — the tag analogue of the artist `blocklist`), and the existing per-artist guard
  (downvoted/`too_poppy`/blocklisted artist) still drops candidates a tag surfaces.
- **`config.py` (all additive, defaulted):** `[lastfm].num_tag_tracks=3`; `[discovery].tag_seeding=
  true`, `num_tag_seeds=6`, `tag_blocklist=[]`. ⚠️ Live `config.toml` keeps `[discovery] enabled=
  true` from R3, and `tag_seeding` defaults **on** — so after the next restart, auto-refill will
  also pull from your liked tags once R2 has populated `lastfm_tags`/`subgenre` on some 👍/🔥 tracks.
- **UI:** `provenance()` in `app.js` handles `lastfm:tag:<tag>` → "via #neurofunk · Last.fm"; the
  refill toast now reads "… from N artists + M tags". No new endpoint — `/api/discover/refill` and
  the worker's `_maybe_refill_auditions` call the same `refill_auditions` (sources live inside it).
- **⚠️ Deploy:** plain `sudo systemctl restart cadence` (code only — no migration, no backfill).

## R3 — RECOMMENDATION ENGINE, audition loop (Last.fm-only source): COMPLETE — **NEXT SESSION = R3 follow-up (scrapers) → R4** (prior session)

Fourth phase of the discovery-engine build (order R1→R5→R2→**R3**→R4; full design
`~/.claude/plans/i-need-help-finding-elegant-newt.md`, Phase R3). Branch `recommender-r3-audition`
off `main` (tip `f034c02`) → PR **#21**. Suite **133 pass / 5 smoke deselected** (R3 added 18 unit +
2 smoke). The payoff phase: 👍/🔥 ratings now generate *new* tracks to audition, previewed from the
drop. **Per the user's slice decision, this PR ships the full loop with Last.fm as the ONLY candidate
source** — the fragile Bandcamp/RYM + 1001tracklists scrapers are deferred to an R3 follow-up PR.
All R3 columns already existed (R1 migrated them); **no schema migration** beyond one new additive
table. Verified live end-to-end on the box: seeding "Noisia" pulled 4 real audition candidates from
similar artists → resolved to real YouTube ids → enqueued with provenance.

- **`discover.py` (new) — the candidate generator.** `refill_auditions(db, cfg, *, resolve, similar,
  top_tracks)` (seams injected, default suite offline). Flow per seed (a distinct cleaned `artist`
  from a `feedback IN (1,2)` track, 🔥 first): `similar_artists` (cached) → each new similar artist →
  `top_tracks` → `resolve_youtube_id("artist title")` → `enqueue(source_kind='audition',
  discovered_via='lastfm:similar:<seed>')`. Bounded by `[discovery].refill_batch`. **Mainstream
  guard:** drops blocklisted ∪ downvoted (`feedback=-1`) ∪ `too_poppy`-tagged artists before resolve.
  Ids already in the DB are skipped (no re-pull; dedup/archive are a second backstop). Also exports
  `count_unrated_auditions(db)` (the worker's low-water gauge — counts unrated auditions in any live
  state so a refill isn't re-triggered mid-download).
- **`lastfm.py` — two new calls + a cache.** `similar_artists` (`artist.getSimilar`) returns
  **`list | None`** — a completed query (even empty) is a list, only a transient HTTP failure is
  `None`, so the cache stores real empties but never poisons on a failure (same empty-vs-failed lesson
  as R2's `lastfm_done`). `top_tracks` (`artist.getTopTracks`) is best-effort `list` like `top_tags`.
  New additive table **`lastfm_similar_cache(artist PK, similar JSON, fetched_at)`** (the cache
  deferred from R2), TTL-checked via `[discovery].cache_ttl_days`.
- **`pipeline.py` — drop detection + YouTube resolve.** `detect_drop(path)` (mirrors `detect_bpm`'s
  ffmpeg-decode→librosa): first RMS frame clearing `_DROP_FRAC` (0.55) of peak that **stays**
  energetic for `_DROP_SUSTAIN_S` (3 s) — the sustain check skips brief intro blips and lands on the
  real onset (verified on synthesized silence→tone WAVs). Raises `PipelineError` when inconclusive →
  worker falls back to `max(trim_start, 0.25·duration)`. `resolve_youtube_id(query, cfg, *, run)`
  wraps `yt-dlp "ytsearchN:…" --flat-playlist --print id` (swallows failures to `None` so one dud
  doesn't sink a batch).
- **`worker.py` — drop pass + low-water auto-refill.** Added `preview_start_sec IS NULL` to the
  `_claim_enrichable` predicate/SELECT + a `_detect_drop` seam + an `_enrich` block (the heuristic
  fallback means the flag ALWAYS settles in one pass — never requeues). New `_maybe_refill_auditions`
  runs **only when fully idle** (after both claim methods miss): if discovery+Last.fm configured,
  `auto_refill` on, cooldown elapsed, and `count_unrated_auditions < low_water_mark`, it refills. The
  cooldown timestamp is stamped **before** the run so even a dry refill holds off the next attempt
  (backstop against hammering Last.fm/yt-dlp when discovery is tapped out).
- **`app.py` — refill endpoint + promotion.** `POST /api/discover/refill` (sync `def` → threadpool;
  **503** when discovery/Last.fm unconfigured) calls `refill_auditions` + `worker.notify()`. The
  feedback handler now **promotes**: an up/🔥 (1/2) rating on an `audition` track flips it to
  `source_kind='manual'` (the verdict that moves it into the device keep-set; downvote/unrated stay
  auditions, off-device, retained as signal). **Still no `updated_at` bump** — the device file doesn't
  exist yet, so the next reconcile exports it as a missing file. Response gained `source_kind` +
  `promoted`. `_TRACK_COLUMNS` gained `discovered_via`/`preview_start_sec`.
- **`enqueue.py` — provenance params.** `enqueue(db, url, *, source_kind='manual',
  discovered_via=None)` — set on INSERT only, so a re-enqueue of an existing track keeps its original
  provenance (a manual track re-surfaced by discovery is never silently demoted to an audition).
  `/enqueue` + `/enqueue_playlist` callers unchanged (defaults). §11 single-insert invariant intact.
- **UI — Audition tab** (`index.html`/`app.js`/`style.css`). New tab loads
  `/api/tracks?source_kind=audition&hide_downvoted=1`; cards reuse `feedbackButtons` + a provenance
  line ("via Noisia · Last.fm") + an inline `<audio>` whose **`#t=<preview_start_sec>` media fragment
  plays from the drop**. 👍/🔥 promotes (card leaves on reload, toast "kept — added to your library");
  👎 drops it (hidden). A "↻ Refill audition queue" button POSTs the refill and toasts the counts.
- **`config.py` — `[discovery]` section** (all defaulted, additive): `enabled`/`auto_refill`/
  `low_water_mark`/`refill_batch`/`ytsearch_count`/`cache_ttl_days`/`cooldown_sec`/`blocklist`. New
  `[lastfm]` keys `num_similar`/`num_top_tracks`. ⚠️ **Live `config.toml` has `[discovery] enabled =
  true, auto_refill = true`** — so on the next `sudo systemctl restart cadence` the worker will, when
  idle, start auto-pulling auditions from your liked artists (needs a few 👍/🔥 ratings to have seeds;
  with none, `_liked_artists` is empty and it no-ops). Set `enabled = false` to disable.
- **⚠️ Deploy:** `sudo systemctl restart cadence` picks up the code + creates `lastfm_similar_cache`
  + runs the drop-detection backfill (one idle librosa pass over the existing ~196 tracks to populate
  `preview_start_sec` — serial, a few sec each, self-throttling). Discovery resolves need yt-dlp on
  PATH (already true under systemd).
- **Next: R3 follow-up** — Bandcamp/RYM tag-page + 1001tracklists scrapers as additional
  `discover.py` sources (the fragile HTML-scraping half, deliberately split out). Then **R4** (taste
  profile in `settings` + `candidate_score` ranking of the audition queue — discovery is currently
  unranked, recency-bounded by `refill_batch`).

## R2 — RECOMMENDATION ENGINE, characterize tracks (LLM + Last.fm): COMPLETE — **NEXT SESSION = R3** (prior session)

Third phase of the discovery-engine build to land (order R1→R5→**R2**→R3→R4; full design
`~/.claude/plans/i-need-help-finding-elegant-newt.md`, Phase R2). Branch
`recommender-r2-characterize` → PR **#19 merged** to `main` (tip `de0d615`). Suite **115 pass /
3 smoke deselected** (R2 added 27). R2 *populates* the descriptive columns R1 already migrated
(`genre`/`subgenre`/`mood`/`lastfm_tags`) — two new idle-time enrichment processors on the same
serial worker that already does loudness/BPM/tags/art. The branch also carried two UI follow-ups
the user asked to slip in (inline artist/title edit + a Last.fm loop fix).

- **LLM characterization (`librarian.characterize`).** Same Ollama structured-output +
  validate-retry contract as `clean_tags` (the retry loop is now a shared `_validate_retry`
  helper both call). Infers `genre`/`subgenre`/`mood` and **distills the user's free-text `notes`
  into `reason_tags`** (chips from the prose only, never the title). New `Characterization`
  Pydantic model. A deterministic `TagValidationError` is terminal — the worker marks `chars_done`
  with nulls rather than re-asking forever (mirrors the `clean_tags` give-up).
- **Last.fm client (`src/cadence/lastfm.py`, new).** Read-only `artist.getTopTags` →
  `lastfm_tags`, mirroring `art.py`'s injectable `HttpGet` seam. ⚠️ **Return contract is
  `list | None`, and this matters:** a *completed* query (even an **empty** list — many artists,
  and our `"Unknown Artist"` placeholder, simply have no tags) is **terminal** and flips
  `lastfm_done`; only `None` (a transient HTTP failure incl. rate-limiting) is retried. The first
  cut flipped the flag only on a *non-empty* result, which made a no-tags artist loop forever on
  "no Last.fm tags…" every poll and **starve every track behind it** (the worker claims the oldest
  enrichable row and that row never settled). Lesson for any future best-effort enricher: "empty"
  and "failed" must be distinguishable, or the oldest-first claim starves the queue.
- **Secret handling (`.env`).** Last.fm key is a secret in a **gitignored `.env`**
  (`LASTFM_API_KEY`), loaded by a tiny hand-rolled parser in `config.py` (no python-dotenv dep).
  Resolution: explicit `[lastfm].api_key` in config.toml (even empty — lets tests force-disable)
  → `os.environ` → `.env`. New `[lastfm]` config (`enabled`/`base_url`/`num_tags`); effective only
  when `enabled` **and** a key is present (`cfg.lastfm.active`). ⚠️ **`.env` is now in
  `.gitignore`** — keep it that way. The live key is set; the conftest fixture sets
  `[lastfm] enabled=false` so tests stay isolated from it.
- **Schema (additive, applied to live DB on `init()`).** Two done-flags added to **both**
  `db.SCHEMA` and `_ADDED_COLUMNS`: `chars_done`/`lastfm_done` `INTEGER NOT NULL DEFAULT 0`
  (like `loudness_done`/`art_done`). Verified idempotent on a live-DB copy (no data loss,
  integrity ok). The migration runs on the next service restart.
- **Worker.** Two processors gated on clean tags (like art). Distilled chips are **unioned** with
  the user's clicked chips (`_merge_reason_tags`, order-stable, user chips never dropped).
  `_claim_enrichable`'s predicate is now **dynamic** — the `lastfm_done = 0` clause is added only
  when a key is configured, so a keyless install never selects a track for a no-op pass (and adding
  a key later naturally backfills old tracks).
- **API.** `POST /api/tracks/{id}/feedback` resets `chars_done = 0` **when notes are present** (so
  the worker re-distills on the next idle pass) — still **no `updated_at` bump** (the R1 no-rebake
  rule holds). `GET /api/tracks` gained `genre`/`subgenre`/`mood` exact-match filters. Editor
  surfaces `genre · subgenre · mood` + Last.fm tags read-only; library filter bar gained a genre
  input.
- **Inline artist/title edit (UI follow-up).** Hover-pencil on the editor's title → two inline
  inputs + Save. New **`POST /api/tracks/{id}/tags`**: re-embeds the corrected tags into the
  library file (`librarian.write_tags`) so the device export carries them via ffmpeg
  `-map_metadata`; **bumps `updated_at`** (device renames/re-bakes next sync); keeps
  `tags_cleaned=1` (LLM never re-clobbers a manual fix) but **resets `chars_done`/`lastfm_done=0`**
  so R2 re-enriches for the corrected name — *the* path that turns an `Unknown Artist` into real
  genre + crowd-tags. **Uniqueness is validated up front** (409, via `dedup.dedup_key` so
  case/punctuation variants clash too; self excluded) instead of letting a re-dedup silently demote
  the row to `duplicate`. The dedup `fingerprint` is deliberately **not** reset on rename.
- **⚠️ Deploy:** needs `sudo systemctl restart cadence` to pick up the merged code + run the
  migration (the dashboard can't restart itself — the sudoers drop-in only allows the sync
  oneshot). After restart the worker idle-enriches the existing library: Last.fm tags populate
  independently; `genre`/`subgenre`/`mood` need **Ollama reachable**. Re-characterization on a
  rename also depends on Ollama.
- **Next: R3** (audition loop) — new `discover.py` candidate generator (Last.fm similar-artists +
  Bandcamp/RYM + 1001tracklists), the **similar-artist cache deferred from R2**, YouTube resolve
  via the yt-dlp seam, auto-enqueue `source_kind='audition'`, drop-aligned preview UI. Then R4
  (taste profile + `candidate_score` ranking).

## R5 — RECOMMENDATION ENGINE, harmonic BPM bands: COMPLETE — **NEXT SESSION = R2** (prior session)

Second phase of the discovery-engine build to land (order is R1→**R5**→R2→R3→R4; full design
`~/.claude/plans/i-need-help-finding-elegant-newt.md`, Part A1 + Phase R5). Branch
`recommender-r5-harmonic-bands` → PR **#17 merged** to `main` (tip `cc40b83`). Suite **88 pass /
3 smoke deselected** (R5 added 3). All builder/config/UI — **no schema change** (membership stays
frozen at save time, so R5 needed no migration, exactly as R1's handoff predicted).

- **Harmonic match mode (the core).** `playlist.build_band_playlist` gained a keyword-only
  `harmonic=False`. A track now fits a band if any factor in `_HARMONIC_FACTORS = (0.5, 1.0, 1.5,
  2.0)` times its `bpm` lands in `[bpm_min, bpm_max]` — i.e. `bpm`, `bpm÷2`, `bpm×1.5`, `bpm×2`.
  Exact mode is just `factors=(1.0,)`. **This opens the halftime/techno tempo zones from a
  running-tempo library AND cancels librosa's octave error** (a 174-BPM track mis-tagged 87 still
  matches a 170–190 band via ×2). The center-distance sort now ranks on the *best-fitting*
  multiple (new `_band_distance` helper returns that distance, or `None` = ineligible). The greedy
  fill + `played_seconds` trim accounting are unchanged. Refactor note: the BPM filter moved out of
  SQL (was `bpm BETWEEN ? AND ?`) into Python so the multiples are evaluated in one place — fine at
  library scale (~200 rows).
- **Band presets (config-driven).** New `[bpm].presets` — a list of `{name, min, max, harmonic}`
  stride→BPM zones from Part A1, with the four A1 defaults baked into `config.py`
  (`_DEFAULT_PRESETS`) so an omitted key still populates the dropdown. Live `config.toml` and
  `config.example.toml` both carry the documented presets. New `BandPreset` dataclass + a `presets`
  field on `BPM` (a new **required** field — only constructed in `config.from_dict`, so nothing
  else broke).
- **API.** `GET /api/playlist/bands` serves the presets to the UI. `GET /api/playlist/preview`
  gained a `harmonic: bool = False` query param (threaded to the builder, echoed back in the
  response). `POST /api/playlists` is **unchanged** — it still stores a frozen `youtube_ids`
  snapshot, so the harmonic flag is a *preview-time* concern only and never needs persisting
  (no new `saved_playlists` column → no migration).
- **UI.** Builder gained a **preset `<select>`** (picking one fills band + harmonic toggle) and a
  **harmonic checkbox** (tooltip explains the ×0.5/×1.5/×2 widening). Presets load lazily on first
  open of the Playlist tab (`loadPresets()`, cached in `bandPresets`). The build request passes
  `harmonic`; everything downstream (save → `.m3u` on device) is unaffected.
- **Verification deferred to hardware:** none new — R5 is desk-only selection logic. The Phase-4
  M3U-on-FAT32 gate (b) is still the open hardware question, unchanged by R5.
- **Next: R2** (LLM/Last.fm characterization — genre/subgenre/mood/`lastfm_tags`, distill notes
  into `reason_tags`). The R1 columns for these already exist; R2 is the worker idle-enrichment
  pass + a new `lastfm.py` read client. Then R3 (audition loop) → R4 (taste profile).

## Dashboard polish + R1 follow-ups: COMPLETE — **NEXT SESSION = R5** (prior session)

Three small PRs landed on `main` after R1 (#13), all merged: tip is `f93891a`. Suite **85 pass /
3 smoke deselected** (R1 added 5, the cache fix added 1). All frontend/middleware — no schema or
worker change since R1.

- **#14 — static `no-cache` (gotcha worth remembering).** Starlette's `StaticFiles` sends an ETag
  but no `Cache-Control`, so browsers heuristically reuse a stale `app.js`/`style.css` *without
  revalidating* — a dashboard edit then looks broken (e.g. empty feedback controls) until a hard
  refresh. A middleware now sets `Cache-Control: no-cache` on `/` and `/static/*`, forcing an
  `If-None-Match` revalidation each load (cheap 304 when unchanged). **If you edit the dashboard
  and it looks stale, it's almost always browser cache, not your code.**
- **#15 — seven dashboard UI tweaks (frontend only).** Queue tab/landing page removed → the queue
  is a compact auto-refreshed read-out in the header (`#queue-readout`, non-zero statuses + total),
  right of the nav on wide screens, wrapping under it on narrow. **Library is the landing tab**
  (loaded on boot). **Grid is the default view.** Grid cards lost their hover ✎/🗑 overlays —
  clicking a card opens the editor modal; the editor gained a bottom-left **Delete track** button
  and a click-to-zoom cover; **Close is now an × top-right**; trim start/end inputs load at
  `toFixed(2)`. List rows are unchanged (row-click still enlarges the cover).

### → Next chunk: **R5 — harmonic BPM bands** (recommendation engine, phase R5)

Per the plan's suggested build order (R1→**R5**→R2→R3→R4): R5 is small and immediately useful, and
unlocks the techno/halftime tempo zones while canceling librosa's octave error. **Full design:**
`~/.claude/plans/i-need-help-finding-elegant-newt.md` (read Part A1 + the Phase R5 section).
- **Scope:** add a "harmonic match" mode to `playlist.build_band_playlist` — a track qualifies if
  `bpm`, `bpm×2`, `bpm÷2`, or `bpm×1.5` lands in the band — wired through `GET /api/playlist/preview`
  + `POST /api/playlists` (`app.py`) and the playlist-builder UI; add the A1 band presets to the
  builder and to `config.py` `[bpm]`. The R1 columns are already in place; R5 needs no migration.
- **Merge base:** branch off `main` (`f93891a`); one branch+PR per the usual workflow.
- **Key files:** `src/cadence/playlist.py`, `app.py` (preview/save endpoints), `config.py`,
  `static/{index.html,app.js}`, tests in `tests/test_dashboard.py` (mirror the existing band tests).
- R2 (LLM/Last.fm characterization) → R3 (audition loop) → R4 (taste profile) follow after.

## R1 — RECOMMENDATION ENGINE, feedback capture: COMPLETE (prior session)

First phase of the discovery-engine build (full design: `~/.claude/plans/i-need-help-finding-
elegant-newt.md`; phases R1–R5). Branch `recommender-r1-feedback`, off `main` (the rebake PR #12
it depends on is already merged). Suite **84 pass / 3 smoke deselected** (was 79). What landed:

- **Schema (additive, one migration pass).** Twelve nullable columns added to `tracks` in BOTH
  `db.SCHEMA` (for fresh DBs) and the new `Database._ADDED_COLUMNS` migration loop (`ALTER TABLE
  ADD COLUMN` for existing DBs) — the same dual pattern Phase 2 used for `channel`, which is now
  folded into that loop. R1 only *uses* `feedback`/`reason_tags`/`notes`/`source_kind`; the rest
  (`genre`/`subgenre`/`mood`/`lastfm_tags`/`discovered_via`/`candidate_score`/`preview_start_sec`/
  `play_count`) are R2–R4 room added now so later phases only ever populate, never re-migrate.
  **`source_kind TEXT NOT NULL DEFAULT 'manual'` and `play_count INTEGER NOT NULL DEFAULT 0`** —
  SQLite backfills the constant default on existing rows. ⚠️ **Migration already applied to the
  live `var/cadence.db`** this session (196 tracks / 192 ready preserved, integrity `ok`); it's
  idempotent, so the service's `init()` on restart is a no-op against it.
- **API.** `POST /api/tracks/{id}/feedback` `{feedback: -1|1|2|null, reason_tags[], notes?}` —
  validates the rating, stores empty chips/blank notes as NULL, and **deliberately does NOT bump
  `updated_at`** (feedback doesn't change baked audio, so it must not trigger a sync re-bake).
  `GET /api/tracks` gained `feedback`/`source_kind`/`hide_downvoted` filters + an `order=feedback`
  option. JSON-array columns (`reason_tags`/`lastfm_tags`) are decoded to lists in the response
  via the new `_shape()` (replaces `_with_size` at the two list/detail sites).
- **Sync exclusion (the downvote two-for-one).** `sync.select_tracks` now also excludes
  `feedback = -1` (NULL-safe `feedback IS NOT -1`) **and** `source_kind = 'audition'`. A downvote
  stays in the library as permanent negative signal but leaves the player at the next reconcile;
  unrated auditions (R3) never reach the device. `projected_device_bytes` and the `.m3u` reconcile
  inherit this for free (they run off the same `select_tracks` keep set).
- **UI.** Inline 👎/👍/🔥 rating buttons on every library row + grid card (click the active one to
  clear); reason chips + a notes box live in the existing edit modal (its own "Save feedback").
  A **"hide downvoted" library filter defaults ON** (a server-side `hide_downvoted` param, so a
  fresh downvote round-trips `loadLibrary()` to drop the row). Desk-only — does not touch the device.
- **Deferred to later PRs:** R2 (LLM/Last.fm characterization) → R3 (audition loop) → R4 (taste
  profile) → R5 (harmonic BPM bands). Suggested order in the plan is R1→R5→R2→R3→R4.

## Phase 4 — DASHBOARD: COMPLETE, gate (a) green (this session)

The capstone web UI landed (branch `phase4-dashboard`). FastAPI now serves a dark-themed,
single-page dashboard from `GET /` (`src/cadence/static/{index.html,app.js,style.css}`,
vanilla JS over a JSON API — no Jinja2, no build step). Full suite **69 pass / 3 smoke
deselected** (was 52). Cross-cutting notes for the next session:

- **All dashboard reads are a NEW `/api/*` surface; the ViolentMonkey contract is untouched.**
  `/enqueue`, `/enqueue_playlist`, `/tracks/{id}/trim`, `/health` stay at their old paths.
  New: `/api/stats/queue-summary`, `/api/tracks` (filter by `status`/`bpm_min`/`bpm_max`/`q`,
  whitelisted `order`), `/api/tracks/{id}`, `/api/playlist/preview`, `/api/playlists`
  (GET/POST/DELETE), `/api/settings/librarian-prompt` (GET/PUT), `/api/sync-now`. All sync
  `def`, read-only on `tracks` except the existing trim write — **§11 enqueue/worker
  invariants intact** (the dashboard never inserts a track row or writes a status).
- **Two additive tables** (`db.SCHEMA`, `CREATE TABLE IF NOT EXISTS`, frozen §6 `tracks`
  untouched): `settings` (k/v store; `get_setting`/`set_setting` in `db.py`) holding the
  editable librarian prompt under key `librarian_system_prompt`; and `saved_playlists`
  (BPM-band playlists, membership frozen as a JSON `youtube_ids` array). **`saved_playlists`
  is deliberately NOT the §6 `playlists` table** — that one is reserved for the (still-unbuilt)
  YouTube-playlist *monitoring* source of truth; overloading it would collide semantically.
- **The BPM-band playlist is written as an `.m3u` ON THE DEVICE at sync time** (user decision).
  `sync.sync_to_device` now, after the mp3 reconcile, writes one `<name>.m3u` per enabled
  saved playlist (`#EXTM3U` + `#EXTINF` + the device basename from the same `_resolve_names`
  map) and reconciles stale `.m3u`s off, exactly like the mp3s. It references only members
  actually on the device. **`select_tracks` now keeps saved-playlist members FIRST** (before
  the newest-first cap fill) so a band's tracks aren't rotated out from under its M3U — a
  documented change to the sync selection order. ⚠️ **Gate (b) for the M3U is NOT done:** it's
  unverified whether the cheap player honors an M3U on FAT32 (same open question as mp3 `.LIB`
  indexing — see the device-sync "Deferred verification" note below). Confirm on hardware.
- **Librarian prompt is editable & future-only.** `librarian.clean_tags` took a new
  `system_prompt=None` param (defaults to the in-code `_SYSTEM`); the **worker** loads the
  saved override from `settings` each cleanup (`Worker._librarian_prompt()`) and threads it
  through. Edits affect only tracks cleaned *after* the change (already-cleaned tracks have
  `tags_cleaned=1` and never re-run — no re-clean affordance in v1, by decision). **All four
  test files with a `clean_tags` fake had their signature widened** to accept `system_prompt`.
- **"Sync now" needs a sudoers drop-in.** The dashboard runs as `plink` (`cadence.service`);
  the sync oneshot mounts as root. `POST /api/sync-now` shells `sudo systemctl start --no-block
  cadence-sync.service` (non-blocking — a bake takes minutes). **Install
  `deploy/cadence-sudoers` → `/etc/sudoers.d/cadence` (chmod 0440, `visudo -c`)** or the button
  502s; device sync still auto-fires on plug-in via udev regardless. `systemctl` is
  `/usr/bin/systemctl` on this box (the sudoers match is path-exact).
- **Static files ARE packaged** (`uv build --wheel` includes `cadence/static/*` — hatchling
  bundles non-`.py` package files by default; no `pyproject` change needed). The service runs
  `uv run cadence` with `WorkingDirectory=/home/plink/Cadence`, so a `sudo systemctl restart
  cadence` after merge picks up the new code AND runs the additive DB migration on `init()`.
- **Remaining Phase 4:** only **playlist monitoring** (the timer diffing enabled playlists vs
  archive, re-enqueuing the delta via `/enqueue_playlist`) — a separate, smaller follow-up.

### Dashboard Library UI follow-up (branch `phase4-dashboard-ui`, suite 78 pass)
A second pass on the Library page (user-requested polish). New backend surface, all additive:
- **`DELETE /api/tracks/{id}`** — hard delete: removes the **row + library file + archive.txt
  line** (`_remove_archive_line` strips the matching `youtube <id>` so it's re-fetchable). In-flight
  statuses (`queued`/`downloading`/`downloaded`/`processing`) are refused **409** to avoid racing
  the serial worker mid-write; device copy drops at the next reconcile sync. This is the
  dashboard's **first destructive `tracks` write** — the read-only-except-trim rule now has a
  documented delete exception.
- **Cover art is served FROM the embedded file** — new `art.extract_art(path) -> (bytes, mime)`
  (inverse of `embed_art`, per-container). `GET /api/tracks/{id}/art` serves it (404 if none);
  `POST .../art` embeds an uploaded image (**raw request body, no `python-multipart` dep**) and
  sets `art_done=1` so the worker's auto-fetch won't clobber the user's pick.
- **`GET /api/tracks/{id}/audio`** streams the native library file (`FileResponse`, range/scrub
  support) so the trim editor can have an **audio preview** (the answer to "trim non-musical
  intros": auto-trim is a −50 dBFS *threshold*, so audible birdsong/talking sits above it and
  must be cut by ear — hence the in-editor player + "⤓ here" buttons).
- **File sizes:** `/api/tracks` & `/api/tracks/{id}` now carry `library_bytes` (real `os.stat` of
  the native file; the SELECT pulls `filepath` then `_with_size` pops it → size). New
  **`GET /api/stats/storage`** = `{library_bytes, device_projected_bytes, device_cap_bytes}`;
  "device used" is a **projection** (`sync.projected_device_bytes` = kept-set × `_est_bytes`)
  because we can't read the unplugged player.
- **Frontend:** list/grid toggle, clickable **client-side** sortable headers (numeric cols
  right-aligned; arrows show active sort), size column, storage line in the filter bar, a
  combined **edit modal** (cover + audio preview + trim, with replace-cover file picker), and a
  cover **lightbox** on row/card click. Sorting is client-side over the loaded page (fine for the
  bounded library; a >500-track library would only sort the fetched page — note if it grows).

## Phase 4 — kickoff notes for fresh sessions (READ FIRST)

Phases 1–3 **and Phase 4 device sync** are merged to `main` and green (device sync verified on
real hardware — see below). **Remaining Phase 4:** the **dashboard** (the capstone that surfaces
queue/library/BPM-band/manual-trim + a "Sync now" button) then **playlist monitoring** (smallest;
a timer that diffs each enabled playlist vs the archive and re-enqueues the delta). The dashboard
build is intended for a **fresh session** (keep context clear). Cross-cutting contract a new
session MUST know:

- **Export is where the measure-only work gets APPLIED.** Loudness gain (P2) and silence trim
  (P3) were deliberately *measured and stored*, never written to the library copy — the library
  stays a pristine native bitstream. The Phase 4 device-sync export is the one place that bakes
  them in: ffmpeg applies `loudnorm` (to `loudness_lufs`→`[loudness].target_lufs`) **and** cuts
  to `[trim_start_sec, trim_end_sec]` when set. Both are null/absent ⇒ no-op. Applying loudness
  to a native opus means a lossy re-encode of the *device copy only* (acceptable — derived &
  re-derivable); trim-only could stream-copy with `-ss/-to`. Decide the export codec per
  `[download].transcode` / device compatibility (see §2 `.opus`-vs-player deferred note).
- **Sync copies only `status='ready'` tracks**, queried from the DB by `filepath` — never
  blind-rsync the library dir (could grab a still-downloading file). `'duplicate'`/`'error'`/
  `'queued'`/in-flight rows are excluded automatically. Respect `[device].size_cap_gb` (rotate
  oldest out when over cap).
- **The FAT32-safe `Artist - Title.ext` name is produced ONLY here**, at sync time, from cleaned
  tags — the on-disk library name stays `{youtube_id}.{ext}`. Fall back to `youtube_id` if a
  track's tags never cleaned (`tags_cleaned=0`).
- **The manual-trim backend already exists**: `POST /tracks/{id}/trim` (validates `0<=start<end`).
  The Phase 4 dashboard trim UI just calls it — don't rebuild the persistence.
- **Single enqueue path is law (§11).** The playlist monitor timer must POST to `/enqueue`
  (or `/enqueue_playlist`), never write the DB directly. `expand_playlist` + `/enqueue_playlist`
  already exist and are reusable for the monitor's delta-enqueue.
- **Gate (b) for P4 needs a real FAT32 device** plugged into the box (capture its stable
  automount path/label first). The udev rule must NOT run rsync inline (udev kills long `RUN=`);
  tag the device → `SYSTEMD_WANTS` a oneshot service. systemd units precedent is in `deploy/`.
- **Tag cleanup now never loops on un-taggable tracks.** A deterministic LLM failure raises
  `librarian.TagValidationError` → the worker gives up with **fallback tags** (artist = the
  YouTube **channel**, title = raw_title), sets `tags_cleaned=1`, and the track leaves the
  enrich queue. Only *transient* `LLMError` (transport) is retried. The channel is captured at
  download into a new `channel` column and also fed to the librarian as an artist hint.
- **Helper + sync both run under systemd now** (`cadence.service`, `cadence-sync.service`
  installed). After any code change: `sudo systemctl restart cadence` (NOT a hand-launched
  `uv run cadence` — that traps you on stale in-memory code; cost us a debugging detour).
- **Env/run:** `PATH="$HOME/.local/bin:$PATH"` is required (uv, ffmpeg, **and `gh`** live
  there). `uv run pytest` = **52 pass / 3 smoke deselected**; smoke needs network + LAN Ollama.
  `gh` (2.93.0) is installed and authed as `plinkplink` (fine-grained PAT with Contents +
  Pull requests write) — `gh pr create` / `gh pr merge` work directly, no browser detour.
  Full command reference lives in [CHEATSHEET.md](CHEATSHEET.md).

## Phase 2 robustness follow-ups (landed this session, after device sync)

Two fixes surfaced during Phase 4 live testing, both merged to `main` (PRs #7, #8), suite green.

### Tag-cleanup give-up (PR #7) — was pegging the GPU
A track whose title can't yield a valid artist (e.g. a bare title `CERTAINTY`) failed `TagSet`
validation every enrichment pass. The worker left `tags_cleaned=0`, so the enrichable query
re-selected it every ~5s and fired 3 more 30B-model generations **forever** (GPU pegged), and as
the lowest-id enrichable row it **starved every later track**.
- Fix: `librarian.TagValidationError` (new, `LLMError` subclass) marks a *deterministic* failure
  (model answered but couldn't produce valid tags after all retries) vs a *transient* transport
  `LLMError`. On `TagValidationError` the worker writes fallback tags + `tags_cleaned=1` (the
  give-up doubles as the done-flag, so it drops out of the queue — also dissolves the starvation).
  Transient `LLMError` is still retried on a later pass.
- **Gotcha that caused this:** the live helper was a *hand-launched* `uv run cadence` started
  ~26 min before the Phase 3 trim code merged, so it ran stale in-memory code (trim never fired,
  `trim_start_sec` NULL on real tracks). Restart-after-code-change is now enforced via systemd.

### Channel as artist hint + fallback (PR #8) — kill the "Unknown Artist" clump
Instead of `artist="Unknown Artist"` (which clumps every un-taggable track under one heading on
the by-artist-browsing player), use the uploading **channel/uploader**.
- Captured at download in `pipeline._read_info` (renamed from `_read_title`) from the info.json
  *before* it's deleted; `_pick_channel` prefers `channel` then `uploader`; `_strip_topic` drops
  the ` - Topic` suffix YouTube auto-generates for Music artist channels.
- Persisted in a **new nullable `channel` column**. The §6 spine is frozen, so existing DBs are
  brought forward by a guarded idempotent `ALTER TABLE ... ADD COLUMN` in `Database._migrate()`
  (runs automatically in `init()` on restart) — strictly additive, no reshape.
- Used **twice**: fed to the librarian as an artist *hint* (resolves many bare/`- Topic` titles
  to a real artist, so the give-up path fires less), and as the *fallback* artist when it still
  gives up. `tags_cleaned`-gated naming/dedup/art are unchanged.
- **Scope:** new tracks only — pre-existing rows' info.json is gone and `--download-archive`
  blocks a re-fetch, so their `channel` stays NULL (the existing `CERTAINTY` row keeps
  `Unknown Artist`).

## Phase 4 — device sync: COMPLETE, gates (a) + (b) GREEN

First Phase 4 feature landed: the export+sync keystone, where all the measure-only work
finally gets applied. Gate (a) deterministic; gate (b) verified on the real RUNPLAYER device
this session (see below).

- **The bake** ([pipeline.py](src/cadence/pipeline.py) `export_for_device`): ffmpeg cuts to
  `[trim_start_sec, trim_end_sec]` (skipped if either is NULL) and runs single-pass
  `loudnorm=I=target_lufs`, re-encoding to **mp3** (libmp3lame @ `[download].mp3_bitrate`),
  carrying embedded tags forward (`-map_metadata 0`). Writes a fresh derived copy; the native
  library file is untouched. This is the ONE place P2 loudness + P3 trim get applied.
- **The orchestration** ([sync.py](src/cadence/sync.py)):
  - `fat32_safe_name` — `Artist - Title.mp3` from cleaned tags, NFKD→ascii + strips
    FAT32-illegal `<>:"/\|?*`/control chars, caps length; falls back to `{youtube_id}.mp3`
    when `tags_cleaned=0` or artist/title missing. Name collisions get a ` [youtube_id]` suffix.
  - `select_tracks` — `status='ready'` only (dupes/errors/in-flight excluded by the query),
    newest-first by `created_at`, greedily filling `size_cap_gb`; oldest rotate out. Sizes are
    **estimated** from played-duration × bitrate so we never encode-then-discard.
  - `sync_to_device(db, cfg, dest_dir, *, export=...)` — **reconciles** an already-mounted dir
    to the kept set: export missing, skip present (idempotent — no re-bake on replug), delete
    device `*.mp3` no longer kept (rotated/demoted/deleted). Per-track export failure is
    isolated. The `export` seam is injected so the gate runs the real bake on a fixture but
    the reconcile/cap/delete logic uses a fast fake. **DB is read-only here** (schema frozen,
    no "synced" column) → no contention with the worker; WAL covers the two readers.
  - `main()` (`cadence-sync` / `python -m cadence.sync`) — the self-contained oneshot:
    `mount -t vfat /dev/disk/by-label/<label> <mount_point>` → `sync_to_device` → `sync` +
    `umount` in a `finally`. No udisks, no automounter.
- **Deploy artifacts** ([deploy/99-cadence-runplayer.rules](deploy/99-cadence-runplayer.rules),
  [deploy/cadence-sync.service](deploy/cadence-sync.service)): udev matches
  `ENV{ID_FS_LABEL}=="RUNPLAYER"` and only `TAG+="systemd"` / `SYSTEMD_WANTS` the oneshot
  (never inline rsync — udev kills long `RUN=`). The service runs as **root** (to mount), via
  `.venv/bin/python -m cadence.sync` (NOT `uv run`, so a root start never touches plink's
  uv-managed `.venv` perms and needs no console-script regen), with `~/.local/bin` on PATH so
  ffmpeg resolves.
- **Gate (a): GREEN.** New [tests/test_sync.py](tests/test_sync.py) (11 tests): real ffmpeg
  bake of the fixture (asserts trim window shortens duration + transcode to mp3), FAT32 naming
  incl. accent-fold + id fallback + collision suffix, size-cap rotation, ready-only selection,
  idempotency, reconcile-delete, stray-non-mp3 left alone. Full suite **43 passed / 3 smoke
  deselected** (`uv run pytest`).

### Gate (b): GREEN — verified on real hardware this session
Device: `/dev/sdc1`, `LABEL=RUNPLAYER`, `TYPE=vfat`. Both deploy units installed
(`/etc/udev/rules.d/99-cadence-runplayer.rules`, `/etc/systemd/system/cadence-sync.service`).
- `sudo systemctl start cadence-sync` → mount → `exported lk2f_Ioj_N4 -> Cubicolor - Summer &
  Smoke.mp3` (copied=1) → clean unmount, in ~10s wall (13.5s CPU / 138M peak for one
  loudnorm+lame encode). File landed: 7.18 MB real mp3.
- The player's own index files (`MUSIC.LIB`/`M3U.LIB`/`AUDIBLE.LIB`/…) were **left untouched**
  — reconcile governs only `*.mp3`. Confirmed on hardware.
- A second run via `sudo udevadm trigger --action=add /dev/sdc1` → **copied=0 skipped=1**:
  idempotency + the udev→systemd handoff both proven live.

### ⚠️ Deferred verification — does the cheap player actually *index* a dropped mp3?
The player keeps its own DB in those `*.LIB` files (`MUSIC.LIB`, `M3U.LIB`). Many cheap
players only show/play files present in that index and rebuild it on their own (power-cycle,
or a menu "refresh/rescan"), so an mp3 copied into the FAT root may not appear until the
player re-scans. **Not yet confirmed by actually playing it on the device.** If it doesn't
show up: power-cycle the player / look for a rescan option; worst case the player needs its
`.LIB` index regenerated (device-specific, likely undocumented) — revisit only if it bites.
The sync contract (right bytes, right name, on the device) is done; player-side indexing is
the player's job.

### Decisions locked this session (device sync)
- **Identify the device by FS label, never vendor/product/serial** (cheap players reuse those)
  — user correction. Relabel to `RUNPLAYER`; udev matches `ID_FS_LABEL`.
- **The oneshot is self-contained: it mounts/syncs/unmounts itself** (no udisks/automounter —
  headless server) — user correction. Dropped the old `/media/<user>/<label>` `[device].mount`
  assumption; it's kept in config only for back-compat (unused).
- **Device copy is forced mp3** (user decision) — library stays native, device gets mp3 for the
  cheap player. `[device].format` is the seam for a future opus-capable device.
- **Loudness applied as single-pass `loudnorm=I=target`, NOT a flat gain from stored
  `loudness_lufs`.** loudnorm's one pass measures+limits internally so it can't clip on a boost;
  `loudness_lufs` stays the dashboard's displayed measurement. (Flag if you'd rather bake the
  exact stored→target gain — would need the other 3 measured params for true linear mode, which
  we don't store.)
- **Sync is reconcile, not append, and idempotent by filename** (present ⇒ already baked, skip)
  — **with auto re-bake on edit (RESOLVED, branch `phase4-sync-rebake`).** The old tradeoff (a
  *post-sync* trim/tag/art edit was masked by filename-idempotency until you deleted the device
  file) is gone: `sync_to_device` now re-exports a present file when the row's `updated_at` is
  newer than the device file's mtime (`sync._is_stale`, with a 2 s epsilon for FAT32's 2-second
  mtime granularity). `select_tracks` carries `updated_at`; `SyncResult` gained a `rebaked` list.
  So edit a trim → Sync now → the player file updates, no manual deletion. Unchanged files still
  skip (no wasted re-encode).
- **New `[device]` keys** `label`/`mount_point`/`format`, all defaulted (additive pattern). Also
  **`size_cap_gb` is now a float** (was int) so fractional caps are expressible (and testable).

### Gotchas learned this session (device sync)
- **Trim is applied as *output* options** (`-ss`/`-to` after `-i`) so `-to` is an absolute
  input-timeline timestamp — unambiguous and accurate (we re-encode anyway, so no seek-speed
  tradeoff). `-ss` before `-i` would make `-to` relative/ambiguous across ffmpeg versions.
- **`-map 0:a:0`** picks only the first audio stream — avoids libmp3lame choking on an attached
  cover-art "video" stream that opus/m4a containers carry. (Cover art is therefore NOT carried
  to the mp3 in v1; the cheap player likely doesn't show it anyway.)
- **Size is estimated, never measured** (played-duration × bitrate / 8) so selection never has
  to encode-then-discard to learn a file's size. Good enough for cap budgeting.
- **udev → systemd handoff** uses `TAG+="systemd"` + `ENV{SYSTEMD_WANTS}=` — the `by-label`
  symlink is itself created by udev, so it's present by the time the oneshot mounts.

## State

- **Phase 3 (editing & ingestion): COMPLETE, gates (a) + (b) green.** Three features, all
  routed through the existing seams/patterns (no schema change — the frozen §6 trim columns
  were waiting for this):
  - **Auto-silence-trim** ([pipeline.py](src/cadence/pipeline.py) `detect_silence_trim`):
    ffmpeg **`silencedetect`** (measure-only, NOT `silenceremove`) parses leading/trailing
    silence into a `(trim_start_sec, trim_end_sec)` play window stored on the row. Runs in
    the Phase 2 idle-drain enrichment tier (tag-independent / order-free, alongside
    loudness+BPM). Like loudness, it **measures only** — the actual cut is baked into the
    device copy at Phase 4 export, keeping the library a pristine native bitstream.
  - **Manual trim** ([app.py](src/cadence/app.py) `POST /tracks/{id}/trim`): the Phase 3
    *data* path (the dashboard *UI* is Phase 4, per §8). Validates `0 <= start < end`,
    overrides the auto value, 404s an unknown id.
  - **Playlist ingestion** ([pipeline.py](src/cadence/pipeline.py) `expand_playlist` +
    [app.py](src/cadence/app.py) `POST /enqueue_playlist`): `yt-dlp --flat-playlist` lists
    entries (metadata-only, no downloads), each rendered as a canonical watch URL and pushed
    through the **single `enqueue()` path** (§11 invariant) — playlist ingest is literally
    the spine looped over N urls. A sync endpoint, so the blocking expand runs in FastAPI's
    threadpool, never the event loop.
  - **Gate (a): GREEN.** New [tests/test_editing.py](tests/test_editing.py) (7 tests) runs
    **real ffmpeg silencedetect** on synthesized silence|tone|silence WAVs (asserts the
    detected window), drives a `ready` track to populated+idempotent trim columns, and
    exercises both new endpoints (real `enqueue`, mocked `expand_playlist`). Full suite:
    **32 passed / 3 smoke deselected** (`uv run pytest`).
  - **Gate (b): GREEN.** Re-ran on the box this session: `test_real_enrichment_end_to_end`
    now also asserts concrete `trim_start/end_sec` on the all-real worker (real Rick Astley
    download → loudness/BPM/Ollama tags/art/dedup + **real silence detection**, 1 passed in
    ~69s), and a new `test_real_playlist_expand` expands a live public playlist to ≥2 watch
    URLs (1 passed in ~2s). Run with `uv run pytest -m smoke`.
- **Phase 2 (processors) deferred features — album art + dedup: COMPLETE, gate (a) green.**
  Both now run in the same idle-drain enrichment tier, gated on clean tags (§8 mini-DAG):
  - **Album art** ([art.py](src/cadence/art.py)): `fetch_art` resolves a real cover via
    MusicBrainz → Cover Art Archive **when tags are clean**, falling back to the YouTube
    thumbnail (`i.ytimg.com/.../maxresdefault→hqdefault`), so "thumbnail always" holds even
    with no MB match. `embed_art` embeds it in-file, container-dispatched (Vorbis
    `metadata_block_picture` / MP4 `covr` / ID3 `APIC`). `art_done` flips only on a
    successful embed, so a transient network miss just retries on a later idle pass.
  - **Dedup** ([dedup.py](src/cadence/dedup.py)): a normalized artist+title key (the cheap
    "title-path") stored in the frozen-schema `fingerprint` column; a collision with an
    earlier `ready` track demotes the *later* copy to **`status='duplicate'`** (see decision
    below). Runs before art so a duplicate skips the pointless cover fetch.
  - Both are fault-isolated and idempotent off their §6 flags (`art_done`, `fingerprint
    IS NULL`), matching the core-3 pattern. New deterministic tests in
    [tests/test_enrich.py](tests/test_enrich.py) mock only the network (LLM + `fetch_art`)
    and run real mutagen embedding on the fixture; 25 pass / 2 smoke deselected.
  - **Gate (b): GREEN.** `test_real_enrichment_end_to_end` now also asserts `art_done` +
    `fingerprint` on the all-real worker and was re-run this session (`uv run pytest -m
    smoke` → 2 passed in ~34s): real download → loudness → BPM → live Ollama tags → real
    cover embed (MusicBrainz/CAA or YouTube thumbnail) → dedup key, on the LAN box.
- **Phase 2 (processors) core-3: COMPLETE, gate (a) green.** Once the queue is empty the
  worker runs a second drain tier over `ready` tracks: **loudness** (measure-only via ffmpeg
  `loudnorm` analysis → `loudness_lufs`/`loudness_done`; gain is deferred to the Phase 4
  device export, keeping the library a pristine native copy), **BPM** (librosa global-tempo
  estimator → `bpm`), and **LLM tag cleanup** (Ollama, OpenAI-compatible, structured JSON +
  validate-and-retry → `artist/title/album/year`, `tags_cleaned`, embedded in-file via
  mutagen). Enrichment is keyed off the §6 flags so it's idempotent and self-healing; each
  processor is fault-isolated (one failing doesn't block the others); a no-progress pass
  throttles to the 5s poll interval. Deterministic default suite mocks only the LLM and runs
  real ffmpeg/librosa/mutagen on the fixture (`tests/test_enrich.py`).
  - **Deferred to a follow-up session (per locked decision):** album art (thumbnail +
    MusicBrainz/Cover Art Archive) and dedup (fuzzy artist+title / fingerprint). Both depend
    on clean tags (§8 mini-DAG), so they wait until tag cleanup is proven on real tracks.
  - **Gate (b) for Phase 2: GREEN.** `test_real_enrichment_end_to_end` (smoke-marked) ran
    the full real pipeline on this box — download → ffmpeg loudness → librosa BPM → live
    Ollama tag cleanup → tags embedded — in ~31s (warm model). Run with
    `uv run pytest -m smoke` (needs the LAN Ollama reachable + network for the download).
- **Phase 1 (spine): COMPLETE, gate (a) green.** `POST /enqueue` → single serial worker
  thread → yt-dlp download → ffprobe → `status='ready'`. Verified end-to-end from the
  Windows browser button: a real track lands as `{youtube_id}.opus` and the row carries
  correct `audio_format='opus'`, codec, bitrate, duration.
- Helper runs via `uv run cadence` on this box (Debian, LAN `192.168.50.112:8765`).
  systemd units are in `deploy/` but not yet installed (still launched by hand).

## Decisions locked this session (Phase 3 editing & ingestion)

- **Auto-silence-trim is measure-only**, mirroring the locked loudness decision: store the
  trim *points*, bake the cut at Phase 4 export. So we use `silencedetect` (reports
  intervals on stderr) instead of the spec's literal `silenceremove` (which would rewrite
  the audio and lose the pristine native bitstream). The §2/§11 "library is a pristine copy"
  philosophy wins over the literal spec word.
- **`trim_start_sec IS NULL` is the auto-trim done-flag** — the §6 column doubles as the
  flag, exactly like dedup's `fingerprint IS NULL`. No new column (schema frozen). After
  detection BOTH bounds are always concrete (start=0.0 if no leading silence, end=duration
  if no trailing), so a silence-free clip yields `[0.0, duration]` = an effective no-op
  window, and the flag check is unambiguous.
- **A manual trim wins over auto, permanently.** Because the done-flag is `trim_start_sec IS
  NULL`, once *either* auto-detect or the `POST /tracks/{id}/trim` endpoint writes a value,
  auto never re-runs and never clobbers a user edit. The endpoint is the Phase 3 *data*
  deliverable; the dashboard *UI* that calls it is Phase 4 (§8).
- **Playlist expansion routes through the one enqueue path.** `/enqueue_playlist` expands
  then calls the same `enqueue()` function per video (not a second DB-insert path), honoring
  the §11 invariant. Kept it a **separate endpoint** from `/enqueue` so the fast single-video
  button path (ViolentMonkey) never pays the expand's network cost; a watch-URL with a
  `&list=` is still treated as one video (extract_youtube_id grabs `v=`).
- **New `[trim]` config section** (`silence_threshold_db = -50`, `min_silence_sec = 0.5`),
  both defaulted so existing configs still load — same additive pattern as Phase 2's `[art]`.

## Decisions locked this session (album art + dedup)

- **Dedup demotes the later copy to `status='duplicate'` — a NEW lifecycle value beyond the
  §6 comment enum** (`queued|downloading|downloaded|processing|ready|error`). Rationale: the
  frozen schema has no spare boolean to mark a dup, `fingerprint` holds the dedup key, and
  Phase 4 already copies only `status='ready'` tracks — so `'duplicate'` *automatically*
  excludes it from device sync, which is exactly the desired effect. Fully reversible (flip
  back to `'ready'`). **Flag if you'd rather not expand the status vocabulary** — the only
  schema-frozen alternative is overloading `error_msg`, which is worse. The original
  (lowest-id) ingest stays the canonical `ready` track; the file is left on disk (cheap,
  re-derivable; a Phase 4 dashboard can surface dups for manual resolution).
- **Album art is embedded in-file** (mutagen), consistent with tag embedding — no sidecar.
- **Dedup v1 = normalized-exact key on *cleaned* tags**, not true fuzzy. Because tag cleanup
  already strips the channel noise that made two uploads differ, normalized-exact behaves
  like a fuzzy match on the raw titles. Normalizer folds case/accents (NFKD→ascii), strips a
  trailing `feat./ft./featuring` clause, and reduces to alnum tokens. `"with"` is
  deliberately NOT stripped (it's a title word — "Gone with the Wind").

## Deferred — pick up later

- [ ] **Scraper candidate sources need a headless browser — investigate, then decide (R3
      follow-up deferral).** RYM / Bandcamp-discover / 1001tracklists are all Cloudflare/JS-gated,
      so plain-`httpx` scraping is out (probed 2026-06-06: RYM 403; Bandcamp `/tag/`→React SPA with
      an undocumented `discover_web` API over a fixed taxonomy missing niche subgenres;
      1001tracklists serves a JS shell). The robust Last.fm `tag.getTopTracks` source now covers the
      "browse by micro-genre" intent. **The one vector Last.fm can't replicate is 1001tracklists
      DJ-set mining** (curated tracklists). Per the user: *live with the tag source for a while, then
      investigate alternatives and weigh adding a headless browser.* Options to weigh later: (a)
      Playwright/Chromium to render the SPA pages (~300 MB dep, fragile, fights minimal-deps +
      single-serial-worker ethos); (b) 1001tracklists' official API (needs approval/keys); (c) an
      alternate tracklist source with a real API; (d) accept tag-source-only. Don't build until the
      tag source has been used enough to know whether DJ-set mining is actually missed.
- [ ] **Chromaprint / fuzzy dedup (harder path).** v1 catches same-song re-uploads via
      cleaned tags only. Acoustic dedup (different masters, live vs studio, or tracks whose
      tags never cleaned) needs Chromaprint — `pyacoustid` + the **`fpcalc` binary** (not yet
      installed; no apt on this box, find a static build like ffmpeg). rapidfuzz near-match
      on the key is a lighter middle option (new dep). Store the Chromaprint in `fingerprint`
      alongside/instead of the tag key when built.
- [x] **RESOLVED (PRs #7/#8): tag-cleanup-failed tracks.** A deterministic failure now gives up
      with fallback tags (channel as artist) + `tags_cleaned=1`, so the track *does* get its
      thumbnail/cover via the normal art path and no longer re-claims every poll (the GPU-pegging
      loop). The remaining true edge — a clip the LLM partially tags but `tags_cleaned` never
      flips on a *transient* error — is just normal retry, not a stuck loop.
- [ ] **Install a JS runtime for yt-dlp (hardening).** yt-dlp warns:
      *"No supported JavaScript runtime could be found … extraction without a JS runtime has
      been deprecated, and some formats may be missing."* It works today, but some videos may
      fail or serve degraded formats without one. Fix (no sudo, lands in `~/.deno`):
      `curl -fsSL https://deno.land/install.sh | sh`. Then re-test a download.
- [x] **MOSTLY RESOLVED (PR #6): `.opus` vs. the current player.** Device sync now transcodes the
      **device copy** to mp3 at export (`[device].format = "mp3"`), so the player gets mp3
      regardless of the native library format — the library stays `.opus` (pristine, smallest).
      Still open only as a *player-indexing* question (see device-sync "Deferred verification"):
      confirm the player actually lists/plays a dropped mp3, or whether its `.LIB` index needs a
      rescan/power-cycle.

## Gotchas learned this session (Phase 3)

- **`silencedetect` needs the file's duration to classify "trailing".** ffmpeg emits a
  paired `silence_end` at EOF, so a trailing silence looks like any other interval — we pass
  in `duration_sec` (already on the row from probe) and treat an interval whose end is within
  `_EDGE_EPS_S` (0.25s) of the duration as trailing. Leading = interval starting within the
  same epsilon of 0. A dangling `silence_start` with no paired end is also treated as
  trailing (defensive).
- **`detect_silence_trim` is the only Phase 3 step that touches `duration_sec`** — the worker
  guards `row["duration_sec"] is not None` before running it (a `ready` track always has it,
  but skip-not-crash if some retrofit row doesn't).
- **FastAPI runs sync (`def`) path operations in a threadpool**, which is why
  `/enqueue_playlist` can call the blocking `yt-dlp` expand directly without an `async`
  offload and without blocking the event loop. The existing `/enqueue` is sync for the same
  reason. (If either is ever converted to `async def`, the subprocess call must move to a
  threadpool/executor.)
- **The Phase 3 gate (a) synthesizes its own silence fixtures** (numpy+soundfile, like the
  Phase 2 click-train test) — silence|tone|silence WAVs — rather than committing a padded
  audio file. The committed `sample.opus` is essentially silence-free, so it only exercises
  the `[0.0, duration]` no-op path; the synthesized clips prove real leading/trailing
  detection.
- **`PLAYLIST_SMOKE_URL` in [tests/test_smoke.py](tests/test_smoke.py) is a live public
  playlist** — if YouTube ever 404s it the gate-(b) ingestion test fails; swap in any stable
  public playlist with several videos. Expansion is metadata-only so it's fast and downloads
  nothing.

## Gotchas learned this session (album art + dedup)

- **mutagen cover embedding is NOT covered by `easy=True`** (which the tag writer uses) — it
  needs per-container handling: opus/ogg via a base64 FLAC `Picture` in
  `metadata_block_picture`, m4a via `MP4Cover` in `covr`, mp3 via an `APIC` ID3 frame.
  `art.embed_art` dispatches on suffix; the unit test round-trips all three on the fixture.
- **The art unit test uses fake image bytes** (`b"\xff\xd8\xff\xe0" + padding`). mutagen
  embeds arbitrary bytes without validating them, so the default gate needs no real encoder
  / no Pillow — real cover bytes are smoke-test turf.
- **Dedup ran before art on purpose** in `_enrich`: a duplicate is demoted first so it skips
  the (wasted) cover fetch. loudness/bpm still run on a duplicate before it's caught (they're
  earlier in the method and tag-independent) — minor wasted CPU, accepted for v1.
- **`fingerprint IS NULL` is the dedup done-flag** (no new column). Once set, dedup never
  re-runs for that track; that's why a demoted dup keeps its key and the canonical stays
  `ready`.
- **Dedup only looks *backward* (`id < track_id`)**, which assumes tags clean in id-order —
  true for the normal serial drain. The one miss: if an earlier-id track's tag cleanup fails
  and only succeeds *after* a later-id copy was already keyed, the later copy became the
  "original" and the earlier one won't catch it (it only scans lower ids). Rare (needs
  out-of-order cleaning); if it bites, switch `find_duplicate` to scan any same-key `ready`
  track and demote the higher id. Documented, not fixed for v1.
- No new dependencies — album art + dedup are httpx + mutagen + stdlib (`unicodedata`/`re`).
  MusicBrainz requires an identifying `User-Agent` (their API policy) → new `[art]` config
  section (`musicbrainz_enabled`, `user_agent`), both defaulted so existing configs still load.

## Gotchas learned this session (Phase 2)

- **librosa `beat_track` is the wrong tool for a single BPM number** — it collapses to
  `0.0` on signals it can't phase-lock (it returned 0 on both the tonal fixture and a clean
  120-BPM click train). Use `librosa.feature.rhythm.tempo` (the global-tempo estimator)
  instead; it returns ~117 on that click train. Also: `librosa.feature.rhythm` must be
  **explicitly imported** (`from librosa.feature.rhythm import tempo`) — lazy-loader doesn't
  reliably populate it via `librosa.feature.rhythm.tempo` attribute access.
- `detect_bpm` decodes through **ffmpeg to a temp WAV first**, then librosa — this dodges
  librosa/soundfile/audioread opus-decode flakiness and reuses the static ffmpeg.
- **`uv`, `ffmpeg`, and the bpm decode all need `~/.local/bin` on PATH.** A bare shell here
  doesn't have it; tests/CLI must run with `PATH="$HOME/.local/bin:$PATH"` (or via systemd
  with the right `Environment=`). Symptom: `binary not found: ffmpeg` / `uv: command not found`.
- Loudness is **measured, not applied** in Phase 2 (decision locked with the user): we store
  the measured integrated LUFS; the actual gain gets baked into the device copy at Phase 4
  sync. Re-targeting LUFS later is a re-export, not a library reprocess — and avoids a lossy
  opus re-encode.
- `httpx` moved from a dev-only dep to a **runtime** dep (it's now the Ollama client). The
  Starlette TestClient deprecation warning about `httpx2` is harmless.
- **Librarian model is now `qwen3:30b-a3b`** (was `qwen2.5:7b` in the spec, which isn't
  pulled on the box). It returns clean JSON with no `<think>` leakage under
  `response_format=json_object`. `llama3.3:70b-instruct-q4_K_M` is also pulled but **500s**
  on the OpenAI-compatible `response_format` path — avoid it for the librarian.
- **LLM timeout is 180s** (was 60s): a cold 30B model load into VRAM blew past 60s on first
  call. Warm calls are a few seconds.
- The librarian schema requires a string `artist`/`title`. A **non-music** clip (e.g. the
  Phase 1 smoke URL "Me at the zoo") legitimately yields `artist: null` → schema-validation
  failure after retries → `tags_cleaned` stays 0 (loudness/BPM still succeed; track stays
  `ready`). The Phase 2 enrichment smoke test therefore uses a real music URL. If
  non-music ingestion ever matters, make `artist` Optional and adjust the gate.
- Smoke tests must use the **real** `[llm]` config — the conftest `cfg` fixture points llm
  at `localhost` (nothing there); `test_real_enrichment_end_to_end` does
  `replace(cfg, llm=load_config().llm)` to get the LAN endpoint while keeping tmp paths.

## Gotchas learned (Phase 1)

- A hand-backgrounded `uv run cadence` leaves an orphaned child holding the port if you
  `kill` the wrapper PID — use `Ctrl-C` in its terminal, or run it under systemd (clean tree
  shutdown). "Address already in use" on :8765 = a stale child; find it with
  `ss -ltnp | grep 8765`.
- After editing `pipeline.py`/worker code, **restart `uv run cadence`** — the running process
  holds the old code in memory.
- `--download-archive` (`var/archive.txt`) makes yt-dlp skip a re-download even if the file
  was deleted. To force a clean re-fetch of one track: delete its `tracks` row, its file,
  AND its line in `archive.txt`.
- From **Windows** PowerShell, `curl` is an alias for `Invoke-WebRequest` (different syntax);
  use `curl.exe` or `Invoke-RestMethod`, and target `192.168.50.112`, not `localhost`.
