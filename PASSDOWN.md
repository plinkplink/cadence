# Cadence — Passdown notes

Operational handoff between build sessions. The frozen design lives in [Cadence.md](Cadence.md);
this file is the running log of "done / deferred / gotchas". Newest at top.

## State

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

## Gotchas learned this session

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
