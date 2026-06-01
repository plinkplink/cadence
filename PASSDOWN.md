# Cadence — Passdown notes

Operational handoff between build sessions. The frozen design lives in [Cadence.md](Cadence.md);
this file is the running log of "done / deferred / gotchas". Newest at top.

## Phase 4 — kickoff notes for fresh sessions (READ FIRST)

Phases 1–3 are merged to `main` and green; Phase 4 (dashboard + playlist monitoring + udev
device sync, §8) is the **sequential, integrates-everything** phase. Suggested sub-sequence
across sessions: **device sync first** (it activates all the P2/P3 data and proves the export
contract), then the **dashboard** (the capstone that surfaces it), then **playlist monitoring**
(smallest; a timer that diffs and re-enqueues). Cross-cutting contract a new session MUST know:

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
- **Env/run:** `PATH="$HOME/.local/bin:$PATH"` is required (uv, ffmpeg, **and now `gh`** live
  there). `uv run pytest` = 32 pass / 3 smoke deselected; smoke needs network + LAN Ollama.
  `gh` (2.93.0) is installed and authed as `plinkplink` (fine-grained PAT with Contents +
  Pull requests write) — `gh pr create` / `gh pr merge` work directly, no browser detour.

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
- **Sync is reconcile, not append, and idempotent by filename** (present ⇒ already baked, skip).
  Tradeoff: a *post-sync* manual trim/tag edit won't re-bake until the old file is removed
  (delete it on the device, or a future "force re-sync" flag). Accepted for v1.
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

- [ ] **Chromaprint / fuzzy dedup (harder path).** v1 catches same-song re-uploads via
      cleaned tags only. Acoustic dedup (different masters, live vs studio, or tracks whose
      tags never cleaned) needs Chromaprint — `pyacoustid` + the **`fpcalc` binary** (not yet
      installed; no apt on this box, find a static build like ffmpeg). rapidfuzz near-match
      on the key is a lighter middle option (new dep). Store the Chromaprint in `fingerprint`
      alongside/instead of the tag key when built.
- [ ] **Album art on non-music / tag-cleanup-failed tracks.** Art is gated on `tags_cleaned`
      (the §8 mini-DAG), so a track whose librarian pass never validates (e.g. a non-music
      clip → null artist) never gets even the always-available YouTube thumbnail, and stays
      mildly re-claimed every poll interval (loudness/bpm done, tags/art/dedup all skip →
      no-progress → throttled to 5s, same as a stuck Ollama). If non-music ingestion ever
      matters, consider an un-gated thumbnail-only path.
- [ ] **Install a JS runtime for yt-dlp (hardening).** yt-dlp warns:
      *"No supported JavaScript runtime could be found … extraction without a JS runtime has
      been deprecated, and some formats may be missing."* It works today, but some videos may
      fail or serve degraded formats without one. Fix (no sudo, lands in `~/.deno`):
      `curl -fsSL https://deno.land/install.sh | sh`. Then re-test a download.
- [ ] **`.opus` vs. the current player.** Native-keep default produces `.opus` (best quality,
      smallest). The current cheap player advertises MP3/WMA/WAV/FLAC/APE — likely **no opus**.
      Options when it matters: flip `[download].transcode = "mp3"` in `config.toml` and
      reprocess (schema's `audio_format` already accounts for it), or rely on the planned
      Shokz-style upgrade. This is spec §2 behavior, just flagged concretely here.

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
