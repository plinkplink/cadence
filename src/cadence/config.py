"""Load and validate config.toml into a typed Config (§7 of Cadence.md).

Read-only at runtime. tomllib is stdlib on Python 3.11+, so no third-party TOML dep.
Parsing is lenient where a section only matters to a later phase, but the Phase 1
sections (paths/download/server/worker) are required.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = _PROJECT_ROOT / "config.toml"
DEFAULT_ENV_PATH = _PROJECT_ROOT / ".env"


@lru_cache(maxsize=None)
def _dotenv(path: Path) -> dict[str, str]:
    """Parse a `.env` (`KEY=VALUE` lines) into a dict — secrets we keep out of config.toml.

    Hand-rolled (no python-dotenv dep, same minimal-deps ethos as the rest of the spine):
    blank lines and `#` comments are skipped, the first `=` splits key from value, and
    surrounding quotes/whitespace are stripped. A missing file is simply an empty dict.
    """
    out: dict[str, str] = {}
    try:
        text = path.read_text()
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        out[key.strip()] = value.strip().strip('"').strip("'")
    return out


def _secret(name: str, env_path: Path = DEFAULT_ENV_PATH) -> str:
    """Resolve a secret: real environment first, then the `.env` file. '' when unset."""
    return os.environ.get(name) or _dotenv(env_path).get(name, "")


@dataclass(frozen=True)
class Paths:
    library_dir: Path
    db_path: Path


@dataclass(frozen=True)
class Download:
    transcode: str          # "native" | "mp3"
    mp3_bitrate: str
    yt_dlp_archive: Path


@dataclass(frozen=True)
class Server:
    host: str
    port: int


@dataclass(frozen=True)
class Worker:
    max_attempts: int
    backoff_base_s: float


@dataclass(frozen=True)
class LLM:
    base_url: str
    model: str
    gateway_token: str


@dataclass(frozen=True)
class LastFM:
    """Last.fm read API (R2 characterization → crowd `lastfm_tags`).

    `api_key` is a secret resolved from `.env` (`LASTFM_API_KEY`), never config.toml. The pass is
    effective only when `enabled` *and* a key is present — an empty key cleanly disables it (the
    worker skips the processor rather than logging a failure every idle pass).
    """
    api_key: str
    enabled: bool
    base_url: str
    num_tags: int           # top-N crowd tags to keep per track
    num_similar: int        # top-N similar artists per seed (R3 candidate expansion)
    num_top_tracks: int     # top-N tracks per similar artist to audition (R3)
    num_tag_tracks: int     # top-N tracks per liked tag to audition (R3 follow-up tag source)

    @property
    def active(self) -> bool:
        return self.enabled and bool(self.api_key)


@dataclass(frozen=True)
class ListenBrainz:
    """ListenBrainz read API (post-R4 CC0 candidate source — LB Radio).

    ListenBrainz reads are **unkeyed**, so — unlike `[lastfm]` — there is no secret and `active`
    gates purely on `enabled` (the same `enabled`-flag mechanism, minus the api-key half). It's a
    different graph than Last.fm (MetaBrainz listen data, CC0), reached through the LB Radio
    playlist generator, which turns a plain artist/tag prompt into taste-relevant recordings.
    Off by default: it's a new outbound network source, so an existing install only starts hitting
    it once the user opts in (mirrors `[discovery].enabled` defaulting off).
    """
    enabled: bool
    base_url: str            # LB API root; the LB Radio path is appended to it
    radio_mode: str          # LB Radio breadth: "easy" | "medium" | "hard"
    num_radio_tracks: int    # top-N recordings to keep per LB Radio prompt

    @property
    def active(self) -> bool:
        return self.enabled


@dataclass(frozen=True)
class Discovery:
    """R3 audition loop: turn liked tracks into new candidates to audition (Last.fm-only in v1).

    Effective only when `enabled` *and* Last.fm is reachable (`cfg.lastfm.active`) — every candidate
    source is Last.fm-backed (similar-artists + the R3-follow-up tag source), so a keyless install
    can't discover anything. `auto_refill` gates the worker-idle low-water trigger; the manual
    "Refill" button works regardless of it.
    """
    enabled: bool
    auto_refill: bool           # worker refills when idle and unrated auditions < low_water_mark
    low_water_mark: int         # refill threshold (unrated audition count)
    refill_batch: int           # max candidates enqueued per refill (bounds a run, across all sources)
    ytsearch_count: int         # yt-dlp ytsearchN fan when resolving a candidate to a video
    cache_ttl_days: int         # freshness window for the similar-artist cache
    disliked_seed_batch: int    # max 👎-artist similar-lists fetched per idle cycle (0 disables the pass)
    cooldown_sec: float         # min seconds between worker auto-refills (dry-run backstop)
    blocklist: tuple[str, ...]  # artist names to never audition (the mainstream guard seed)
    tag_seeding: bool           # enable the tag source (top tracks of liked sub-genre tags)
    num_tag_seeds: int          # how many top liked tags to expand per refill
    tag_blocklist: tuple[str, ...]  # tags to never browse (the mainstream guard, tag analogue)
    profile_refresh_every_n: int    # rebuild the R4a taste profile after this many new ratings
    taste_halflife_days: float      # recency half-life for rating weight in the taste profile (0 = no decay)
    chip_weight: float              # roadmap #7 multiplier on reason-chip polarity signal (0 = disable chips)
    # R4b candidate ranking (additive; all defaulted). The score is
    #   Σ tag_weight(candidate tags) + artist_weight(artist) + harmonic-fit + novelty,
    # so the two bonuses below are weights on top of the (already-[-1,1]) taste terms.
    harmonic_bonus: float       # weight of the BPM harmonic-fit term (fits a dominant tempo band)
    novelty_bonus: float        # weight of the novelty term (rewards liked-but-rare tags)
    graph_bonus: float          # weight of the Last.fm graph-affinity term (roadmap #4; 0 disables)
    graph_min_disliked_seeds: int  # self-gate: graph term stays 0 until this many 👎 seeds are cached
    acoustic_bonus: float       # weight of the nearest-centroid acoustic term (roadmap #8; 0 disables)
    score_floor: float          # drop a candidate before download if its provisional score is below this
    # Roadmap #6 implicit preview telemetry. `implicit_bonus` weights the separable, capped play/skip
    # term in `score_candidate` (0 = OFF, the opt-in default — single-user implicit signal is noisy
    # and must never swamp an explicit rating). `implicit_dwell_sec` is the play-through threshold: a
    # preview reaching it counts as a full listen, shorter is an early skip (also the metrics split).
    implicit_bonus: float
    implicit_dwell_sec: float


@dataclass(frozen=True)
class Monitor:
    """Phase-4 playlist monitoring: periodically diff each *enabled* YouTube playlist against the
    download-archive and enqueue the delta through the single enqueue path (§11 / §8 P4).

    `enabled` gates the worker idle-pass entirely (off by default — the user opts in per install).
    `interval_sec` is the per-playlist cooldown: the worker won't re-expand a playlist until this
    has elapsed since its `last_checked_at` (the persistent stamp), the backstop against hammering
    yt-dlp/Last.fm — mirrors the R3 audition auto-refill `cooldown_sec`.
    """
    enabled: bool
    interval_sec: float


@dataclass(frozen=True)
class BandPreset:
    name: str           # label shown in the builder dropdown
    bpm_min: int
    bpm_max: int
    harmonic: bool      # whether the preset opts into harmonic-multiple matching by default


@dataclass(frozen=True)
class BPM:
    default_band: tuple[int, int]
    presets: tuple[BandPreset, ...]   # Part A1 stride→BPM zones offered in the builder


# Part A1 harmonic stride→BPM zones (the search space). The native running band matches exactly;
# the harmonic zones lean on ×0.5/×1.5/×2 matching to pull in halftime/techno tempos (and recover
# octave-mis-tagged tracks). Used when config.toml omits `[bpm].presets`.
_DEFAULT_PRESETS: tuple["BandPreset", ...] = (
    BandPreset("DnB / footwork — 170–190 (native)", 170, 190, False),
    BandPreset("Halftime / trap — 85–95 (÷2)", 85, 95, True),
    BandPreset("Industrial techno / EBM — 113–127 (Gesaffelstein)", 113, 127, True),
    BandPreset("Techno / hard dance — 128–143", 128, 143, True),
)


@dataclass(frozen=True)
class Device:
    mount: str          # legacy: desktop-automounter path. Unused on the headless server
                        # (Phase 4 mounts by label itself), kept so old configs still load.
    size_cap_gb: float
    label: str          # FAT32 volume label. The udev rule matches ID_FS_LABEL on this and
                        # the sync oneshot mounts /dev/disk/by-label/<label> itself.
    mount_point: str    # where the oneshot mounts the device (it is the automounter).
    format: str         # device-copy codec; "mp3" for the cheap player (library stays native).


@dataclass(frozen=True)
class Phone:
    """WLAN phone sync: bake the device copy into a local staging dir that Syncthing mirrors.

    Same export as the RUNPLAYER (mp3, loudness + trim baked, FAT32-safe names) — the phone
    just gets its own size cap. Off unless `[phone].enabled`.
    """
    enabled: bool = False
    staging_dir: Path = Path("var/phone")  # the Syncthing send-only folder root
    size_cap_gb: float = 60


@dataclass(frozen=True)
class Loudness:
    target_lufs: float


@dataclass(frozen=True)
class Art:
    musicbrainz_enabled: bool   # query MusicBrainz/Cover Art Archive when tags are clean
    user_agent: str             # MB requires an identifying UA (their API policy)


@dataclass(frozen=True)
class Trim:
    silence_threshold_db: float  # level below this (dBFS) counts as silence (Phase 3)
    min_silence_sec: float       # shortest silence run worth trimming


@dataclass(frozen=True)
class Dedup:
    """Content-dedup escalation knobs (§8 P2 deferred). Tier 1 (exact normalized tag key) is
    unconditional and has no threshold. The two tiers below are conservative because a false
    positive silently pulls a track off the device (an auto-demote) or nags the user (a review
    flag). Both thresholds default HIGH."""
    fuzzy_enabled: bool          # rapidfuzz near-match layer (pure-python; always available)
    fuzzy_threshold: float       # rapidfuzz WRatio [0..100] over the "artist title" key; ≥ ⇒ flag
    acoustic_enabled: bool       # Chromaprint layer (only bites when the `fpcalc` binary is present)
    acoustic_threshold: float    # bit-match [0..1] of the two prints; ≥ ⇒ auto-demote (audio proof)
    acoustic_length_sec: int     # seconds of audio fpcalc analyses (bounds print size & runtime)


@dataclass(frozen=True)
class Config:
    paths: Paths
    download: Download
    server: Server
    worker: Worker
    llm: LLM
    lastfm: LastFM
    listenbrainz: ListenBrainz
    discovery: Discovery
    monitor: Monitor
    bpm: BPM
    device: Device
    loudness: Loudness
    art: Art
    trim: Trim
    dedup: Dedup
    phone: Phone = Phone()


def from_dict(data: dict) -> Config:
    """Build a Config from a parsed-TOML dict, applying §7 defaults for later-phase keys."""
    paths = data["paths"]
    dl = data["download"]
    srv = data["server"]
    wrk = data["worker"]
    llm = data.get("llm", {})
    lastfm = data.get("lastfm", {})
    lb = data.get("listenbrainz", {})
    disc = data.get("discovery", {})
    mon = data.get("monitor", {})
    bpm = data.get("bpm", {})
    dev = data.get("device", {})
    loud = data.get("loudness", {})
    art = data.get("art", {})
    trim = data.get("trim", {})
    dedup = data.get("dedup", {})
    ph = data.get("phone", {})

    transcode = dl.get("transcode", "native")
    if transcode not in ("native", "mp3"):
        raise ValueError(f"[download].transcode must be 'native' or 'mp3', got {transcode!r}")

    band = bpm.get("default_band", [165, 175])
    raw_presets = bpm.get("presets")
    presets = (
        tuple(
            BandPreset(
                name=str(p["name"]),
                bpm_min=int(p["min"]),
                bpm_max=int(p["max"]),
                harmonic=bool(p.get("harmonic", False)),
            )
            for p in raw_presets
        )
        if raw_presets
        else _DEFAULT_PRESETS
    )

    return Config(
        paths=Paths(
            library_dir=Path(paths["library_dir"]),
            db_path=Path(paths["db_path"]),
        ),
        download=Download(
            transcode=transcode,
            mp3_bitrate=dl.get("mp3_bitrate", "256k"),
            yt_dlp_archive=Path(dl["yt_dlp_archive"]),
        ),
        server=Server(host=srv.get("host", "0.0.0.0"), port=int(srv.get("port", 8765))),
        worker=Worker(
            max_attempts=int(wrk.get("max_attempts", 3)),
            backoff_base_s=float(wrk.get("backoff_base_s", 5)),
        ),
        llm=LLM(
            base_url=llm.get("base_url", ""),
            model=llm.get("model", ""),
            gateway_token=llm.get("gateway_token", ""),
        ),
        lastfm=LastFM(
            # An explicit config.toml `api_key` wins even when empty (so a test/CI config can
            # force the pass off and stay isolated from a real `.env`); otherwise the .env secret.
            api_key=lastfm["api_key"] if "api_key" in lastfm else _secret("LASTFM_API_KEY"),
            enabled=bool(lastfm.get("enabled", True)),
            base_url=lastfm.get("base_url", "https://ws.audioscrobbler.com/2.0/"),
            num_tags=int(lastfm.get("num_tags", 8)),
            num_similar=int(lastfm.get("num_similar", 12)),
            num_top_tracks=int(lastfm.get("num_top_tracks", 2)),
            num_tag_tracks=int(lastfm.get("num_tag_tracks", 3)),
        ),
        listenbrainz=ListenBrainz(
            enabled=bool(lb.get("enabled", False)),
            base_url=lb.get("base_url", "https://api.listenbrainz.org/1/"),
            radio_mode=str(lb.get("radio_mode", "medium")),
            num_radio_tracks=int(lb.get("num_radio_tracks", 3)),
        ),
        discovery=Discovery(
            enabled=bool(disc.get("enabled", False)),
            auto_refill=bool(disc.get("auto_refill", True)),
            low_water_mark=int(disc.get("low_water_mark", 12)),
            refill_batch=int(disc.get("refill_batch", 15)),
            ytsearch_count=int(disc.get("ytsearch_count", 3)),
            cache_ttl_days=int(disc.get("cache_ttl_days", 7)),
            disliked_seed_batch=int(disc.get("disliked_seed_batch", 5)),
            cooldown_sec=float(disc.get("cooldown_sec", 1800)),
            blocklist=tuple(str(a).strip() for a in disc.get("blocklist", []) if str(a).strip()),
            tag_seeding=bool(disc.get("tag_seeding", True)),
            num_tag_seeds=int(disc.get("num_tag_seeds", 6)),
            tag_blocklist=tuple(
                str(t).strip().lower() for t in disc.get("tag_blocklist", []) if str(t).strip()
            ),
            profile_refresh_every_n=int(disc.get("profile_refresh_every_n", 10)),
            taste_halflife_days=float(disc.get("taste_halflife_days", 180)),
            chip_weight=float(disc.get("chip_weight", 1.0)),
            harmonic_bonus=float(disc.get("harmonic_bonus", 1.0)),
            novelty_bonus=float(disc.get("novelty_bonus", 0.5)),
            graph_bonus=float(disc.get("graph_bonus", 0.0)),
            graph_min_disliked_seeds=int(disc.get("graph_min_disliked_seeds", 10)),
            acoustic_bonus=float(disc.get("acoustic_bonus", 0.5)),
            score_floor=float(disc.get("score_floor", 0.0)),
            implicit_bonus=float(disc.get("implicit_bonus", 0.0)),
            implicit_dwell_sec=float(disc.get("implicit_dwell_sec", 20.0)),
        ),
        monitor=Monitor(
            enabled=bool(mon.get("enabled", False)),
            interval_sec=float(mon.get("interval_sec", 21600)),  # 6 h between playlist checks
        ),
        bpm=BPM(default_band=(int(band[0]), int(band[1])), presets=presets),
        device=Device(
            mount=dev.get("mount", ""),
            size_cap_gb=float(dev.get("size_cap_gb", 60)),
            label=dev.get("label", "RUNPLAYER"),
            mount_point=dev.get("mount_point", "/mnt/runplayer"),
            format=dev.get("format", "mp3"),
        ),
        loudness=Loudness(target_lufs=float(loud.get("target_lufs", -16))),
        art=Art(
            musicbrainz_enabled=bool(art.get("musicbrainz_enabled", True)),
            user_agent=art.get(
                "user_agent",
                "Cadence/0.1 ( https://github.com/plinkplink/cadence )",
            ),
        ),
        trim=Trim(
            silence_threshold_db=float(trim.get("silence_threshold_db", -50)),
            min_silence_sec=float(trim.get("min_silence_sec", 0.5)),
        ),
        dedup=Dedup(
            fuzzy_enabled=bool(dedup.get("fuzzy_enabled", True)),
            fuzzy_threshold=float(dedup.get("fuzzy_threshold", 92.0)),
            acoustic_enabled=bool(dedup.get("acoustic_enabled", True)),
            acoustic_threshold=float(dedup.get("acoustic_threshold", 0.90)),
            acoustic_length_sec=int(dedup.get("acoustic_length_sec", 120)),
        ),
        phone=Phone(
            enabled=bool(ph.get("enabled", False)),
            # Default next to the library (var/phone), so it's gitignored state like the rest.
            staging_dir=Path(ph.get("staging_dir", Path(paths["library_dir"]).parent / "phone")),
            size_cap_gb=float(ph.get("size_cap_gb", 60)),
        ),
    )


def load_config(path: Path | str | None = None) -> Config:
    path = Path(path) if path else DEFAULT_CONFIG_PATH
    with open(path, "rb") as f:
        data = tomllib.load(f)
    return from_dict(data)
