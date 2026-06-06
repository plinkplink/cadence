"""Last.fm read API — crowd tags for a track's artist (§ recommendation engine R2).

Read-only enrichment: given a cleaned artist name, fetch Last.fm's top crowd tags
(`artist.getTopTags`) to populate `lastfm_tags`, the descriptive signal R3's candidate
generator and R4's taste profile lean on.

Mirrors `art.py`'s shape exactly:

- `top_tags` is the *network* contact behind an injectable `HttpGet` seam so the gate test
  stays offline. Best-effort: every transport/shape error is swallowed to `[]` so a transient
  failure just means "no tags this pass, retry later" — never a crash.

The API key is a secret resolved from `.env` (`config.LastFM.api_key`); the worker only calls
this when `cfg.lastfm.active` (enabled AND a key present), so an unconfigured install is silent.
"""

from __future__ import annotations

import json
import logging
from typing import Callable

import httpx

from .config import Config

log = logging.getLogger("cadence.lastfm")

# (url, *, params) -> raw response bytes on HTTP 200, else None. Injected so the gate stays offline.
HttpGet = Callable[..., bytes | None]


def top_tags(artist: str, cfg: Config, *, http_get: HttpGet | None = None) -> list[str] | None:
    """Top crowd tags for `artist`, capped at `cfg.lastfm.num_tags`.

    Return semantics distinguish a *completed* query from a *retryable* one — the worker keys
    `lastfm_done` off this so it never loops on an artist Last.fm simply has no tags for:

    - `list` (possibly **empty**): the query completed. Many artists (and our "Unknown Artist"
      placeholder) legitimately have no tags — that's a terminal `[]`, not a reason to retry.
    - `None`: a transient HTTP failure (non-200 / network error, incl. rate-limiting during a
      bulk backfill). The worker leaves `lastfm_done` unset so a later idle pass retries.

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
