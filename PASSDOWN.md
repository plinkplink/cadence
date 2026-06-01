# Cadence — Passdown notes

Operational handoff between build sessions. The frozen design lives in [Cadence.md](Cadence.md);
this file is the running log of "done / deferred / gotchas". Newest at top.

## State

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

## Deferred — pick up later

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
