"""Album art — fetch a cover image and embed it in the file (§8 P2, deferred follow-up).

Two seams, mirroring the rest of the pipeline:

- `fetch_art` is the *network* contact (mocked in the default gate). Source order honours
  §8: a real cover from MusicBrainz → Cover Art Archive **when tags are clean**, falling
  back to the **YouTube thumbnail** (which is always available, so "thumbnail always" holds
  even when MB has no match). Best-effort: every transport/shape error is swallowed to
  `None` so a transient failure just means "no art this pass, retry later" — never a crash.

- `embed_art` is the *local* work (run for real in the gate against the fixture). One
  container-agnostic entry point dispatches the cover into opus/m4a/mp3 the way each
  backend wants it (Vorbis `metadata_block_picture`, MP4 `covr`, ID3 `APIC`).

Art is embedded in-file, consistent with tag embedding (librarian.write_tags) — no sidecar.
"""

from __future__ import annotations

import base64
import logging
from collections.abc import Callable
from pathlib import Path

import httpx

from .config import Config
from .pipeline import PipelineError

log = logging.getLogger("cadence.art")

# (url, *, headers) -> raw bytes on HTTP 200, else None. Injected so the gate stays offline.
HttpGet = Callable[..., bytes | None]

_FRONT_COVER = 3  # ID3/FLAC picture type "front cover"


def fetch_art(
    youtube_id: str,
    artist: str | None,
    title: str | None,
    cfg: Config,
    *,
    http_get: HttpGet | None = None,
) -> bytes | None:
    """Best-effort cover image bytes: Cover Art Archive (if clean tags) → YouTube thumbnail."""
    get = http_get or _http_get

    if cfg.art.musicbrainz_enabled and artist and title:
        img = _fetch_cover_art_archive(artist, title, cfg, get)
        if img:
            return img

    return _fetch_youtube_thumbnail(youtube_id, get)


def _fetch_youtube_thumbnail(youtube_id: str, get: HttpGet) -> bytes | None:
    """The always-on fallback. maxres isn't generated for every video; hq always is."""
    for quality in ("maxresdefault", "hqdefault"):
        data = get(f"https://i.ytimg.com/vi/{youtube_id}/{quality}.jpg")
        if data:
            return data
    return None


def _fetch_cover_art_archive(artist: str, title: str, cfg: Config, get: HttpGet) -> bytes | None:
    """Resolve artist+title → a release MBID via MusicBrainz, then pull its front cover."""
    headers = {"User-Agent": cfg.art.user_agent, "Accept": "application/json"}
    query = f'artist:"{_mb_escape(artist)}" AND recording:"{_mb_escape(title)}"'
    url = "https://musicbrainz.org/ws/2/recording/"
    try:
        raw = get(url, headers=headers, params={"query": query, "fmt": "json", "limit": "5"})
        if not raw:
            return None
        import json

        recordings = json.loads(raw).get("recordings", [])
    except (ValueError, KeyError) as e:
        log.debug("MusicBrainz lookup failed for %s — %s: %s", artist, title, e)
        return None

    # Walk candidate releases newest-first-ish; CAA 404s for releases without art, so try a few.
    for rec in recordings:
        for release in rec.get("releases", []):
            mbid = release.get("id")
            if not mbid:
                continue
            data = get(f"https://coverartarchive.org/release/{mbid}/front-500")
            if data:
                return data
    return None


def _mb_escape(s: str) -> str:
    """Escape Lucene specials so a title with a colon/quote doesn't break the MB query."""
    out = []
    for ch in s:
        if ch in '+-&|!(){}[]^"~*?:\\/':
            out.append("\\")
        out.append(ch)
    return "".join(out)


def _http_get(url: str, *, headers: dict | None = None, params: dict | None = None) -> bytes | None:
    """Default network backend: a single GET, following redirects (CAA → archive.org)."""
    try:
        resp = httpx.get(url, headers=headers, params=params, timeout=30.0, follow_redirects=True)
        if resp.status_code == 200 and resp.content:
            return resp.content
        return None
    except httpx.HTTPError as e:
        log.debug("GET %s failed: %s", url, e)
        return None


# --- extraction (serve the embedded cover to the dashboard) ------------------


def extract_art(path) -> tuple[bytes, str] | None:
    """Return `(image_bytes, mime)` of the embedded front cover, or None if there is none.

    The inverse of `embed_art`, dispatched on container (opus/ogg, m4a/mp4, mp3). Best-effort:
    any mutagen/parse error is swallowed to None so the art endpoint just 404s rather than 500s.
    """
    path = Path(path)
    suffix = path.suffix.lower()
    try:
        if suffix in (".opus", ".ogg"):
            return _extract_ogg(path)
        if suffix in (".m4a", ".mp4", ".aac"):
            return _extract_mp4(path)
        if suffix == ".mp3":
            return _extract_mp3(path)
    except Exception as e:  # mutagen raises a zoo of backend-specific errors
        log.debug("art extraction failed for %s: %s", path, e)
    return None


def _extract_ogg(path: Path) -> tuple[bytes, str] | None:
    from mutagen.flac import Picture
    from mutagen.oggopus import OggOpus
    from mutagen.oggvorbis import OggVorbis

    audio = OggOpus(str(path)) if path.suffix.lower() == ".opus" else OggVorbis(str(path))
    encoded = audio.get("metadata_block_picture")
    if not encoded:
        return None
    pic = Picture(base64.b64decode(encoded[0]))
    return bytes(pic.data), (pic.mime or "image/jpeg")


def _extract_mp4(path: Path) -> tuple[bytes, str] | None:
    from mutagen.mp4 import MP4, MP4Cover

    audio = MP4(str(path))
    covers = (audio.tags or {}).get("covr")
    if not covers:
        return None
    cover = covers[0]
    mime = "image/png" if cover.imageformat == MP4Cover.FORMAT_PNG else "image/jpeg"
    return bytes(cover), mime


def _extract_mp3(path: Path) -> tuple[bytes, str] | None:
    from mutagen.id3 import ID3

    try:
        tags = ID3(str(path))
    except Exception:
        return None
    frames = tags.getall("APIC")
    if not frames:
        return None
    return bytes(frames[0].data), (frames[0].mime or "image/jpeg")


# --- embedding ---------------------------------------------------------------


def embed_art(path, image_bytes: bytes) -> None:
    """Embed `image_bytes` as the front cover, dispatching on container (opus/m4a/mp3).

    Idempotent: replaces any existing front cover on re-run. Raises PipelineError on an
    unsupported container or a mutagen failure so the worker can isolate the fault.
    """
    path = Path(path)
    suffix = path.suffix.lower()
    mime = _sniff_mime(image_bytes)
    try:
        if suffix in (".opus", ".ogg"):
            _embed_ogg(path, image_bytes, mime)
        elif suffix in (".m4a", ".mp4", ".aac"):
            _embed_mp4(path, image_bytes, mime)
        elif suffix == ".mp3":
            _embed_mp3(path, image_bytes, mime)
        else:
            raise PipelineError(f"cannot embed art into unsupported container {suffix!r}")
    except PipelineError:
        raise
    except Exception as e:  # mutagen raises a zoo of backend-specific errors
        raise PipelineError(f"art embedding failed for {path}: {e}") from e


def _sniff_mime(image_bytes: bytes) -> str:
    if image_bytes[:8].startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    return "image/jpeg"


def _embed_ogg(path: Path, image_bytes: bytes, mime: str) -> None:
    from mutagen.flac import Picture
    from mutagen.oggopus import OggOpus
    from mutagen.oggvorbis import OggVorbis

    pic = Picture()
    pic.type = _FRONT_COVER
    pic.mime = mime
    pic.data = image_bytes
    encoded = base64.b64encode(pic.write()).decode("ascii")

    audio = OggOpus(str(path)) if path.suffix.lower() == ".opus" else OggVorbis(str(path))
    audio["metadata_block_picture"] = [encoded]
    audio.save()


def _embed_mp4(path: Path, image_bytes: bytes, mime: str) -> None:
    from mutagen.mp4 import MP4, MP4Cover

    fmt = MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG
    audio = MP4(str(path))
    audio["covr"] = [MP4Cover(image_bytes, imageformat=fmt)]
    audio.save()


def _embed_mp3(path: Path, image_bytes: bytes, mime: str) -> None:
    from mutagen.id3 import APIC, ID3
    from mutagen.mp3 import MP3

    audio = MP3(str(path), ID3=ID3)
    if audio.tags is None:
        audio.add_tags()
    audio.tags.delall("APIC")
    audio.tags.add(APIC(encoding=3, mime=mime, type=_FRONT_COVER, desc="Cover", data=image_bytes))
    audio.save()
