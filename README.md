# Cadence

Self-hosted pipeline that turns YouTube / YouTube Music tracks into a clean, tagged,
loudness-normalized **offline** audio library for a small FAT32 running player.

See [Cadence.md](Cadence.md) for the full design (the frozen spec). This README covers
running the **Phase 1 spine**: enqueue → download → probe → `ready`.

## Status

**Phase 1 (spine) — complete and gated green.** API enqueue path, single serial worker
thread, the frozen §6 SQLite schema, ViolentMonkey button, and systemd units. Phases 2–4
(loudness/BPM/LLM tags/art/dedup, editing, dashboard/playlist-monitor/device-sync) are not
yet built; the schema already reserves every column they need.

## Setup (Debian server)

```bash
# toolchain
curl -LsSf https://astral.sh/uv/install.sh | sh      # uv
sudo apt-get install -y ffmpeg                        # ffmpeg + ffprobe (system binary)

# project env (pinned, locked)
uv sync

# config
cp config.example.toml config.toml                    # then edit paths/host for your box
```

## Run

```bash
uv run cadence                  # FastAPI helper on [server].host:[server].port (default :8765)
curl localhost:8765/health      # -> {"status":"ok"}
```

`ufw allow 8765/tcp` for LAN access, then install the userscript
([userscript/cadence.user.js](userscript/cadence.user.js)) in ViolentMonkey and set its
`HELPER` constant to `http://<this-box-lan-ip>:8765/enqueue`. The "⬇ Cadence" button on the
YouTube player POSTs the current URL; the worker downloads it to
`{library_dir}/{youtube_id}.{ext}`.

Run as a service so it survives reboots — units in [deploy/](deploy/):

```bash
sudo cp deploy/cadence.service deploy/cadence-ytdlp-update.* /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now cadence cadence-ytdlp-update.timer
```

## Tests (Phase 1 gate)

```bash
uv run pytest            # gate (a): deterministic, mocks yt-dlp, real ffprobe — runs by default
uv run pytest -m smoke   # gate (b): opt-in real end-to-end download (needs network)
```

## Key conventions (from the spec)

- **One enqueue path / one processor:** everything inserts via `POST /enqueue`; only the
  worker thread transitions status and writes derived fields.
- **DB is the source of truth;** files on disk are derived. SQLite WAL + busy_timeout,
  connection-per-thread.
- **Files on disk are `{youtube_id}.{ext}`;** pretty FAT32-safe `Artist - Title.ext` names
  are made only at sync time (Phase 4).
- **yt-dlp is a pinned dependency,** updated via `uv` on a systemd timer (never `yt-dlp -U`).
