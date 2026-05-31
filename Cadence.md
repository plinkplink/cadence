# Cadence — Project Context & Build Plan

> Working title; rename freely. This document is the single source of truth for a
> Claude Code lead session. Read it top to bottom before writing any code. The
> **data model (§6) is frozen** — treat it as the contract every feature depends on.
> Do not begin Phase 2 until Phase 1's verification gate passes.

---

## 1. Purpose

A self-hosted pipeline that turns YouTube (and YouTube Music) tracks into a clean,
tagged, loudness-normalized local audio library optimized for **running playback on a
small offline device**. Convenience lives in the browser; the heavy lifting runs in a
local helper service. Nothing leaves the network except the YouTube fetch that would
happen anyway.

## 2. Use case & guiding decisions

- Primary need: music for running, on a tiny offline player (currently a cheap 64 GB
  Bluetooth player claiming MP3/WMA/WAV/FLAC/APE; a Shokz-style storage-in-headphones
  device is the likely upgrade — both mount as **FAT32 USB mass storage**, which is what
  Phase 4 sync targets).
- **Source is lossy.** YouTube serves Opus (~128–160 kbps) or AAC; there is no lossless
  master to recover. Therefore: **never transcode *up*.** Default is native-keep.
- **Transcode default: `native`** (keep Opus/M4A — best quality, smallest files).
  Config flag switches to `mp3` (~256k) for universal compatibility. Retrofit is a flag
  flip + reprocess; the schema's `audio_format` column already accounts for it.
- The LLM is a **librarian, not a recommender.** It cleans tags and (later) helps build
  playlists from music already owned. No "recommend similar" feature — explicitly cut.

## 3. Environment & constraints (target topology)

Three roles across two physical boxes plus the browser:

- **Helper — runs on the headless Debian server (native Linux).** This is the home for
  the whole pipeline: FastAPI, yt-dlp, ffmpeg, SQLite, the library, and device sync. It's
  always-on (alongside the existing bots / task-app), which is what the Phase 4 playlist
  monitor wants, and it's off the reboot-prone Windows box. Bind the server to `0.0.0.0`
  and open the port in `ufw`; Debian is a first-class LAN host, so no NAT games.
- **Browser — Windows workstation.** The ViolentMonkey button POSTs the current URL to
  the helper at `http://<debian-lan-ip>:PORT` — a **cross-box** call from an HTTPS page to
  a plain-HTTP LAN host. This works because `GM_xmlhttpRequest` is a privileged userscript
  API that bypasses both CORS and the page's mixed-content policy. (This is why the design
  uses `GM_xmlhttpRequest` and not `fetch` — it's load-bearing, not cosmetic.)
- **Inference — Ollama in WSL2 on the workstation (RTX 5090).** Reached over the LAN at
  `http://<wsl-host-lan-ip>:11434/v1` (OpenAI-compatible). WSL2→LAN exposure is **already
  solved on this network** — the same mechanism fronts the existing image-gen gateway on
  port 8190 (mirrored networking or `netsh portproxy`); just extend it to cover 11434.
  - **Do NOT build a gateway for Ollama.** The image-gen gateway exists to wrap ComfyUI's
    long-running job/poll/base64 flow. Ollama is already an OpenAI-compatible HTTP server,
    and tag cleanup is a fast synchronous single-POST — talk to it directly.
  - Auth: direct over the trusted LAN, no token, is fine for v1. Matching the image-gen
    bearer-token convention would require a thin auth proxy in front of Ollama — filed as
    a nice-to-have, not v1. Optional `gateway_token` left in config regardless.

- **Device (Phase 4):** the FAT32 player plugs into a Debian USB port within arm's reach.
  Native `udev` handles automount and can fire the sync on device-add — clean, no
  cross-boundary hacks. See §8 Phase 4.
- The helper is **CPU-light** (librosa BPM, ffmpeg loudnorm are CPU work); a modest
  always-on box handles it. The GPU stays on the workstation doing only inference.

## 4. Architecture

```
  ┌──────────── Windows workstation ─────────────┐
  │  YouTube tab (browser)                        │
  │   ViolentMonkey: injects "⬇ Cadence" button   │
  │   GM_xmlhttpRequest POST {url} ──────────────┐ │
  │                                              │ │
  │  WSL2: Ollama (OpenAI-compatible)            │ │
  │   http://<wsl-ip>:11434/v1  ◄──────────────┐ │ │
  └────────────────────────────────────────────┼─┼─┘
                                                │ │  LAN (plain HTTP)
                  ┌─────────────────────────────┼─┼────────────────┐
                  │  Debian server (headless, always-on)           │
                  │   FastAPI helper  ◄──────────POST /enqueue──────┘
                  │    • worker drains queue (status machine)       │
                  │    • tag cleanup calls Ollama ──────────────────┘
                  │    • GET / dashboard (Phase 4)                  │
                  │   yt-dlp ─► native audio ─► ffmpeg/ffprobe ─► /library
                  │   SQLite (cadence.db)  ◄── single source of truth
                  └───────────────────────────┬─────────────────────┘
                                               │ udev on device-add (Phase 4)
                                               ▼
                              FAT32 player (USB, 3 ft away) ◄─ size-capped rsync
```

## 5. Tech stack (decided — no open questions)

| Concern        | Choice                                                      |
|----------------|-------------------------------------------------------------|
| Language       | Python 3.11+                                                |
| Host           | Debian server (native), systemd service                     |
| Server         | FastAPI + uvicorn (bind 0.0.0.0, ufw-allowed port)          |
| Download       | `yt-dlp` (with `--download-archive` for monitoring)         |
| Audio DSP      | `ffmpeg` / `ffprobe` (loudnorm, silenceremove, transcode)   |
| BPM            | `librosa` (primary) or `aubio` (lighter) — lead picks       |
| Fingerprint    | Chromaprint/`pyacoustid` (optional, Phase 2 dedup)          |
| Library DB     | SQLite (`cadence.db`)                                       |
| LLM            | OpenAI-compatible HTTP client → Ollama on WSL2 over LAN      |
| Browser side   | ViolentMonkey userscript                                    |
| Device sync    | `udev` rule + `rsync` (Phase 4)                             |
| Config         | single `config.toml`                                        |

## 6. Data model — FROZEN SPINE

One row per track. Every field every planned feature will touch is present from day one
so no feature has to reshape the table. Nullable = "populated by a later phase."

```sql
CREATE TABLE tracks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    youtube_id      TEXT NOT NULL,            -- video id; dedup + archive correlation
    source_url      TEXT NOT NULL,
    raw_title       TEXT NOT NULL,            -- original YouTube title (the "sewage")
    -- librarian-cleaned metadata (Phase 2, nullable until then)
    artist          TEXT,
    title           TEXT,
    album           TEXT,
    year            INTEGER,
    tags_cleaned    INTEGER NOT NULL DEFAULT 0,  -- bool: LLM has processed
    -- audio facts
    duration_sec    REAL,
    filepath        TEXT,                     -- absolute path in /library
    audio_format    TEXT,                     -- 'opus' | 'm4a' | 'mp3'
    audio_codec     TEXT,
    bitrate_kbps    INTEGER,
    -- enrichment (Phase 2/3, nullable)
    bpm             REAL,
    loudness_lufs   REAL,                      -- measured integrated loudness
    loudness_done   INTEGER NOT NULL DEFAULT 0,
    art_done        INTEGER NOT NULL DEFAULT 0,
    fingerprint     TEXT,                      -- Chromaprint, optional
    -- editing (Phase 3, nullable = no trim)
    trim_start_sec  REAL,
    trim_end_sec    REAL,
    -- provenance
    playlist_id     INTEGER,                   -- FK playlists.id, null if ad-hoc
    -- lifecycle
    status          TEXT NOT NULL DEFAULT 'queued',
                    -- queued|downloading|downloaded|processing|ready|error
    error_msg       TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    FOREIGN KEY (playlist_id) REFERENCES playlists(id)
);
CREATE INDEX idx_tracks_status   ON tracks(status);
CREATE INDEX idx_tracks_youtube  ON tracks(youtube_id);

CREATE TABLE playlists (              -- Phase 4 monitoring (user's OWN playlists only)
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    youtube_playlist_id TEXT NOT NULL UNIQUE,
    name                TEXT,
    enabled             INTEGER NOT NULL DEFAULT 1,
    last_checked_at     TEXT
);
```

The work queue is just `status='queued'` — no separate queue table for v1.

## 7. Config (`config.toml` — example)

```toml
[paths]
library_dir = "/home/<user>/cadence/library"
db_path     = "/home/<user>/cadence/cadence.db"

[download]
transcode      = "native"   # "native" | "mp3"
mp3_bitrate    = "256k"
yt_dlp_archive = "/home/<user>/cadence/archive.txt"

[server]
host = "0.0.0.0"            # Debian LAN host; ufw-allow this port
port = 8765

[llm]
base_url      = "http://192.168.50.142:11434/v1"  # Ollama on WSL2, over LAN (set real IP)
model         = "qwen2.5:7b"
gateway_token = ""          # optional; only if you front Ollama with an auth proxy

[bpm]
default_band = [165, 175]  # running cadence target

[device]
mount       = "/media/<user>/<label>"  # udev automount path of the FAT32 player
size_cap_gb = 60                        # leave headroom under 64

[loudness]
target_lufs = -16          # single-device default; -14 if mixing w/ streaming sources
```

## 8. Build phases & verification gates

> **Sequence is mandatory through the gates.** Parallelism is permitted only where §9
> marks it and only after Phase 1's gate is green.

### Phase 1 — Spine (sequential; this is the whole game)
Build: SQLite schema exactly as §6 · yt-dlp wrapper (URL → native audio + ffprobe-filled
row) · config loader · FastAPI `POST /enqueue` + background worker draining `queued` ·
ViolentMonkey script that injects a button into the YouTube player bar and POSTs the
current URL to `http://<debian-lan-ip>:PORT`. Use `GM_xmlhttpRequest` (not `fetch`) — it's
what permits the HTTPS-page → HTTP-LAN-host cross-origin call. Run the helper as a systemd
service so it survives reboots.
**Gate:** Click the button on one video (from the Windows browser) → a playable file
exists in `/library` **and** a `tracks` row reaches `status='ready'` with correct
`duration_sec`, `audio_format`, `bitrate_kbps`, `filepath`. Thin, ugly, end-to-end true.
Write a test that asserts this.

### Phase 2 — Processors (fan-out *eligible*; see §9 caveat)
Each takes a `ready` track and enriches fields:
- **Loudness normalization** (your #1): ffmpeg two-pass `loudnorm` to `[loudness].target_lufs`.
  Sets `loudness_lufs`, `loudness_done`. *Order-free.*
- **BPM detection** (my #1): librosa/aubio → `bpm`. *Order-free.*
- **LLM tag cleanup** (librarian): `raw_title` → `{artist,title,album?,year?}` via the
  Ollama LAN endpoint, write ID3 + columns, set `tags_cleaned`. Local model = free.
- **Album art**: YouTube thumbnail always; MusicBrainz/Cover Art Archive *if* tags clean.
- **Dedup**: fuzzy match on cleaned `artist+title` (title-path easy) or `fingerprint`
  (Chromaprint, harder).

**Mini-DAG caveat:** album-art-from-MusicBrainz and dedup both depend on **clean tags**,
so they run *after* tag cleanup. Only loudness and BPM are truly independent. This is the
exact dependency that makes premature fan-out dangerous — respect it.
**Gate:** A track carries valid `bpm`, `loudness_lufs`, populated artist/title, embedded
art; dedup catches a deliberately re-ingested duplicate.

### Phase 3 — Editing & ingestion
- **Auto-silence-trim** (your #2a): ffmpeg `silenceremove` → set `trim_start/end_sec`.
  Easy, standalone.
- **Manual trim** (your #2b): set in/out points. **Couples forward** — needs the dashboard
  UI, so the *data* (trim columns) lands here, the *UI* in Phase 4.
- **Playlist ingestion** (your #3): loop the Phase 1 spine over N URLs from a playlist
  expand. Mostly free once the spine exists.
**Gate:** Trim points persist and are honored on export; a full playlist URL enqueues all
its tracks.

### Phase 4 — Glue (sequential; depends on all above)
- **Dashboard**: FastAPI-served web UI (reachable from any LAN browser). Queue status;
  library table surfacing BPM/LUFS/duration/format; BPM-band playlist builder ("40 min in
  165–175"); manual-trim UI; LLM librarian system-prompt editor.
- **Playlist monitoring** (my #5, *own playlists only*): diff each enabled playlist
  against `--download-archive`, enqueue the delta on a schedule (systemd timer). This is
  the feature the always-on Debian host exists for.
- **Device sync** (my #6): **udev auto-detect is the primary path** now — the player is on
  a Debian USB port 3 ft away, so a `udev` rule on device-add triggers a sync script that
  rsyncs `/library` to `[device].mount`, respecting `size_cap_gb` (rotate oldest out when
  over cap). Keep a dashboard "Sync now" button as a manual complement. Confirm the player
  mounts FAT32 and capture its stable automount path/label before wiring the rule.
**Gate:** Dashboard builds a tempo-banded playlist; plugging the device in triggers a sync
that lands it on the player under the size cap.

## 9. Feature → phase map & parallelization guidance

| Feature                                | Phase | Parallel-safe? |
|----------------------------------------|:-----:|:--------------:|
| Spine (schema/dl/queue/button)         | 1     | No — sequential |
| Loudness normalization (user #1)       | 2     | Yes            |
| BPM detection (mine #1)                 | 2     | Yes            |
| LLM tag cleanup / librarian (mine #2)   | 2     | Yes, but feeds art+dedup |
| Album art (mine #3)                     | 2     | After tag cleanup |
| Dedup (mine #4)                         | 2     | After tag cleanup |
| Auto-silence-trim (user #2a)            | 3     | Yes            |
| Manual trim data (user #2b)             | 3     | UI deferred to P4 |
| Playlist ingestion (user #3)            | 3     | Yes            |
| Dashboard (mine #7)                     | 4     | No — integrates all |
| Playlist monitoring (mine #5)           | 4     | Yes            |
| Device udev sync (mine #6)              | 4     | Yes            |

**Guidance for the lead session:** this project is *broad, not deep* — one small spine
with many small features hanging off shared state. Subagents are for isolated depth; here
they risk each inventing a different shape for the same row. So: **own the spine in a
single session, freeze the schema, and only fan out within Phase 2/3 for the
parallel-safe rows above** — and even then, run the tag-cleanup-dependent features
(art, dedup) only after tag cleanup lands. A green verification gate between phases is the
real mechanism that keeps this tractable, more than any agent topology.

## 10. Backlog (explicitly deferred — do not build in v1)
- Time-stretch tracks to target cadence (rubberband, pitch-preserved). Seductive, fragile.
- Gapless / crossfade sequencing (mostly the device's job; cheap players ignore it).
- Energy-curve auto-sequencing (warmup→peak→cooldown). Fuzzy ML dressed as a feature.
- Bearer-token auth proxy in front of Ollama (LAN-trust direct is fine for v1).

## 11. Conventions
- All state in SQLite; the DB is the source of truth, files on disk are derived.
- Helper runs as a **systemd service** (+ systemd timer for monitoring) so it's truly
  always-on across reboots.
- Every pipeline step is idempotent and keyed off a `*_done` flag or `status` so reruns
  are safe and retrofits (e.g. native→mp3) just reprocess.
- Structured logging per track id; failures set `status='error'` + `error_msg`, never crash
  the worker.
- yt-dlp and ffmpeg invoked as subprocesses; capture stderr into `error_msg` on failure.
- Tests assert each phase's gate before the next phase begins.