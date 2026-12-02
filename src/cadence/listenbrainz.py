"""ListenBrainz read API — the CC0, unkeyed post-R4 candidate source.

Mirrors `lastfm.py`'s shape: every call goes through an injectable `HttpGet` seam so the gate test
stays offline, and the return contract matches the Last.fm *candidate* calls (`top_tracks` /
`tag_top_tracks`) exactly — best-effort `list[tuple[str, str]]`, i.e. `[]` ("nothing this pass") on
any transport/shape error. ListenBrainz reads need no API key, so `cfg.listenbrainz.active` gates
purely on the `enabled` flag; an unconfigured install never touches the network.

The candidate source is **LB Radio** (`GET /1/explore/lb-radio`), MetaBrainz's playlist generator.
A text `prompt` plus a `mode` yields a JSPF playlist of taste-relevant recordings:

- `artist_radio(artist)` builds an `artist:(<name>)` prompt — the ListenBrainz analogue of Last.fm's
  similar-artist expansion (a different graph: MusicBrainz listen data, CC0).
- `tag_radio(tag)` builds a `tag:(<name>)` prompt — the "browse by micro-genre" intent, tag side.

Both take plain names (LB Radio resolves an artist/tag by name — no MBID lookup needed), so they map
straight onto the two existing discovery mechanisms and drop into `discover.py`'s round-robin as
`(artist, title)` pairs. Each JSPF track carries the recording `title` and the artist `creator`.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable

import httpx

from .config import Config

log = logging.getLogger("cadence.listenbrainz")

# (url, *, params) -> raw response bytes on HTTP 200, else None. Injected so the gate stays offline.
HttpGet = Callable[..., bytes | None]


def artist_radio(
    artist: str, cfg: Config, *, http_get: HttpGet | None = None
) -> list[tuple[str, str]]:
    """Best-effort `(artist, title)` pairs seeded on a *liked artist* via LB Radio.

    Builds an `artist:(<name>)` prompt — the ListenBrainz counterpart to Last.fm similar-artists.
    `[]` on any failure (best-effort, like `lastfm.top_tracks`). Casing is preserved (the names feed
    a `ytsearch` query, not a key)."""
    if not artist:
        return []
    return _radio_tracks(f"artist:({_prompt_safe(artist)})", cfg, http_get=http_get)


def tag_radio(
    tag: str, cfg: Config, *, http_get: HttpGet | None = None
) -> list[tuple[str, str]]:
    """Best-effort `(artist, title)` pairs seeded on a *liked tag* via LB Radio.

    Builds a `tag:(<name>)` prompt — the ListenBrainz counterpart to Last.fm's tag source. `[]` on
    any failure (best-effort). Casing preserved (feeds a `ytsearch` query, not a key)."""
    if not tag:
        return []
    return _radio_tracks(f"tag:({_prompt_safe(tag)})", cfg, http_get=http_get)


def _radio_tracks(
    prompt: str, cfg: Config, *, http_get: HttpGet | None = None
) -> list[tuple[str, str]]:
    """Run one LB Radio prompt and return its `(artist, title)` pairs, capped at
    `cfg.listenbrainz.num_radio_tracks`.

    Best-effort like the Last.fm candidate calls: a missing prompt / inactive source / non-200 / any
    unparseable-shape error all collapse to `[]` ("nothing this pass"). There is no empty-vs-failed
    split here — LB Radio is a pure candidate source (no done-flag keyed off it), the same contract
    as `lastfm.tag_top_tracks`."""
    if not prompt or not cfg.listenbrainz.active:
        return []
    get = http_get or _http_get

    url = cfg.listenbrainz.base_url.rstrip("/") + "/explore/lb-radio"
    params = {"prompt": prompt, "mode": cfg.listenbrainz.radio_mode}
    try:
        raw = get(url, params=params)
        if not raw:
            return []
        tracks = (
            json.loads(raw)
            .get("payload", {})
            .get("jspf", {})
            .get("playlist", {})
            .get("track", [])
        )
    except (ValueError, KeyError, AttributeError) as e:
        log.debug("ListenBrainz lb-radio failed for %r: %s", prompt, e)
        return []

    pairs: list[tuple[str, str]] = []
    for track in tracks:
        if not isinstance(track, dict):
            continue
        artist = (track.get("creator") or "").strip()   # JSPF: artist name
        title = (track.get("title") or "").strip()       # JSPF: recording name
        if artist and title:
            pairs.append((artist, title))
    return pairs[: cfg.listenbrainz.num_radio_tracks]


def _prompt_safe(term: str) -> str:
    """Strip the characters that delimit an LB Radio prompt element (`(`, `)`, `,`) from a seed.

    A prompt element is `entity:(value)`, and commas separate multiple values — so an artist/tag name
    containing them would break the parse or split into spurious entities. Collapsing whitespace keeps
    the single-value prompt well-formed."""
    cleaned = "".join(c for c in (term or "") if c not in "(),")
    return " ".join(cleaned.split())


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
