# Cadence — Passdown notes

Operational handoff between build sessions. The frozen design lives in [Cadence.md](Cadence.md);
this file is the running log of "done / deferred / gotchas". Newest at top.

## State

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
