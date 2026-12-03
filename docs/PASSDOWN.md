# Cadence — Passdown notes

Operational handoff between build sessions. **Frozen design:** [Cadence.md](Cadence.md).
**Full detail of any past phase:** git history + the file itself. **This file** = current state,
the standing contracts/gotchas that still bite, and open deferred work. Compressed 2026-06-06
(the per-phase narratives were collapsed into the Release ledger below; recover prose from git).

---

## NOW / NEXT — the repo is PUBLIC (2026-12-03); rec-engine roadmap complete

**The repo went public on 2026-12-03** after a three-PR prep, all merged 2026-12-02 (`main`
`9fc234c`, suite **372 pass / 5 smoke deselected**): **#54** scrub + docs move + MIT licence,
**#55** CI + ruff, **#56** README rewrite. Detail in the Release ledger; the rules that follow
from being public are in Standing gotchas ("Public repo").

**Not deployed yet.** #54–#56 change no runtime behaviour (docs, templates, lint-only edits), but
the server checkout still sits on the merged-and-deleted `fix-ytdlp-update-restart` branch at
`6758559` with the weekly timer's uncommitted `uv.lock` bump. Next time on the box: `git checkout
main && git pull && uv sync && sudo systemctl restart cadence`.

**Live rec-engine state, read 2026-12-03 (supersedes the "NOT yet deployed" lines below).**
#45–#49 are live. The chips-v2 redistill fired 2026-07-06 (4 rated+noted rows still at
`chars_done=0`). The `audio_features` backfill is complete (626/626 ready tracks; 437/448 rated).
`acoustic_bonus` is absent from the live `config.toml`, so the 0.5 default applies. Last eval
(2026-10-16): **AUC 0.6545 at n=425** (107 pos / 318 neg). Outcome ledger: 192 verdicts, 12%
kept; keep-rate by score tercile 2% / 13% / 28% (n=47 each).

**▶ NEXT (new, in rough order):**
(a) **Tag-poor AUC did not hold on live data: 0.5038 at n=75**, against 0.6019 at n=56 in the
sweep that shipped the acoustic term ON. Overall AUC rose, so the term is not obviously harmful,
but it is not doing the job it was added for. Re-run the gate on a /tmp copy of the live DB with
`acoustic_bonus` swept, and check whether the tag-poor population itself changed. The README
states this figure publicly as an open problem.
(b) **The taste profile has not rebuilt since 2026-10-16** although `ratings_since_profile` is 23
against `profile_refresh_every_n=10`. Observed, not investigated. The profile text reads
"auto-generated, no LLM", so the deterministic floor is in use; check whether the idle-tier
rebuild is stalling or just waiting on the LLM endpoint.
(c) the deploy step above; (d) the older items in the section below (`implicit_bonus` evaluation,
`auc_tag_poor` in the Settings panel) still stand.

---

## Rec-engine roadmap state as of 2026-07-06 (history; deploy lines superseded above)

**2026-07-05 was a three-wave build day, all parallel agents in worktrees, one branch+PR each,
merged same-day** (details in the Release ledger): the **backlog batch** (#34 ListenBrainz / #35
playlist monitoring / #36 fuzzy+acoustic dedup + deno install), then **rec-engine roadmap items
1–4** (#39 back-test harness / #38 outcome ledger / #40 rating timestamps+decay / #41
graph-affinity term), then **items 5+7** (#43 batch triage / #42 reason-chip polarity). Cross-PR
conflicts were rare and trivially additive (an import line, config blocks, an eval.py docstring).

**2026-07-06 added a two-PR follow-on wave** that closed the last two open scoring questions:
**#45 `graph-affinity-unlock`** (built the disliked-seed cache coverage the #41 graph verdict was
waiting on, re-ran the gate, recorded the verdict) and **#46 `chips-v2-tag-targeted`** (the chip
vocabulary v2 that was "in design discussion" last passdown). `main` `68369f7`, suite **330 pass /
5 smoke deselected** — this is the current combined figure; the "308" above is the 07-05 snapshot.
With these two, the rec-engine roadmap's scoring items were all either shipped-or-decided.

**Later on 2026-07-06 the final wave landed: the roadmap is now exhausted.** **#48
`preview-telemetry`** (roadmap #6) and **#49 `acoustic-taste-vector`** (roadmap #8) merged after
parallel worktree builds — `main` `62c4f18`, suite **366 pass / 5 smoke deselected**. #49's union
merge with #48 surfaced one real cross-feature interaction (the new `features_done` scoring gate
vs. the telemetry test fixtures — fixed in `13e67b1`); everything else was trivially additive.
Every item in `~/cadence-rec-engine-roadmap.md` (#1–#8) is now shipped, and every scoring term has
a recorded gate verdict. What remains is operational: deploy + the post-restart follow-ups in NEXT.

**Deploy state:** **#34–#43 are LIVE** (service restarted **2026-07-06 06:50** with code through
#43; config.toml opted into `[listenbrainz]` + `[monitor]`, both validated). **#45/#46/#48/#49 are
merged but NOT yet deployed** — the next `sudo systemctl restart cadence` picks all four up
(additive migration for #48/#49 columns runs in `init()`), fires the chips-v2 one-shot redistill
(see below — **it needs Ollama reachable at that restart**), and starts the worker's
`audio_features` idle backfill (~3s/track ≈ 13 min per 270 tracks at observed speed; auditions
can't score until their own vector exists — self-heals as the backfill drains, and the acoustic
term stays 0 until ≥3 featurized rows per side). Smoke for that restart: the graph term stays 0
(self-gated) so audition ranks are unchanged at first; a rating still offers the chip vocab (now
`too_mellow`/`too_harsh` + the track's own tags as `± tag:` chips) and round-trips;
`GET /api/discover/metrics` serves (now with the `preview` play-through block); after the feature
backfill covers the rated set, audition scores shift as the acoustic term comes alive.

**The measurement layer is the big shift — every scoring change now has an acceptance gate:**
- **`eval.py` (#39):** leave-one-out AUC over all rated tracks using the production
  `score_candidate` + deterministic profile floor (LLM skipped; held-out row excluded from profile
  AND ScoringContext AND neighbor affinity). Persists `taste_auc`/`taste_calibration_json` in
  `settings`; recomputed at every profile rebuild; why-panel shows calibrated deciles.
  **Baseline progression, n=270 (68 pos / 202 neg):** #39 established **0.6182** → chip polarity
  #42 **0.6192** → chips-v2 aliases #46 **0.6283** (a floor — measured before the redistill runs)
  → acoustic term #49 **0.6392** (with features backfilled + `acoustic_bonus=0.5`; also reports
  the new **`auc_tag_poor`** subset figure — 0.5819→**0.6019** at 0.5).
  Validate on a **/tmp copy** of the live DB — never write `var/cadence.db`.
- **`outcomes.py` (#38):** append-only `audition_outcomes` ledger (kept/rejected/deleted, score
  snapshotted BEFORE promotion NULLs it, provenance). `GET /api/discover/metrics` + "Discovery
  performance" Settings panel: keep-rate, 30-day trend, per-provenance breakdown — this is what
  judges whether ListenBrainz converts. Ledger starts empty (old verdicts unrecoverable).

**Gate verdicts so far:** chip polarity (#42) **passed** — 0.6182 → **0.6192** at the shipped
`[discovery].chip_weight=1.0` (monotone to 0.6217 @ 3.0; kept 1.0 to avoid overfitting n=270).
Chip vocab v2 (#46) **passed** — 0.6192 → **0.6283 from the legacy-alias remap alone** (a floor;
the redistill that re-emits notes under the v2 prompt hasn't run yet). Graph affinity — the #41
"failed OFF" verdict is now **fully resolved, not merely suspected: it STAYS OFF** (`graph_bonus=0.0`).
#45 built the missing coverage (idle `fetch_disliked_similar` pass drips 👎-artists' similar lists
into `lastfm_similar_cache`; **disliked seeds 2→137, rated-artist coverage 66%→92%**) and re-ran the
gate — the term is **monotone worse with coverage closed: AUC 0.6192→0.6135 @ `graph_bonus=1.0`**.
Root cause holds at this data volume: positive and negative neighbourhoods overlap too much at n=270
for the signed affinity to separate. **This is a decided negative, not a pending unlock** — the
infrastructure (fetch pass + self-gate) merged so a *future, higher-volume* re-test is a one-line
`graph_bonus` flip, but nothing to act on today (see Deferred).
**Acoustic taste vector (#49) PASSED — the first *new term* to clear the gate ON.** Sweep on the
live DB with all 269 reachable rated rows featurized offline: overall AUC 0.6283→**0.6392** and
tag-poor-subset (n=56, ≤1 lastfm tag — the exact population the term exists for)
0.5819→**0.6019**, on a broad 0.5–0.75 plateau (0.6403 peak @ 0.65). **Shipped ON at
`[discovery].acoustic_bonus=0.5`** — the tag-poor peak and the LOW end of the plateau, same
restraint as chip_weight's 1.0-not-3.0 call. Preview telemetry (#48) has no gate verdict by
design: its implicit term ships **OFF** (`implicit_bonus=0.0`, opt-in) until real play/skip data
accrues — re-run the gate on a live-DB copy before ever raising it.

**Also shipped in the wave (quick recall):** `feedback_at` column + 180d half-life decay
(floor 0.25×; legacy undated ratings sit at the floor; fixed `_gather_rated`'s id-order-as-recency
bug — #40). One verdict write path: `_rate_track`/`_delete_track_row` helpers behind the feedback,
delete, AND new `POST /api/discover/verdict-batch` endpoints; batch bumps `ratings_since_profile`
ONCE (#43). Triage list mode with keyboard + bulk drop-below-score / kill-this-seed (#43).
`taste.REASON_CHIPS` polarity map, JS↔Python consistency-tested (#42).

**▶ NEXT (open, in rough order):** (a) **the deploy restart** — one `sudo systemctl restart
cadence` (with Ollama up) takes #45–#49 live, fires the chips-v2 redistill, and starts the
`audio_features` backfill; (b) **re-measure AUC after both post-restart passes drain** (0.6283 is
the alias-only chips floor; 0.6392 assumed a fully-featurized rated set — confirm the live worker
backfill reproduces it, and watch `auc_tag_poor` in the eval blob); (c) once real play/skip data
accrues, **evaluate raising `implicit_bonus`** off 0 against the gate; (d) surface `auc_tag_poor`
in the Settings eval panel (stored but not rendered); (e) the smaller deferred items below. The
roadmap itself is **done** — every item shipped or verdict-recorded. Rejected-for-now list
unchanged (LLM reranker, explore/exploit tuning, label mining, duels, auto-tuned weights — gated
on ledger evidence).

**How the scorer works** (`discover.py`, for when you extend it):
`score = Σ tag_weight(candidate tags) + artist_weight(artist) + graph_bonus·neighbour-affinity
+ acoustic_bonus·nearest-centroid (#49, ON at 0.5) + harmonic-fit + novelty
+ implicit_bonus·play/skip (#48, OFF)`, written to the **`candidate_score`** column (R1-reserved —
no migration). The taste terms are signed, so "− disliked" is just the profile's negative weights (no
separate term); chip tokens (#42, and #46's tag-targeted `tag:±` chips) live inside `tag_weights`;
profile weights carry the `feedback_at` half-life decay (#40); the graph term (#41/#45) is
weight-0 AND self-gated (`build_neighbor_affinity` returns an empty map until ≥
`graph_min_disliked_seeds` cached seeds carry a negative weight, so it can never regress to the
rejected liked-only regime even if `graph_bonus` is raised early). Read the R4a
profile via **`taste.load_profile(conn)`**; `discover.build_scoring_context(conn, cfg)` bundles it
with the dominant tempo bands + library tag-counts + neighbor affinity into a `ScoringContext`,
and `score_candidate(*, tags, artist, bpm, ctx)` is the pure, testable core. **Any change here
must beat (or hold) the eval.py LOO gate — see NOW/NEXT for the baseline.**
- *Sequencing:* a candidate has no `bpm`/tags until enriched, so the full score is a **post-
  enrichment worker idle pass** (`discover.score_auditions`, gated on bpm+tags_cleaned+chars_done
  +features_done [+lastfm_done when keyed]; `candidate_score IS NULL` is the done-flag). Harmonic-fit reuses R5's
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

**Signal volume (checked 2026-07-05):** live DB has **270 rated tracks** (68 👍/🔥 / 202 👎) —
the "52 ratings" figure in the roadmap doc is stale; the rated set grew ~5× during the user's
test-drive, so scoring changes have real signal to be judged against. 106 rated tracks carry
free-text notes (a rich, under-mined vein — see chip vocab v2 in Deferred).

**Deploy status:** live service runs **#43**-era code (restarted 2026-07-06 06:50) — **#45/#46/#48/#49
await the next restart** (which also fires the chips-v2 redistill — needs Ollama — and the
`audio_features` backfill), see NOW/NEXT. (Reminder
for static-asset changes: the §6 `no-cache` middleware
forces browser revalidation, so a hard-refresh shouldn't be needed if the UI looks stale — check
that middleware first.)

---

## Standing contracts & invariants (read before touching the spine)

- **§11 single enqueue path is law.** Every ingest (incl. the playlist monitor and every
  discovery source) goes through `enqueue()` / `/enqueue` / `/enqueue_playlist` — never a second
  DB-insert path. `enqueue(..., source_kind=, discovered_via=, playlist_id=)` sets provenance on
  INSERT only (re-enqueue keeps the original — a manual track re-surfaced by discovery is never
  demoted).
- **One verdict write path (the enqueue law's mirror, since #43).** Feedback, hard-delete, AND
  `POST /api/discover/verdict-batch` all route through `app._rate_track`/`app._delete_track_row` —
  promotion semantics, the `feedback_at` stamp, the pre-NULL `candidate_score` ledger snapshot
  (`outcomes.record`), and the no-`updated_at`-bump invariant live there ONCE. Never add a parallel
  verdict path; batch operations bump `ratings_since_profile` once per batch, not per item.
- **Scoring changes must pass the eval.py LOO gate.** Copy the live DB to /tmp (never write
  `var/cadence.db`), run the harness, beat-or-hold the baseline AUC (NOW/NEXT has the current
  number). The gate already rejected one plausible term (graph affinity) that would otherwise have
  shipped as silent noise — trust it over intuition.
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

- **Public repo (since 2026-12-03).** Everything pushed is world-readable, including PR bodies,
  commit messages and this file. Never commit LAN addresses, account names, home paths or
  anything from `.env` / `config.toml`; use the `<user>` / `<server-lan-ip>` placeholder style.
  Screenshots show the real library, so only publish ones the owner has seen. Commits in this
  checkout use the GitHub noreply identity (repo-local `git config`; the global one is still a
  placeholder). Decided 2026-12-02: history was kept, not rewritten, so pre-December commits
  carry the old author emails; `.mailmap` folds the placeholder identities for `git shortlog`.
- **CI gates every PR**: `uvx ruff check src tests` plus `uv run pytest` on Python 3.11 and 3.13
  (`.github/workflows/ci.yml`). Run both locally before pushing. Ruff is lint-only (no
  formatter); B905 and SIM108 are ignored on purpose (see `pyproject.toml`). ruff and
  `astral-sh/setup-uv` are pinned to exact versions; setup-uv has no moving major tag.
- **`deploy/` files are templates.** They contain `<user>` placeholders; `sudo cp deploy/x.service`
  installs a broken unit. Render first: `deploy/render.sh "$OUT"`, then copy from `$OUT`
  (`deploy/README.md`). Rendering with the server's own user reproduces the installed units.
- **Docs live in `docs/`** (`Cadence.md`, `CHEATSHEET.md`, this file). Code comments still say
  "Cadence.md §N"; that is the same file.
- **The agent's `gh` token cannot** read CI check results or issues, or edit repo settings.
  `gh pr view N --json mergeStateStatus` is the only indirect CI signal; otherwise ask the owner.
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

- [ ] **Repo description and topics** are still the pre-public ones ("Platform for curating my
      running playlists", no topics). Owner-only (repo settings). Suggested description:
      "Self-hosted music pipeline for running: YouTube to a tagged, loudness-normalized offline
      library, with a recommender gated by offline back-tests." Suggested topics: `python`,
      `fastapi`, `sqlite`, `self-hosted`, `music`, `yt-dlp`, `ffmpeg`, `recommender-system`,
      `llm`, `systemd`.
- [ ] **Stale remote branch `recommender-r2-characterize`**: PR #19 merged, but the branch holds
      3 commits that are not in `main`. Left alone during the 2026-12-02 branch cleanup (46 merged
      branches deleted). Inspect, then merge or delete.
- [ ] **`zip(strict=True)` in the scorer (ruff B905).** `discover._standardize` / `_cosine` and
      two sites in `eval.py` zip vectors without `strict=`; a length mismatch truncates silently.
      Making it strict turns that into an exception, so it needs its own PR and a decision.
- [ ] **API token auth.** The helper has no authentication and binds `0.0.0.0`: every route,
      including the `DELETE`s, the librarian-prompt `PUT` and `POST /api/sync-now` (which starts
      the root `cadence-sync.service` via the sudoers drop-in), is open to anything that can reach
      the port. Decided 2026-12-02: **LAN-only by design, documented** in the README and
      `config.example.toml`; a token is backlog, not a blocker. Shape when built: optional
      `[server].api_token` (unset = today's behaviour), one FastAPI dependency that checks a bearer
      header on every route except `GET /health`, the userscript sends the header, and the
      dashboard gets it from a login prompt stored in `localStorage`.
- [ ] **Rec-engine roadmap, remaining items** (full doc at `~/cadence-rec-engine-roadmap.md`;
      items 1–5+7 shipped 2026-07-05, graph-unlock #45 + chip vocab v2 #46 on 2026-07-06 — the rest
      of the doc is these two): **#6 preview play/skip telemetry** (reserved `play_count` column +
      additive `listen_ms`/`skip_count`; sendBeacon endpoint, no `updated_at` bump; feeds the
      ledger; separable capped scoring term) and **#8 acoustic taste vector** (L — librosa
      MFCC/contrast/chroma features + `features_done` flag via the worker idle-tier pattern;
      nearest-centroid liked/disliked term; must pass the eval gate, esp. on the tag-poor subset).
      **Both are being built in parallel right now**; once merged the roadmap is exhausted.
- [ ] **Run the chips-v2 redistill (needs Ollama at restart).** #46 shipped a one-shot,
      settings-gated pass (`chips_v2_redistilled` key, `worker.redistill_notes_for_chips_v2`, fired
      from app startup) that resets `chars_done=0` on every rated+noted track so the characterize
      idle tier re-distills their notes under the v2 prompt (canonical vocab + `tag:±` emission).
      The reset fires at the next restart, but **the actual re-distillation only happens as the
      worker drains and requires Ollama reachable** — a keyless/offline restart leaves the re-emit
      pending. The 0.6283 AUC is the alias-only floor; **re-measure once the redistill completes**
      (a note-rich vein — 106 rated tracks carry free-text — so there is headroom above the floor).
- [ ] **Graph term — re-test at higher rating volume only.** #45 CLOSED the coverage gap (idle
      `fetch_disliked_similar` pass + `[discovery].disliked_seed_batch`; disliked seeds 2→137,
      rated-artist coverage 66%→92%) and re-ran the gate: the term is **monotone worse even with
      coverage** (0.6192→0.6135 @ `graph_bonus=1.0`) because pos/neg neighbourhoods overlap too much
      at n=270. **This is decided OFF, not pending.** The infrastructure and the `graph_min_disliked_seeds`
      self-gate are merged, so the *only* open action is to **re-run the eval gate at a materially
      larger rated set** and flip `graph_bonus` off 0.0 iff it finally clears — a one-line config
      change, no code. Don't re-attempt until rating volume has grown well past 270.
- [ ] **Align the LLM taste-profile *digest* prompt with `taste.REASON_CHIPS`.** #46 taught the
      *distillation* prompt (`_CHARACTERIZE_SYSTEM`) the canonical vocab + `tag:±` emission, but the
      `summarize_taste` profile digest still sees raw chip names, not the polarity/token expansion;
      only the deterministic floor (what the eval grades and the fallback) folds them. Even lower
      urgency now that the distill side is aligned (#42/#46 follow-up).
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

- **Public release prep, repo made public 2026-12-03.** `PR #54` (`public-prep-scrub`,
  `bdaf6c4`) + `PR #55` (`ci-ruff`, `b08504d`) + `PR #56` (`readme-public`, `c98a389`), merged
  2026-12-02, `main` `9fc234c`, suite **372**. Pre-flight audit of all 128 commits and 53 PR
  bodies found no secret ever committed. #54: `deploy/` units templated to `<user>` with
  `deploy/render.sh` + `deploy/README.md` (round-trip verified against the installed units); LAN
  addresses removed from docs, example config and userscript; the three root docs moved to
  `docs/`; MIT `LICENSE`; `config.example.toml` states the API is unauthenticated and LAN-only;
  token auth added to Deferred. #55: GitHub Actions (ruff + pytest on 3.11/3.13 with ffmpeg and
  fpcalc), ruff config, lint fixes with no behaviour change, `license = "MIT"` in `pyproject`.
  Without fpcalc the suite is 368 pass / 4 skipped. #56: README rewritten around what the project
  does today, with the back-test results (including the rejected graph term and the live
  tag-poor figure), an architecture diagram, two dashboard screenshots in `docs/img/`, and
  `.mailmap`. The test fixture `sample.opus` was confirmed to be a synthetic 440 Hz tone.
- **Roadmap final wave: preview telemetry + acoustic taste vector (gate PASSED, ON at 0.5).**
  `PR #48` (`preview-telemetry`, `5f862ec`) + `PR #49` (`acoustic-taste-vector`, `68bc2d6`), merged
  2026-07-06, `main` `62c4f18`, suite **366**; docs `PR #47` same day. #48 (roadmap #6): additive
  `skip_count`/`listen_ms` columns (reserved `play_count` becomes the play-through counter);
  fire-and-forget `POST /api/tracks/{id}/play` beacon (`navigator.sendBeacon` from both audition
  players on ended/switch/tab-away, NOT pause; server classifies play-through vs early skip against
  `[discovery].implicit_dwell_sec=20`; NEVER bumps `updated_at`, test-asserted); why-panel dwell
  line; per-provenance play-through rate in `GET /api/discover/metrics` beside keep-rate;
  `telemetry.implicit_term` = shrunk (plays−skips)/(plays+skips) under `[discovery].implicit_bonus`
  — **ships OFF (0.0), opt-in**, separable from taste weights. #49 (roadmap #8): 33-float librosa
  vector (13 MFCC + 7 spectral-contrast + 12 chroma + tempo means; RMS-normalized waveform; lazy
  imports per the librosa gotcha) in additive `audio_features`+`features_done`; worker idle
  backfill; `build_acoustic_model` z-scores dims over the rated set, clamps centroids ±2.5σ/dim,
  two-sided gate ≥3 featurized rows per side; `acoustic_term = cos(vec,liked)−cos(vec,disliked)`;
  `score_auditions` gate adds `features_done=1`; eval reports **`auc_tag_poor`** (≤1 lastfm tag)
  with the model built leakage-safe from LOO-others only. **Gate (live-DB copy, 269/270 rated rows
  featurized offline): overall 0.6283→0.6392, tag-poor 0.5819→0.6019 @ 0.5 (plateau 0.5–0.75) —
  shipped ON, `[discovery].acoustic_bonus=0.5`.** Merge note: #49×#48 union surfaced the
  `features_done`-gate-vs-telemetry-fixture interaction (`13e67b1`) — when two branches both extend
  `score_auditions`, re-run the OTHER branch's tests after the union.

- **Graph-affinity unlock (verdict: STAYS OFF) + chip vocab v2.** `PR #45` (`graph-affinity-unlock`,
  `27edae0`) + `PR #46` (`chips-v2-tag-targeted`, `4917543`), merged 2026-07-06, `main` `68369f7`,
  suite **330**. #45: idle `fetch_disliked_similar` pass drips 👎-artists' Last.fm similar lists into
  `lastfm_similar_cache` (`[discovery].disliked_seed_batch=5`, 0 disables) so `build_neighbor_affinity`'s
  negative side gets real coverage; `[discovery].graph_min_disliked_seeds=10` self-gate returns an
  empty affinity map (term contributes 0) until ≥10 cached seeds carry a negative weight — the
  liked-only regime #41's gate rejected can never recur, whatever `graph_bonus` is set to. **Verdict:
  coverage closed (disliked seeds 2→137, rated-artist coverage 66%→92%) but the LOO gate STILL
  rejects — AUC 0.6192→0.6135 @ `graph_bonus=1.0`, monotone worse** (pos/neg neighbourhoods overlap
  at n=270). `graph_bonus` stays 0.0; infra + self-gate merged so a future higher-volume re-test is
  a config flip, not code. #46: chip vocab v2 — `wrong_energy` split into `too_mellow` (matchable
  tokens chill/ambient/downtempo/calm — a live probe showed its 24 uses nearly always meant
  *too-little-energy*) and `too_harsh`; `not_for_running` canonicalizes the LLM's
  not_for_running/not_good_for_running synonym pair; `_LEGACY_CHIPS` read-time alias map +
  `_LEGACY_TOKEN_CHIPS` (`no_soundtracks`→−soundtrack) keep months of history's teeth with **no
  migration**; **tag-targeted `tag:±<tag>` chips** whose vocabulary is the candidate's own tags
  (matchable by construction; chip sign dominates rating sign per #42); librarian distill prompt v2
  (`_CHARACTERIZE_SYSTEM` canonical vocab + tag-targeted emission); one-shot settings-gated redistill
  (`chips_v2_redistilled`, `worker.redistill_notes_for_chips_v2`, fired at app startup) resets
  `chars_done` on rated+noted tracks so the characterize idle pass re-emits under the v2 prompt —
  **NEEDS OLLAMA REACHABLE at next restart**. LOO gate PASSED **0.6192→0.6283 from the alias remap
  alone** (a floor; redistill not yet run). ⚠️ await restart (deploys both + fires the redistill).
- **Roadmap 5+7 — batch triage + chip polarity.** `PR #43` (`audition-batch-triage`) + `PR #42`
  (`taste-reason-chip-polarity`), suite **308**. #43: verdict logic factored into shared
  `_rate_track`/`_delete_track_row` (one write path); `POST /api/discover/verdict-batch`
  (up/fire/down/drop, skip-and-report on in-flight/missing, single `ratings_since_profile` bump);
  triage list view w/ j/k/space/f/h/x/d/u keys (suppressed in inputs/modals), bulk drop-below-score
  + kill-this-seed via confirmDialog (exact counts, hard-delete warning). Undo limits: drop is
  unrecoverable; un-rating a promoted track leaves it in the Library (promotion is terminal). #42:
  `taste.REASON_CHIPS` polarity map (chip → polarity + matchable tokens; JS-vocab consistency
  test); chips add `polarity × |rating| × decay × chip_weight` to tag_weights; `[discovery].
  chip_weight=1.0`; LOO gate PASSED 0.6182→0.6192. Only `too_poppy→pop` matches real crowd tags
  today; `wrong_energy` (top chip) deliberately tokenless (ambiguous). ⚠️ await restart.
- **Roadmap 3+4 — rating timestamps/decay + graph affinity.** `PR #40` (`taste-recency-decay`) +
  `PR #41` (`scoring-graph-affinity`), suite **287**. #40: additive `feedback_at` (stamped on rate,
  NO `updated_at` bump), `_gather_rated`/eval order by it (fixes id-order-as-recency truncation),
  half-life decay `[discovery].taste_halflife_days=180` floored at 0.25×; NULL policy = floor (all
  legacy ratings undated — decay engages as fresh signal accrues; AUC no-regress verified). #41:
  `build_neighbor_affinity` from `lastfm_similar_cache` (signed, rank-decay 0.85, cap 1.5) +
  `graph_term` in `score_candidate`/`_prescore` + neighbourhood explain line — **shipped
  `graph_bonus=0.0`**: LOO gate rejected it (Δ +0.0005 = noise; liked-only cache coverage — see
  Deferred unlock). Honest negative result; behaviour unchanged at default.
- **Roadmap 1+2 — back-test harness + outcome ledger.** `PR #39` (`eval-backtest-harness`) +
  `PR #38` (`audition-outcome-ledger`), suite **268**. #39: `eval.py` LOO AUC + decile/isotonic
  calibration off the deterministic floor (held-out row excluded from profile/context/affinity);
  persisted `taste_auc`/`taste_calibration_json` in settings; recomputed at profile rebuild; decile
  labels in why-panel; established **live baseline 0.6182 @ n=270** (and surfaced that the rated
  set had grown 5× past the docs' "52"). #38: append-only `audition_outcomes` (verdict + pre-NULL
  score snapshot + provenance) via new `outcomes.py`; `GET /api/discover/metrics`; "Discovery
  performance" Settings panel (keep-rate, trend, per-provenance, counts-beside-percentages).
  Ledger accrues from deploy forward only.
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
