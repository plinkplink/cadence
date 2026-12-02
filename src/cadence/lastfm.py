"""Last.fm read API — crowd tags + the R3 candidate-source calls.

Read-only enrichment and discovery:

- `top_tags` (R2): given a cleaned artist name, fetch Last.fm's top crowd tags
  (`artist.getTopTags`) to populate `lastfm_tags`.
- `similar_artists` / `top_tracks` (R3): expand a *liked* artist into similar artists
  (`artist.getSimilar`) and pull each one's signature tracks (`artist.getTopTracks`) — the raw
  material the audition loop resolves to YouTube and enqueues.
- `tag_top_tracks` (R3 follow-up): the "browse by micro-genre" candidate source — given a liked
  *tag* (e.g. `neurofunk`, `halftime`), fetch the tag's top tracks (`tag.getTopTracks`) as
  ready-made `(artist, title)` pairs. This robust API replaces the deferred Bandcamp/RYM tag-page
  scrapers, which are Cloudflare/JS-gated and not viable from a headless server.

Mirrors `art.py`'s shape: every call goes through an injectable `HttpGet` seam so the gate test
stays offline. The two return contracts differ deliberately:

- Best-effort `list[str]` (`top_tracks`): any transport/shape error → `[]` ("nothing this pass").
- `list | None` (`top_tags`, `similar_artists`): a *completed* query returns a list (even empty);
  only a transient HTTP failure returns `None` — so a caller can record a real (empty) result as
  done but decline to mark a failure done. `top_tags` keys the R2 `lastfm_done` flag off this so a
  no-tags artist settles instead of looping (and `similar_artists` likewise for the R3 cache).

The API key is a secret resolved from `.env` (`config.LastFM.api_key`); callers only hit the
network when `cfg.lastfm.active` (enabled AND a key present), so an unconfigured install is silent.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable

import httpx

from .config import Config

log = logging.getLogger("cadence.lastfm")

# (url, *, params) -> raw response bytes on HTTP 200, else None. Injected so the gate stays offline.
HttpGet = Callable[..., bytes | None]


def top_tags(artist: str, cfg: Config, *, http_get: HttpGet | None = None) -> list[str] | None:
    """Top crowd tags for `artist`, capped at `cfg.lastfm.num_tags`.

    Empty-vs-failed matters here exactly as it does for `similar_artists` — the worker keys
    `lastfm_done` off this, so it must never loop on an artist Last.fm simply has no tags for:

    - `list` (possibly **empty**): the query completed. Many artists (combined "A, B, C" credits,
      our "Unknown Artist" placeholder, obscure acts) legitimately have no tags — a terminal `[]`,
      not a reason to retry.
    - `None`: a transient HTTP failure (non-200 / network error, incl. rate-limiting) — retry on
      a later pass.

    Tag names come back lowercased, ordered by Last.fm's popularity ranking."""
    if not artist or artist == "Unknown Artist" or not cfg.lastfm.api_key:
        return []   # nothing queryable — terminal, don't spin on it
    get = http_get or _http_get

    params = {
        "method": "artist.getTopTags",
        "artist": artist,
        "api_key": cfg.lastfm.api_key,
        "format": "json",
        "autocorrect": "1",   # let Last.fm normalize minor artist-name variations
    }
    raw = get(cfg.lastfm.base_url, params=params)
    if raw is None:
        return None   # transient HTTP failure — retry on a later pass
    try:
        tags = json.loads(raw).get("toptags", {}).get("tag", [])
    except (ValueError, KeyError, AttributeError) as e:
        log.debug("Last.fm getTopTags unparseable for %s: %s", artist, e)
        return []   # garbage 200 body — treat as "no tags", terminal (don't loop)

    names = []
    for tag in tags:
        name = (tag.get("name") or "").strip().lower() if isinstance(tag, dict) else ""
        if name:
            names.append(name)
    return names[: cfg.lastfm.num_tags]


def similar_artists(
    artist: str, cfg: Config, *, http_get: HttpGet | None = None
) -> list[str] | None:
    """Similar artists to `artist` (`artist.getSimilar`), capped at `cfg.lastfm.num_similar`.

    Returns the artist names ordered by Last.fm's match score. The `list | None` contract is the
    point: a completed query returns a list (possibly empty — a niche artist may have no similars),
    `None` flags a transient transport/shape failure so the caller's cache won't store it. Names
    keep their original casing (they feed a `ytsearch` query, not a key)."""
    if not artist or not cfg.lastfm.api_key:
        return []
    get = http_get or _http_get

    params = {
        "method": "artist.getSimilar",
        "artist": artist,
        "api_key": cfg.lastfm.api_key,
        "format": "json",
        "autocorrect": "1",
        "limit": cfg.lastfm.num_similar,
    }
    raw = get(cfg.lastfm.base_url, params=params)
    if not raw:
        return None  # transport failure (None body) — distinct from "no similar artists"
    try:
        entries = json.loads(raw).get("similarartists", {}).get("artist", [])
    except (ValueError, KeyError, AttributeError) as e:
        log.debug("Last.fm getSimilar failed for %s: %s", artist, e)
        return None
    names = []
    for entry in entries:
        name = (entry.get("name") or "").strip() if isinstance(entry, dict) else ""
        if name:
            names.append(name)
    return names[: cfg.lastfm.num_similar]


def top_tracks(artist: str, cfg: Config, *, http_get: HttpGet | None = None) -> list[str]:
    """Best-effort signature track titles for `artist` (`artist.getTopTracks`), capped at
    `cfg.lastfm.num_top_tracks`. `[]` on any failure (best-effort, like `top_tags`)."""
    if not artist or not cfg.lastfm.api_key:
        return []
    get = http_get or _http_get

    params = {
        "method": "artist.getTopTracks",
        "artist": artist,
        "api_key": cfg.lastfm.api_key,
        "format": "json",
        "autocorrect": "1",
        "limit": cfg.lastfm.num_top_tracks,
    }
    try:
        raw = get(cfg.lastfm.base_url, params=params)
        if not raw:
            return []
        tracks = json.loads(raw).get("toptracks", {}).get("track", [])
    except (ValueError, KeyError, AttributeError) as e:
        log.debug("Last.fm getTopTracks failed for %s: %s", artist, e)
        return []
    titles = []
    for track in tracks:
        name = (track.get("name") or "").strip() if isinstance(track, dict) else ""
        if name:
            titles.append(name)
    return titles[: cfg.lastfm.num_top_tracks]


def tag_top_tracks(
    tag: str, cfg: Config, *, http_get: HttpGet | None = None
) -> list[tuple[str, str]]:
    """Best-effort top `(artist, title)` pairs for a Last.fm `tag` (`tag.getTopTracks`), capped at
    `cfg.lastfm.num_tag_tracks`. `[]` on any failure (best-effort, like `top_tracks`).

    This is the R3-follow-up "browse by micro-genre" source: a liked sub-genre tag (neurofunk,
    halftime, industrial-techno) yields its signature tracks directly, ready to resolve to YouTube.
    Names keep their original casing (they feed a `ytsearch` query, not a key)."""
    if not tag or not cfg.lastfm.api_key:
        return []
    get = http_get or _http_get

    params = {
        "method": "tag.getTopTracks",
        "tag": tag,
        "api_key": cfg.lastfm.api_key,
        "format": "json",
        "limit": cfg.lastfm.num_tag_tracks,
    }
    try:
        raw = get(cfg.lastfm.base_url, params=params)
        if not raw:
            return []
        tracks = json.loads(raw).get("tracks", {}).get("track", [])
    except (ValueError, KeyError, AttributeError) as e:
        log.debug("Last.fm tag.getTopTracks failed for %s: %s", tag, e)
        return []
    pairs: list[tuple[str, str]] = []
    for track in tracks:
        if not isinstance(track, dict):
            continue
        title = (track.get("name") or "").strip()
        artist = track.get("artist")
        name = (artist.get("name") or "").strip() if isinstance(artist, dict) else ""
        if name and title:
            pairs.append((name, title))
    return pairs[: cfg.lastfm.num_tag_tracks]


def _http_get(url: str, *, params: dict | None = None) -> bytes | None:
    """Default network backend: a single GET, returning the raw body on HTTP 200."""
    try:
        resp = httpx.get(url, params=params, timeout=30.0, follow_redirects=True)
        if resp.status_code == 200 and resp.content:
            return resp.content
        return None
    except httpx.HTTPError as e:
        log.debug("GET %s failed: %s", url, e)
        return None
