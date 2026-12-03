# Cadence

[![CI](https://github.com/plinkplink/cadence/actions/workflows/ci.yml/badge.svg)](https://github.com/plinkplink/cadence/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A self-hosted music pipeline for running. One click in the browser queues a track; a home
server downloads it, cleans its tags with a local LLM, measures tempo and loudness, and syncs a
normalized copy to an offline player. A recommender then finds new music from your ratings, and
every change to its scoring has to beat an offline back-test before it ships.

![Audition queue: discovered tracks ranked by predicted match, each with its source and score](docs/img/audition.jpg)

## What it does

- **Ingest.** A userscript adds a button to the YouTube player. It posts the URL to the server,
  which downloads the native audio stream with `yt-dlp`. Whole playlists work too, and playlists
  you own can be monitored for additions.
- **Enrich.** While idle, a single worker measures loudness (LUFS) and tempo (BPM), detects
  leading and trailing silence, asks a local LLM to turn a messy video title into artist and
  title, fetches cover art, pulls crowd tags from Last.fm, and catches duplicate uploads of the
  same recording.
- **Curate.** A dashboard on the LAN shows the library, builds playlists by tempo band
  ("40 minutes at 165–175 BPM"), and lets you rate, trim and retag tracks.
- **Discover.** Liked tracks seed candidates from Last.fm and ListenBrainz. Candidates are
  downloaded into an audition queue, scored against a taste profile learned from your ratings,
  and ranked.
- **Sync.** Plugging the player in triggers an export: loudness-normalized, trimmed, re-encoded
  to MP3, with FAT32-safe filenames. A phone gets the same export over Wi-Fi through Syncthing.

## Architecture

```mermaid
flowchart LR
    B["Browser userscript"] -->|POST /enqueue| API["FastAPI"]
    API --> DB[("SQLite, WAL")]
    DB --> W["Worker thread (serial)"]
    W -->|"yt-dlp, ffprobe"| LIB["Library: native audio files"]
    W -->|idle tier| ENR["Enrich: LUFS, BPM, trim, LLM tags, art, dedup, crowd tags, acoustic features"]
    ENR --> DB
    DB --> DASH["Dashboard"]
    DASH -->|ratings| TASTE["Taste profile"]
    TASTE --> DISC["Discovery: Last.fm, ListenBrainz"]
    DISC -->|"enqueue as audition"| API
    LIB --> EXP["Export: loudnorm, trim, MP3"]
    EXP --> DEV["USB player (udev) and phone (Syncthing)"]
```

About 7,200 lines of Python and 1,900 of dashboard JavaScript, HTML and CSS, with no frontend
build step. The design decisions that hold it together:

- **One way in, one writer.** Everything that adds a track goes through `enqueue()`, including
  the playlist monitor and the recommender. Only the worker thread changes a track's status.
  With one serial worker there is no queue contention to reason about; the network and the GPU
  are the bottleneck anyway.
- **The database is the truth; files are derived.** SQLite in WAL mode with one connection per
  thread. New columns arrive through an additive migration that runs at startup.
- **Measure now, apply at export.** Loudness and trim points are stored, never baked into the
  library. The device export is the one place they are applied, so changing the loudness target
  is a re-export, not a re-download.
- **"Finished but empty" is not "failed".** Every enrichment step has a done flag, and each one
  distinguishes a terminal empty result from a transient error. Getting that wrong let a single
  un-enrichable track starve the whole queue, twice.
- **The LLM is never load-bearing.** Its output is requested as JSON, validated with Pydantic and
  retried. If the model is down or cannot produce valid output, a deterministic fallback takes
  over, so the pipeline and the recommender keep working without it.
- **External calls are injected.** Downloading, the LLM, Last.fm and audio export are passed in
  as functions, which is how the default test suite runs offline in seconds while still
  exercising real `ffmpeg` and `librosa` on a fixture.

The full design, including the frozen schema, is in [docs/Cadence.md](docs/Cadence.md).

## The recommender, and how it is measured

A candidate's score is a sum of signed terms:

```
score = tag weights + artist weight          (the taste profile, with a 180-day rating half-life)
      + acoustic similarity                  (nearest centroid over librosa features)
      + tempo fit                            (does it land in a tempo band you actually run to)
      + novelty                              (liked tags the library under-represents)
```

Two more terms exist at weight zero: artist-graph affinity, which was rejected (below), and
preview play/skip behaviour, which is waiting on data.

Ratings from a single listener are a small dataset, so intuition about what "should" help is
unreliable. [`eval.py`](src/cadence/eval.py) is the gate. It scores every rated track with the
production scorer under leave-one-out: the held-out track is removed from the taste profile and
from the scoring context first, so a rating can never leak into the profile that grades it. The
result is a ranking AUC, the probability that a liked track outscores a disliked one. The
harness is deterministic and needs no network.

Controlled sweeps on a copy of the live database, 270 rated tracks (68 liked, 202 disliked):

| Change | AUC | Outcome |
|---|---|---|
| Baseline: tags, artist, tempo fit, novelty | 0.6182 | |
| Reason chips ("too poppy", "great highs") as signed tag weights | 0.6192 | Shipped |
| Artist-graph affinity from Last.fm similar-artist lists | 0.6135, down from 0.6192 | **Rejected** |
| Chip vocabulary v2 | 0.6283 | Shipped |
| Acoustic similarity at weight 0.5 | 0.6392 | Shipped |

The rejection is the most useful result. Graph affinity looked like an obvious win and would
have shipped on intuition. The first test failed, the likely cause was thin coverage of disliked
artists, so the coverage was built (66% to 92% of rated artists) and the test rerun. It was
still worse. The code stays in, at weight zero and behind a self-gate, for a retest at higher
rating volume.

Two things the numbers do not flatter:

- **The effect is modest.** On the live system in October 2026 the AUC was 0.65 over 425 rated
  tracks. That is useful for ordering a queue, not a strong classifier.
- **Tag-poor tracks are still close to a coin flip.** The acoustic term was added for tracks
  with few crowd tags, and lifted that subset from 0.58 to 0.60 in the controlled sweep
  (56 tracks). On live data the subset sits at 0.50 (75 tracks). That is the open problem.

Offline AUC is a proxy, so real outcomes are logged too. Every audition verdict goes to an
append-only ledger with the score it had at the time. Over 192 verdicts, 12% of auditions were
kept, and the keep rate rises with score: 2% in the lowest third, 13% in the middle and 28% in
the top third (47 scored auditions each).

![Settings: the learned taste profile beside the discovery keep rate by source and score](docs/img/settings.jpg)

## Quick start

Needs Linux, Python 3.11+, [uv](https://docs.astral.sh/uv/), and `ffmpeg` with `ffprobe` on
`PATH`.

```bash
git clone https://github.com/plinkplink/cadence.git && cd cadence
uv sync
cp config.example.toml config.toml     # set the three paths at the top
uv run cadence                         # serves the API and dashboard on :8765
curl localhost:8765/health             # {"status":"ok"}
```

Then install [userscript/cadence.user.js](userscript/cadence.user.js) in Violentmonkey and
point its `HELPER` constant at the server.

Everything beyond download is optional and switched on in `config.toml`:

| For | You need |
|---|---|
| Tag cleanup and the prose taste profile | An OpenAI-compatible LLM endpoint, such as Ollama. Without it tracks still download and keep their raw titles. |
| Crowd tags and discovery | A Last.fm API key in `.env` as `LASTFM_API_KEY`. ListenBrainz needs no key. |
| Acoustic duplicate detection | `fpcalc` (Chromaprint) on `PATH`. |
| Running as a service, device sync, phone sync | The systemd units in [deploy/](deploy/README.md). |

Day-to-day commands are in [docs/CHEATSHEET.md](docs/CHEATSHEET.md).

## Security

**The API has no authentication.** It is meant for a trusted home LAN. Anyone who can reach the
port can queue downloads, delete tracks and start a device sync. Keep it behind your firewall,
never forward the port, and set `[server].host = "127.0.0.1"` if only one machine needs it.
Optional token auth is on the backlog.

Secrets live in a gitignored `.env`; `config.toml` is gitignored too.

## Tests

```bash
uv run pytest             # 372 tests, about 15 seconds, no network
uv run pytest -m smoke    # opt-in: real download, real LLM
uvx ruff check src tests
```

The default suite mocks downloads, the LLM and the web APIs. `ffprobe`, the `ffmpeg` export,
BPM detection and tag embedding run for real against a 1.5-second fixture. CI runs it on Python
3.11 and 3.13.

## How this was built

Cadence is a personal project built with [Claude Code](https://claude.com/claude-code) writing
most of the code, which is visible in the commit trailers. What made that work was process, not
prompting:

- **Spec first.** [docs/Cadence.md](docs/Cadence.md) froze the data model and the phase order
  before any code existed. Each phase had a verification gate, and the next phase did not start
  until that gate's tests passed.
- **Small, reviewable changes.** Every change landed as its own branch and pull request, more
  than fifty of them, each merged by hand.
- **Written handoffs.** [docs/PASSDOWN.md](docs/PASSDOWN.md) carries state between sessions:
  current status, the invariants that must not be broken, and what was deliberately deferred.
  It is working notes, left in as an honest record.
- **Measure before tuning.** The back-test harness was the first item on the recommender
  roadmap, and it overruled a plausible idea.

## Legal

Cadence is a personal tool for making offline copies of music for your own listening. Whether
that is permitted depends on the content, where you live and the terms of the service you
download from. That is your responsibility. Cadence hosts and distributes nothing.

Released under the [MIT License](LICENSE).
