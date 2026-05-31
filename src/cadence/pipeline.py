"""External-binary seam: yt-dlp download + ffprobe facts.

These two functions are the *only* contact with external processes in Phase 1, so the
default gate test can mock them cleanly (it mocks `download`, lets real `ffprobe` run on a
fixture). Both raise PipelineError on failure so the worker can apply retry/backoff and
capture stderr into `error_msg` — they never let a raw CalledProcessError escape.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .config import Config


class PipelineError(Exception):
    """Transient or terminal failure of an external step; message carries captured stderr."""


@dataclass
class DownloadResult:
    path: Path           # /library/{youtube_id}.{ext}
    raw_title: str       # original YouTube title (the "sewage")


@dataclass
class AudioFacts:
    duration_sec: float
    audio_format: str    # 'opus' | 'm4a' | 'mp3'
    audio_codec: str
    bitrate_kbps: int


# Map to the §6 audio_format vocabulary ('opus' | 'm4a' | 'mp3'). Codec is the true audio
# identity (a .webm/.ogg container can hold opus), so it's preferred; ext is the fallback.
_FORMAT_BY_CODEC = {"opus": "opus", "aac": "m4a", "mp3": "mp3", "mp4a": "m4a"}
_FORMAT_BY_EXT = {".opus": "opus", ".ogg": "opus", ".m4a": "m4a", ".mp3": "mp3", ".webm": "opus"}


def _run(cmd: list[str], *, timeout: int | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=True
        )
    except subprocess.CalledProcessError as e:
        raise PipelineError(f"{cmd[0]} failed (exit {e.returncode}): {e.stderr.strip()}") from e
    except FileNotFoundError as e:
        raise PipelineError(f"binary not found: {cmd[0]}") from e
    except subprocess.TimeoutExpired as e:
        raise PipelineError(f"{cmd[0]} timed out after {e.timeout}s") from e


def download(youtube_id: str, url: str, dest_dir: Path, cfg: Config) -> DownloadResult:
    """Download bestaudio for `url` to dest_dir/{youtube_id}.{ext} via yt-dlp.

    Output name is keyed on %(id)s so it's filesystem-safe; the pretty FAT32-safe
    `Artist - Title.ext` name is a Phase 4 sync-time concern.
    """
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    out_tmpl = str(dest_dir / "%(id)s.%(ext)s")

    # Extract audio into the native codec's own container: opus->.opus, aac->.m4a, via
    # FFmpegExtractAudio's stream copy (NOT a re-encode — never transcode up, §2). "mp3"
    # mode is the deliberate exception that re-encodes for universal compatibility.
    target_format = "mp3" if cfg.download.transcode == "mp3" else "best"
    cmd = [
        "yt-dlp",
        "-f", "bestaudio/best",
        "--extract-audio", "--audio-format", target_format,
        "-o", out_tmpl,
        "--no-progress",
        "--no-playlist",
        "--write-info-json",
        "--download-archive", str(cfg.download.yt_dlp_archive),
    ]
    if cfg.download.transcode == "mp3":
        cmd += ["--audio-quality", cfg.download.mp3_bitrate]
    cmd.append(url)

    _run(cmd, timeout=900)

    audio = _find_audio_file(dest_dir, youtube_id)
    raw_title = _read_title(dest_dir / f"{youtube_id}.info.json", fallback=youtube_id)
    return DownloadResult(path=audio, raw_title=raw_title)


def _find_audio_file(dest_dir: Path, youtube_id: str) -> Path:
    candidates = [p for p in dest_dir.glob(f"{youtube_id}.*") if p.suffix != ".json"]
    if not candidates:
        raise PipelineError(f"yt-dlp produced no audio file for {youtube_id} in {dest_dir}")
    # Prefer a recognised audio extension if several artefacts exist.
    candidates.sort(key=lambda p: (p.suffix not in _FORMAT_BY_EXT, p.name))
    return candidates[0]


def _read_title(info_json: Path, *, fallback: str) -> str:
    try:
        with open(info_json, "rb") as f:
            meta = json.load(f)
        title = meta.get("title")
        info_json.unlink(missing_ok=True)  # derived; don't litter the library
        return title or fallback
    except (OSError, json.JSONDecodeError):
        return fallback


def probe(path: Path) -> AudioFacts:
    """Read duration/format/codec/bitrate from a local audio file via ffprobe."""
    path = Path(path)
    cmd = [
        "ffprobe", "-v", "quiet", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    out = _run(cmd, timeout=60).stdout
    try:
        data = json.loads(out)
    except json.JSONDecodeError as e:
        raise PipelineError(f"ffprobe returned non-JSON for {path}") from e

    fmt = data.get("format", {})
    audio_stream = next(
        (s for s in data.get("streams", []) if s.get("codec_type") == "audio"), {}
    )

    duration = _to_float(fmt.get("duration") or audio_stream.get("duration"))
    if duration is None:
        raise PipelineError(f"ffprobe found no duration for {path}")

    bitrate_bps = _to_float(fmt.get("bit_rate") or audio_stream.get("bit_rate"))
    bitrate_kbps = int(bitrate_bps / 1000) if bitrate_bps else 0

    codec = (audio_stream.get("codec_name") or "").lower()
    audio_format = (
        _FORMAT_BY_CODEC.get(codec)
        or _FORMAT_BY_EXT.get(path.suffix.lower())
        or path.suffix.lstrip(".").lower()
    )

    return AudioFacts(
        duration_sec=duration,
        audio_format=audio_format,
        audio_codec=codec,
        bitrate_kbps=bitrate_kbps,
    )


def _to_float(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None
