"""Load and validate config.toml into a typed Config (§7 of Cadence.md).

Read-only at runtime. tomllib is stdlib on Python 3.11+, so no third-party TOML dep.
Parsing is lenient where a section only matters to a later phase, but the Phase 1
sections (paths/download/server/worker) are required.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config.toml"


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
class BPM:
    default_band: tuple[int, int]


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
class Config:
    paths: Paths
    download: Download
    server: Server
    worker: Worker
    llm: LLM
    bpm: BPM
    device: Device
    loudness: Loudness
    art: Art
    trim: Trim


def from_dict(data: dict) -> Config:
    """Build a Config from a parsed-TOML dict, applying §7 defaults for later-phase keys."""
    paths = data["paths"]
    dl = data["download"]
    srv = data["server"]
    wrk = data["worker"]
    llm = data.get("llm", {})
    bpm = data.get("bpm", {})
    dev = data.get("device", {})
    loud = data.get("loudness", {})
    art = data.get("art", {})
    trim = data.get("trim", {})

    transcode = dl.get("transcode", "native")
    if transcode not in ("native", "mp3"):
        raise ValueError(f"[download].transcode must be 'native' or 'mp3', got {transcode!r}")

    band = bpm.get("default_band", [165, 175])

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
        bpm=BPM(default_band=(int(band[0]), int(band[1]))),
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
    )


def load_config(path: Path | str | None = None) -> Config:
    path = Path(path) if path else DEFAULT_CONFIG_PATH
    with open(path, "rb") as f:
        data = tomllib.load(f)
    return from_dict(data)
