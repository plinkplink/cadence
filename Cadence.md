# Cadence — Project Context & Build Plan (v2)

> Working title; rename freely. This document is the single source of truth for a
> Claude Code lead session. Read it top to bottom before writing any code. The
> **data model (§6) is frozen** — treat it as the contract every feature depends on.
> Do not begin Phase 2 until Phase 1's verification gate passes.
>
> **Repo:** https://github.com/plinkplink/cadence.git

---

### Revision notes (v2 — decisions locked from build-agent review)

Schema-affecting (settled before any code):
- `youtube_id` is now **UNIQUE** — exact dedup at enqueue.
- Added `attempts` column — retry count for transient failures.
- **Library files are named `{youtube_id}.{ext}` on disk.** Pretty, FAT32-safe
  `Artist - Title.ext` names are produced only at sync time (Phase 4) from cleaned tags.
  The on-disk name is derived data; the FAT32 sanitizer lives where the constraint applies.

Spine behavior (settled):
- **Worker model:** API only enqueues; a single background worker thread drains the queue
  **serially**. Everything enqueues through `POST /enqueue` — one enqueue path, one processor.
- SQLite: WAL + busy_timeout + connection-per-thread at init.
- Gate test is **split**: deterministic mocked unit test (default suite) + opt-in real smoke test.

Promoted into conventions: DB backup (irreplaceable compute), retry-with-backoff, yt-dlp
update strategy, uv/pyproject env.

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
  Ollama must be bound to `0.0.0.0` (`OLLAMA_HOST=0.0.0.0:11434`); default is loopback-only.
  - **Do NOT build a gateway for Ollama.** The image-gen gateway exists to wrap ComfyUI's
    long-running job/poll/base64 flow. Ollama is already an OpenAI-compatible HTTP server,
    and tag cleanup is a fast synchronous single-POST — talk to it directly.
  - Auth: direct over the trusted LAN, no token, is fine for v1. Matching the image-gen
    bearer-token convention would require a thin auth proxy in front of Ollama — filed as
    a nice-to-have, not v1. Optional `gateway_token` left in config regardless.

- **Device (Phase 4):** the FAT32 player plugs into a Debian USB port within arm's reach.
  Native `udev` handles automount and fires the sync on device-add — clean, no
  cross-boundary hacks. See §8 Phase 4 (udev → systemd oneshot, not inline rsync).
- The helper is **CPU-light** (librosa BPM, ffmpeg loudnorm are CPU work); a modest
  always-on box handles it. The GPU stays on the workstation doing only inference.

## 4. Architecture

```
  ┌──────────── Windows workstation ─────────────┐
  │  YouTube tab (browser)                        │
  │   ViolentMonkey: injects "⬇ Cadence" button   │
  │   GM_xmlhttpRequest POST {url} ──────────────┐ │
  │                                              │ │
  │  WSL2: Ollama (OpenAI-compatible, 0.0.0.0)   │ │
  │   http://<wsl-ip>:11434/v1  ◄──────────────┐ │ │
  └────────────────────────────────────────────┼─┼─┘
                                                │ │  LAN (plain HTTP)
                  ┌─────────────────────────────┼─┼────────────────┐
                  │  Debian server (headless, always-on)           │
                  │   FastAPI helper  ◄──────────POST /enqueue──────┘
                  │    • single worker THREAD drains queue serially │
                  │    • tag cleanup calls Ollama ──────────────────┘
                  │    • GET / dashboard (Phase 4)                  │
                  │   yt-dlp ─► {youtube_id}.ext ─► ffmpeg/ffprobe ─► /library
                  │   SQLite (cadence.db, WAL)  ◄── single source of truth
                  └───────────────────────────┬─────────────────────┘
                                               │ udev on device-add → systemd oneshot (P4)
                                               ▼
                              FAT32 player (USB, 3 ft away) ◄─ size-capped rsync
                              (Artist - Title.ext names made HERE from cleaned tags)
```

## 5. Tech stack (decided — no open questions)

| Concern        | Choice                                                      |
|----------------|-------------------------------------------------------------|
| Language       | Python 3.11+                                                |
| Host           | Debian server (native), systemd service                     |
| Env / deps     | **uv + pyproject.toml, pinned versions**                    |
| Server         | FastAPI + uvicorn (bind 0.0.0.0, ufw-allowed port)          |
| Worker         | single background **thread**, serial queue drain            |
| Download       | `yt-dlp` (with `--download-archive` for monitoring)         |
| Audio DSP      | `ffmpeg` / `ffprobe` (loudnorm, silenceremove, transcode)   |
| BPM            | `librosa` (primary) or `aubio` (lighter) — lead picks       |
| Fingerprint    | Chromaprint/`pyacoustid` (optional, Phase 2 dedup)          |
| Library DB     | SQLite (`cadence.db`, WAL mode)                            |
| LLM            | OpenAI-compatible HTTP client → Ollama on WSL2 over LAN      |
| Browser side   | ViolentMonkey userscript                                    |
| Device sync    | `udev` rule → systemd oneshot → `rsync` (Phase 4)          |
| Config         | single `config.toml`                                        |

## 6. Data model — FROZEN SPINE

One row per track. Every field every planned feature will touch is present from day one
so no feature has to reshape the table. Nullable = "populated by a later phase."

```sql
CREATE TABLE tracks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    youtube_id      TEXT NOT NULL UNIQUE,     -- UNIQUE: exact dedup at enqueue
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
    filepath        TEXT,                     -- /library/{youtube_id}.{ext} (id-based!)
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
    attempts        INTEGER NOT NULL DEFAULT 0, -- retry count; worker backs off then errors
    error_msg       TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    FOREIGN KEY (playlist_id) REFERENCES playlists(id)
);
CREATE INDEX idx_tracks_status   ON tracks(status);
-- youtube_id already uniquely indexed by the UNIQUE constraint

CREATE TABLE playlists (              -- Phase 4 monitoring (user's OWN playlists only)
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    youtube_playlist_id TEXT NOT NULL UNIQUE,
    name                TEXT,
    enabled             INTEGER NOT NULL DEFAULT 1,
    last_checked_at     TEXT
);
```

The work queue is just `status='queued'` — no separate queue table for v1. Enqueue uses
`INSERT ... ON CONFLICT(youtube_id) DO NOTHING`; a repeat click returns the existing row's
status rather than creating a duplicate or a second download.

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

[worker]
max_attempts   = 3          # transient-failure retries before status='error'
backoff_base_s = 5          # exponential backoff between attempts

[llm]
base_url      = "http://192.168.50.142:11434/v1"  # Ollama on WSL2 over LAN — confirmed reachable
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

**Scaffolding:** clone the repo, `uv` env + `pyproject.toml` with pinned deps, `git`
hygiene. ffmpeg is a system binary (apt). yt-dlp is a pinned dependency, updated via the
package manager on a systemd timer (NOT standalone `yt-dlp -U` under a uv-managed env).

**DB init:** create the schema exactly as §6 and set `PRAGMA journal_mode=WAL` +
`PRAGMA busy_timeout=5000` once at init. Connection-per-thread (the worker thread and each
request handler get their own connection) — this is what keeps the two-accessor case from
throwing `database is locked`.

**Worker concurrency model (decide once, here):** FastAPI `POST /enqueue` only writes a
`queued` row (via the ON CONFLICT insert) and returns immediately. A **single background
worker thread**, started at app launch, drains the queue **serially** — GPU/network are
the bottleneck, so serial means zero contention to reason about. yt-dlp and ffmpeg are
blocking subprocesses run from that worker thread, **never on the event loop**. One
systemd unit (worker thread in-process). **Invariant:** everything enqueues through the
API — the Phase 4 monitor timer also calls `/enqueue`, never writes the DB directly — so
there is exactly one enqueue path and one processor.

**Download naming:** save as `/library/{youtube_id}.{ext}`. youtube_ids are
filesystem-safe, so the FAT32 sanitization problem never enters the spine; pretty names
are a Phase 4 sync-time concern.

**Browser side:** ViolentMonkey script injects a button into the YouTube player bar and
POSTs the current URL to `http://<debian-lan-ip>:PORT` via `GM_xmlhttpRequest`.

**Run** the helper as a systemd service so it survives reboots.

**Gate (split, so it never gets skipped for flakiness):**
- (a) *Default suite:* a deterministic unit test that **mocks the yt-dlp subprocess** with
  a fixture audio file + fake metadata and asserts the row reaches `status='ready'` with
  correct `duration_sec`, `audio_format`, `bitrate_kbps`, and an id-based `filepath`.
- (b) *Opt-in smoke test (excluded from default run):* click the real button from the
  Windows browser against one stable URL → a playable file lands in `/library` and the row
  goes `ready`. The genuine end-to-end check, on demand.

### Phase 2 — Processors (fan-out *eligible*; see §9 caveat)
Each takes a `ready` track and enriches fields:
- **Loudness normalization** (your #1): ffmpeg two-pass `loudnorm` to `[loudness].target_lufs`.
  Sets `loudness_lufs`, `loudness_done`. *Order-free.*
- **BPM detection** (my #1): librosa/aubio → `bpm`. *Order-free.*
- **LLM tag cleanup** (librarian): `raw_title` → `{artist,title,album?,year?}` via the
  Ollama LAN endpoint. **Enforce structured output** — use the endpoint's `response_format`
  JSON / JSON-schema, then validate and retry on parse/validation failure. Never regex the
  model's prose. Write ID3 + columns, set `tags_cleaned`. Local model = free.
- **Album art**: YouTube thumbnail always; MusicBrainz/Cover Art Archive *if* tags clean.
- **Dedup**: fuzzy match on cleaned `artist+title` (title-path easy) or `fingerprint`
  (Chromaprint, harder). (Exact youtube_id dedup already happens at enqueue, §6.)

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
  against `--download-archive`, enqueue the delta on a schedule (systemd timer) **via the
  API**, per the §8 Phase 1 invariant.
- **Device sync** (my #6): udev auto-detect is the primary path — the player is on a
  Debian USB port 3 ft away. **udev cannot run a long rsync inline** (it kills long `RUN=`
  processes), so the rule tags the device (`TAG+="systemd"`, `ENV{SYSTEMD_WANTS}=...`) to
  start a systemd **oneshot** service that does the work. The oneshot copies **only
  `status='ready'` tracks** (queried from the DB by `filepath` — never blind-rsync the
  library dir, which could grab a still-downloading file) to `[device].mount` respecting
  `size_cap_gb` (rotate oldest out when over cap) and **produces the FAT32-safe
  `Artist - Title.ext` filenames here**, from cleaned tags — this is the one place the
  FAT32 sanitizer belongs. Keep a dashboard "Sync now" button as a manual
  complement. Confirm the player mounts FAT32 and capture its stable automount path/label
  before wiring the rule.
**Gate:** Dashboard builds a tempo-banded playlist; plugging the device in triggers a sync
that lands sanitized-name files on the player under the size cap.

## 9. Feature → phase map & parallelization guidance

| Feature                                | Phase | Parallel-safe? |
|----------------------------------------|:-----:|:--------------:|
| Spine (schema/dl/queue/button/worker)  | 1     | No — sequential |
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
- **Single enqueue path / single processor:** all inserts of new tracks go through
  `POST /enqueue`; only the worker thread transitions status and writes derived fields.
- All state in SQLite; the DB is the source of truth, files on disk are derived.
- **SQLite access:** WAL + `busy_timeout`, connection-per-thread. Set the PRAGMAs at init.
- **DB backup:** the DB holds the irreplaceable compute (cleaned tags, BPM, LUFS, trim);
  audio is re-downloadable. Run `VACUUM INTO` (or `.backup`) on a systemd timer.
- Helper + monitor + sync run as **systemd units/timers** so they're truly always-on.
- **Filenames:** `{youtube_id}.{ext}` on disk; FAT32-sanitized `Artist - Title.ext` made
  only at sync time from cleaned tags.
- **Retry:** the worker retries transient yt-dlp/ffmpeg failures with exponential backoff,
  incrementing `attempts`; it sets `status='error'` only after `[worker].max_attempts`.
- Every pipeline step is idempotent and keyed off a `*_done` flag or `status` so reruns
  are safe and retrofits (e.g. native→mp3) just reprocess.
- Structured logging per track id; failures set `error_msg`, never crash the worker.
- yt-dlp/ffmpeg invoked as subprocesses from the worker thread; capture stderr into
  `error_msg` on failure.
- **LLM parsing:** enforced JSON (`response_format`/schema) + validate-and-retry, never regex.
- yt-dlp is pinned and updated via the package manager on a systemd timer.
- Tests assert each phase's gate before the next phase begins; the Phase 1 gate is split
  into a deterministic mocked unit test (default) and an opt-in real smoke test.