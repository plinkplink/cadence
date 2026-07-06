"""External-binary seam: yt-dlp download + ffprobe facts.

These two functions are the *only* contact with external processes in Phase 1, so the
default gate test can mock them cleanly (it mocks `download`, lets real `ffprobe` run on a
fixture). Both raise PipelineError on failure so the worker can apply retry/backoff and
capture stderr into `error_msg` — they never let a raw CalledProcessError escape.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .config import Config

log = logging.getLogger("cadence.pipeline")


class PipelineError(Exception):
    """Transient or terminal failure of an external step; message carries captured stderr."""


@dataclass
class DownloadResult:
    path: Path                    # /library/{youtube_id}.{ext}
    raw_title: str                # original YouTube title (the "sewage")
    channel: str | None = None    # uploading channel/uploader — the librarian's artist hint
                                  # and the fallback artist when tag cleanup can't parse a name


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
    raw_title, channel = _read_info(dest_dir / f"{youtube_id}.info.json", fallback=youtube_id)
    return DownloadResult(path=audio, raw_title=raw_title, channel=channel)


def _find_audio_file(dest_dir: Path, youtube_id: str) -> Path:
    candidates = [p for p in dest_dir.glob(f"{youtube_id}.*") if p.suffix != ".json"]
    if not candidates:
        raise PipelineError(f"yt-dlp produced no audio file for {youtube_id} in {dest_dir}")
    # Prefer a recognised audio extension if several artefacts exist.
    candidates.sort(key=lambda p: (p.suffix not in _FORMAT_BY_EXT, p.name))
    return candidates[0]


def _read_info(info_json: Path, *, fallback: str) -> tuple[str, str | None]:
    """Read `(raw_title, channel)` from the yt-dlp info.json, then delete it.

    The channel/uploader is captured here because this is the only point it's available — the
    info.json is deleted right after (derived; don't litter the library), and the channel is
    needed much later at enrichment (librarian hint + fallback artist), so the worker persists
    it on the row. Returns `(fallback, None)` if the sidecar is missing/unreadable.
    """
    try:
        with open(info_json, "rb") as f:
            meta = json.load(f)
        title = meta.get("title") or fallback
        channel = _pick_channel(meta)
        info_json.unlink(missing_ok=True)
        return title, channel
    except (OSError, json.JSONDecodeError):
        return fallback, None


def _pick_channel(meta: dict) -> str | None:
    """Best channel/uploader name from yt-dlp metadata, with YouTube-Music noise stripped."""
    return _strip_topic(meta.get("channel") or meta.get("uploader"))


def _strip_topic(name: str | None) -> str | None:
    """Drop the ' - Topic' suffix YouTube auto-generates for its Music artist channels."""
    if not name:
        return None
    name = name.strip()
    if name.endswith(" - Topic"):
        name = name[: -len(" - Topic")].strip()
    return name or None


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


# --- Phase 2 enrichment: local DSP seam (loudness measure, BPM) ---------------
#
# Like download/probe, these are the only external-process / heavy-compute contact in
# enrichment, so the gate test runs the real binaries on the committed fixture. Both raise
# PipelineError on failure so the worker can isolate the fault and capture the message.


def measure_loudness(path: Path, cfg: Config) -> float:
    """Measure integrated loudness (LUFS) via ffmpeg's loudnorm analysis pass (§8 P2).

    We *measure* and store the value (`loudness_lufs`); the gain is baked into the device
    copy at Phase 4 export, keeping the library a pristine native-bitstream copy. The target
    only frames loudnorm's measurement; we return the measured `input_i` regardless of it.
    """
    path = Path(path)
    target = cfg.loudness.target_lufs
    cmd = [
        "ffmpeg", "-nostdin", "-hide_banner", "-i", str(path),
        "-af", f"loudnorm=I={target}:TP=-1.5:LRA=11:print_format=json",
        "-f", "null", "-",
    ]
    # loudnorm prints its JSON report to stderr; -f null discards the (unused) re-encode.
    stderr = _run(cmd, timeout=300).stderr
    measured = _parse_loudnorm_json(stderr)
    lufs = _to_float(measured.get("input_i"))
    if lufs is None:
        raise PipelineError(f"loudnorm reported no input_i for {path}")
    return lufs


def _parse_loudnorm_json(stderr: str) -> dict:
    """Extract the trailing JSON object loudnorm prints to stderr (after the log lines)."""
    match = re.search(r"\{[^{}]*\}", stderr, re.DOTALL)
    if not match:
        raise PipelineError("could not find loudnorm JSON in ffmpeg output")
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError as e:
        raise PipelineError("loudnorm JSON was malformed") from e


def detect_bpm(path: Path) -> float:
    """Estimate tempo (BPM) with librosa (§5 primary).

    Decode to a temp mono 22.05kHz WAV via ffmpeg first — this guarantees reliable opus
    decode and sidesteps librosa/soundfile/audioread backend quirks; the static ffmpeg is
    already the project's decode workhorse.
    """
    import librosa
    from librosa.feature.rhythm import tempo as estimate_tempo

    path = Path(path)
    tmp = Path(tempfile.mkstemp(suffix=".wav", prefix="cadence-bpm-")[1])
    try:
        _run([
            "ffmpeg", "-nostdin", "-hide_banner", "-y", "-loglevel", "error",
            "-i", str(path), "-ac", "1", "-ar", "22050", str(tmp),
        ], timeout=300)
        try:
            import numpy as np

            y, sr = librosa.load(str(tmp), sr=None, mono=True)
            # The global-tempo estimator (not beat_track) is the robust path for the single
            # BPM number we store — beat_track collapses to 0 on signals it can't phase-lock.
            tempo = estimate_tempo(y=y, sr=sr)
            bpm = float(np.atleast_1d(tempo)[0])
        except Exception as e:  # librosa surfaces a zoo of numeric/IO errors
            raise PipelineError(f"librosa BPM detection failed for {path}: {e}") from e
    finally:
        tmp.unlink(missing_ok=True)

    if not bpm or bpm <= 0:
        raise PipelineError(f"librosa returned no usable BPM for {path}")
    return bpm


# --- Roadmap #8: acoustic taste vector (compact librosa content features) -------
#
# A small, fixed-length timbre/harmony/rhythm descriptor per track, extracted from the SAME
# ffmpeg→WAV→librosa path `detect_bpm` uses (respect the import-discipline gotcha: librosa is
# imported *inside* the function, never at module load). It's the raw material for the nearest-
# centroid `acoustic_term` in `discover.score_candidate` — the content signal for the crate-digger
# candidates whose crowd metadata is empty (`lastfm_tags=[]`, unrated artist), where every other
# term is ~0. ZERO new packages: librosa is already the BPM dep; deliberately NOT CLAP/PANNs/OpenL3
# (large torch deps that violate the CPU-light ethos — noted as an upgrade path, not taken).
#
# **Composition** (`_FEATURE_DIM` = 33 floats, order is load-bearing — the scorer standardizes by
# position, so it must never be reshaped for an existing DB):
#   * MFCC means            — 13 (timbre / spectral envelope: "what it sounds like")
#   * spectral-contrast means — 7 (peak-to-valley energy per octave band: bright vs. muddy)
#   * chroma means          — 12 (pitch-class energy: harmonic/tonal colour, key-agnostic)
#   * global tempo          —  1 (rhythm; same estimator as detect_bpm)
#
# **Loudness normalization across YouTube rips.** Rips vary wildly in level, and MFCC[0] is the
# log-energy term — a loud rip and a quiet one of the *same* track would otherwise land far apart.
# We divide the waveform by its RMS before extraction, so the descriptor is level-invariant at
# source. (A second, orthogonal guard lives in the scorer: per-dimension standardization across the
# rated set, so no feature *family* — e.g. the large-magnitude MFCCs — swamps the cosine.)
_FEATURE_SR = 22050        # analysis sample rate (matches the BPM decode)
_N_MFCC = 13               # MFCC coefficients kept (means over time)
_FEATURE_DIM = 33          # 13 MFCC + 7 spectral-contrast + 12 chroma + 1 tempo (order fixed)


def extract_audio_features(path: Path) -> list[float]:
    """Extract the compact acoustic taste vector (`_FEATURE_DIM` floats) for one track.

    Decodes to a temp mono 22.05kHz WAV via ffmpeg first — same rationale as `detect_bpm`
    (reliable opus decode, dodges the librosa backend zoo). librosa/numpy are imported *inside*
    the function (the project's import discipline — heavy libs never load at import time). The
    waveform is RMS-normalized before extraction so the vector is loudness-invariant across rips
    (see the module note). Raises PipelineError on any decode/DSP failure or a non-finite result,
    so the worker's best-effort pass can isolate it and retry — exactly like `detect_bpm`.
    """
    import librosa
    import numpy as np
    from librosa.feature.rhythm import tempo as estimate_tempo

    path = Path(path)
    tmp = Path(tempfile.mkstemp(suffix=".wav", prefix="cadence-feat-")[1])
    try:
        _run([
            "ffmpeg", "-nostdin", "-hide_banner", "-y", "-loglevel", "error",
            "-i", str(path), "-ac", "1", "-ar", str(_FEATURE_SR), str(tmp),
        ], timeout=300)
        try:
            y, sr = librosa.load(str(tmp), sr=None, mono=True)
            # Loudness normalization: scale to unit RMS so level differences between YouTube rips
            # of the same track don't move the descriptor (MFCC[0] is the loudness-sensitive term).
            rms = float(np.sqrt(np.mean(np.square(y)))) if y.size else 0.0
            if rms > 0.0:
                y = y / rms
            mfcc = librosa.feature.mfcc(y=y, sr=sr, n_mfcc=_N_MFCC).mean(axis=1)
            contrast = librosa.feature.spectral_contrast(y=y, sr=sr).mean(axis=1)
            chroma = librosa.feature.chroma_stft(y=y, sr=sr).mean(axis=1)
            tempo = float(np.atleast_1d(estimate_tempo(y=y, sr=sr))[0])
            vec = [*mfcc.tolist(), *contrast.tolist(), *chroma.tolist(), tempo]
        except Exception as e:  # librosa surfaces a zoo of numeric/IO errors
            raise PipelineError(f"librosa feature extraction failed for {path}: {e}") from e
    finally:
        tmp.unlink(missing_ok=True)

    if len(vec) != _FEATURE_DIM or any(not _finite(x) for x in vec):
        raise PipelineError(f"acoustic features malformed for {path} (len={len(vec)})")
    return [round(float(x), 6) for x in vec]


def _finite(x: float) -> bool:
    """True iff x is a real finite number (guards against NaN/inf leaking into the stored vector)."""
    try:
        return x == x and x not in (float("inf"), float("-inf"))
    except (TypeError, ValueError):
        return False


# --- R3 audition loop: drop detection (where the preview should start) ----------
#
# A librosa RMS-envelope pass that finds the first sustained energy jump — "the drop" — so the
# audition preview opens there instead of at 0:00 (the buildup the user wants to skip). Like
# detect_bpm it decodes via ffmpeg first, then runs librosa, and raises PipelineError when the
# signal has no clear drop (the worker then falls back to a cheap positional heuristic).

_DROP_SUSTAIN_S = 3.0      # energy must hold this long after the jump to count as the drop
_DROP_FRAC = 0.55          # "high energy" = this fraction of the track's peak RMS
_DROP_FLOOR_FRAC = 0.5     # within the sustain window energy may dip to this × the threshold…
_DROP_SUSTAIN_COVERAGE = 0.8  # …but must stay above that floor for this fraction of the window


def detect_drop(path: Path) -> float:
    """Seconds into the track where sustained high energy first begins — the preview start.

    Finds the first RMS frame that clears `_DROP_FRAC` of the track's peak *and* stays energetic
    (above `_DROP_FLOOR_FRAC` of the threshold for `_DROP_SUSTAIN_COVERAGE` of the next
    `_DROP_SUSTAIN_S`). That sustain requirement is what lets it skip a brief blip in a quiet intro
    and land on the real drop. A track that's loud from the first bar yields ~0.0 (preview from the
    start, correct); one with a buildup yields the point the beat kicks in. Raises PipelineError if
    the clip is too short or has no usable energy, so the worker applies its
    `max(trim_start, 0.25*duration)` fallback."""
    import librosa

    path = Path(path)
    tmp = Path(tempfile.mkstemp(suffix=".wav", prefix="cadence-drop-")[1])
    try:
        _run([
            "ffmpeg", "-nostdin", "-hide_banner", "-y", "-loglevel", "error",
            "-i", str(path), "-ac", "1", "-ar", "22050", str(tmp),
        ], timeout=300)
        try:
            import numpy as np

            y, sr = librosa.load(str(tmp), sr=None, mono=True)
            hop = 512
            rms = librosa.feature.rms(y=y, hop_length=hop)[0]
        except Exception as e:  # librosa surfaces a zoo of numeric/IO errors
            raise PipelineError(f"librosa RMS failed for {path}: {e}") from e
    finally:
        tmp.unlink(missing_ok=True)

    peak = float(rms.max()) if rms.size else 0.0
    if peak <= 0.0:
        raise PipelineError(f"no usable energy for drop detection in {path}")

    threshold = _DROP_FRAC * peak
    sustain_frames = max(1, int(_DROP_SUSTAIN_S * sr / hop))
    if rms.size < sustain_frames:
        raise PipelineError(f"clip too short for drop detection: {path}")

    # Rolling fraction of frames that stay above the floor over the next sustain window.
    floor_ok = (rms >= _DROP_FLOOR_FRAC * threshold).astype(float)
    coverage = np.convolve(floor_ok, np.ones(sustain_frames), mode="valid") / sustain_frames
    above = rms[: coverage.size] >= threshold
    hits = np.nonzero(above & (coverage >= _DROP_SUSTAIN_COVERAGE))[0]
    if hits.size == 0:
        raise PipelineError(f"no sustained energy jump found in {path}")
    return float(librosa.frames_to_time(int(hits[0]), sr=sr, hop_length=hop))


# --- Phase 3 editing & ingestion: silence-trim detection + playlist expand -----
#
# Both are external-process seams like download/probe so the gate can run the real binaries
# on synthesized fixtures (silence detection) or mock the subprocess (playlist expand).


_SILENCE_START_RE = re.compile(r"silence_start:\s*(-?[\d.]+)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*(-?[\d.]+)")
_EDGE_EPS_S = 0.25  # tolerance for "touches the start/end of the file"


def detect_silence_trim(path: Path, duration_sec: float, cfg: Config) -> tuple[float, float]:
    """Detect leading/trailing silence and return `(trim_start_sec, trim_end_sec)` bounds.

    Measure-only, mirroring loudness (the §8 P2 locked decision): we store the trim *points*
    and the actual cut is baked into the device copy at Phase 4 export, keeping the library a
    pristine native bitstream. We therefore use ffmpeg `silencedetect` — which only *reports*
    silence intervals on stderr — rather than `silenceremove`, which would rewrite the audio.

    Always returns concrete bounds: `trim_start_sec` is 0.0 with no leading silence and
    `trim_end_sec` is `duration_sec` with no trailing silence, so `[start, end]` is always a
    valid play window (a silence-free track yields `[0.0, duration]`, an effective no-op).
    """
    path = Path(path)
    cmd = [
        "ffmpeg", "-nostdin", "-hide_banner", "-i", str(path),
        "-af", f"silencedetect=noise={cfg.trim.silence_threshold_db}dB:d={cfg.trim.min_silence_sec}",
        "-f", "null", "-",
    ]
    # silencedetect logs its intervals to stderr; -f null discards the (unused) re-encode.
    stderr = _run(cmd, timeout=300).stderr
    intervals = _parse_silence_intervals(stderr)

    trim_start = 0.0
    trim_end = duration_sec
    for start, end in intervals:
        # Leading silence: an interval that begins at (or just after) the file start.
        if start <= _EDGE_EPS_S and end is not None:
            trim_start = max(trim_start, end)
        # Trailing silence: an interval that runs to (near) the end of the file. ffmpeg emits
        # a paired silence_end at EOF, but treat a dangling start as trailing too.
        if end is None or end >= duration_sec - _EDGE_EPS_S:
            trim_end = min(trim_end, start)

    # Guard against an all-silence clip or any inverted window: fall back to the full file.
    if trim_end <= trim_start:
        return 0.0, duration_sec
    return trim_start, trim_end


def _parse_silence_intervals(stderr: str) -> list[tuple[float, float | None]]:
    """Pair silencedetect's `silence_start`/`silence_end` log lines into intervals."""
    intervals: list[tuple[float, float | None]] = []
    pending_start: float | None = None
    for line in stderr.splitlines():
        m = _SILENCE_START_RE.search(line)
        if m:
            pending_start = float(m.group(1))
            continue
        m = _SILENCE_END_RE.search(line)
        if m and pending_start is not None:
            intervals.append((pending_start, float(m.group(1))))
            pending_start = None
    if pending_start is not None:  # silence ran to EOF without a paired end
        intervals.append((pending_start, None))
    return intervals


def expand_playlist(url: str, cfg: Config) -> list[str]:
    """Expand a playlist URL into its video watch-URLs WITHOUT downloading anything.

    `--flat-playlist` reads only the playlist's entry list (no per-video network fetch), so
    this stays fast even for large playlists. Each id is rendered as a canonical watch URL so
    the existing single-enqueue path (`extract_youtube_id`) handles it unchanged — playlist
    ingestion is just the Phase 1 spine looped over N urls (§8 P3, §11 single enqueue path).
    """
    cmd = [
        "yt-dlp", "--flat-playlist", "--no-warnings",
        "--print", "%(id)s",
        url,
    ]
    out = _run(cmd, timeout=300).stdout
    ids = [line.strip() for line in out.splitlines() if line.strip()]
    return [f"https://www.youtube.com/watch?v={vid}" for vid in ids]


def resolve_youtube_id(query: str, cfg: Config, *, run=_run) -> str | None:
    """Resolve a free-text `"artist title"` query to a YouTube video id via yt-dlp search (R3).

    `ytsearchN:` returns the top N results as a flat playlist; `--print %(id)s` lists their ids
    without downloading (metadata-only, like `expand_playlist`). Returns the first id, or None when
    the search finds nothing or the subprocess fails — discovery resolves many candidates and one
    dud must not sink the batch, so a failure is swallowed to None rather than raised. The injected
    `run` seam keeps the default test suite offline.
    """
    query = (query or "").strip()
    if not query:
        return None
    n = max(1, cfg.discovery.ytsearch_count)
    cmd = [
        "yt-dlp", f"ytsearch{n}:{query}", "--flat-playlist", "--no-warnings",
        "--print", "%(id)s",
    ]
    try:
        out = run(cmd, timeout=120).stdout
    except PipelineError as e:
        log.debug("ytsearch resolve failed for %r: %s", query, e)
        return None
    ids = [line.strip() for line in out.splitlines() if line.strip()]
    return ids[0] if ids else None


# --- Phase 4 device export: the one place measure-only work gets APPLIED --------
#
# Loudness (P2) and trim (P3) were deliberately *measured and stored*, never written to
# the pristine native library copy. This seam is where they finally bake into the device
# copy: ffmpeg cuts to the trim window and normalizes loudness, re-encoding to the device
# format ("mp3" for the cheap FAT32 player). Library file is untouched; this writes a fresh
# derived copy. Like the other seams it raises PipelineError so the caller can isolate it.


def export_for_device(
    src: Path,
    dest: Path,
    cfg: Config,
    *,
    trim_start_sec: float | None = None,
    trim_end_sec: float | None = None,
) -> None:
    """Bake one library track into a device-ready file at `dest`.

    Applies, in order: the trim window `[trim_start_sec, trim_end_sec]` (skipped when either
    bound is None, e.g. a track that never reached enrichment) and a single-pass `loudnorm`
    to `[loudness].target_lufs`. We re-normalize to target here rather than apply the stored
    `loudness_lufs` as a flat gain — loudnorm's one pass measures and limits internally, so it
    can't clip on a boost; `loudness_lufs` stays the value the dashboard displays. Output is
    re-encoded to `[device].format` (mp3 via libmp3lame at `[download].mp3_bitrate`), carrying
    the file's embedded tags forward so the player can show `Artist — Title`.
    """
    src, dest = Path(src), Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)

    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-y", "-loglevel", "error", "-i", str(src)]
    # Trim as *output* options (after -i) so -to is an absolute timestamp on the input
    # timeline — unambiguous and frame-accurate, which is fine since we re-encode anyway.
    if trim_start_sec is not None and trim_end_sec is not None:
        cmd += ["-ss", f"{trim_start_sec}", "-to", f"{trim_end_sec}"]
    cmd += ["-map", "0:a:0", "-map_metadata", "0"]
    cmd += ["-af", f"loudnorm=I={cfg.loudness.target_lufs}:TP=-1.5:LRA=11"]

    # v1 forces mp3 — the cheap player advertises MP3 but likely not opus (§2). `[device].format`
    # is the seam for a future opus-capable device (would stream-copy a trim-only export).
    cmd += ["-codec:a", "libmp3lame", "-b:a", cfg.download.mp3_bitrate, "-id3v2_version", "3"]
    cmd.append(str(dest))
    _run(cmd, timeout=600)
