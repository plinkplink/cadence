"""Unit tests for the Last.fm read client (R2). The network is mocked via the injectable
`http_get` seam (same offline-gate pattern as art.py), so these are deterministic and offline.
"""

from __future__ import annotations

import dataclasses
import json

from cadence import lastfm


def _active(cfg, **over):
    """cfg with Last.fm active (key present), optionally overriding other lastfm fields."""
    return dataclasses.replace(cfg, lastfm=dataclasses.replace(cfg.lastfm, api_key="k",
                                                               enabled=True, **over))


def _json_get(payload):
    def get(url, *, params=None):
        get.seen = {"url": url, "params": params}
        return json.dumps(payload).encode()
    return get


def test_top_tags_parses_and_lowercases(cfg):
    payload = {"toptags": {"tag": [{"name": "Drum and Bass"}, {"name": "Electronic"}]}}
    tags = lastfm.top_tags("Noisia", _active(cfg), http_get=_json_get(payload))
    assert tags == ["drum and bass", "electronic"]


def test_top_tags_caps_at_num_tags(cfg):
    payload = {"toptags": {"tag": [{"name": f"t{i}"} for i in range(20)]}}
    tags = lastfm.top_tags("X", _active(cfg, num_tags=3), http_get=_json_get(payload))
    assert tags == ["t0", "t1", "t2"]


def test_top_tags_sends_api_key_and_artist(cfg):
    get = _json_get({"toptags": {"tag": []}})
    lastfm.top_tags("Aphex Twin", _active(cfg), http_get=get)
    assert get.seen["params"]["artist"] == "Aphex Twin"
    assert get.seen["params"]["api_key"] == "k"
    assert get.seen["params"]["method"] == "artist.getTopTags"


def test_top_tags_none_on_http_failure(cfg):
    # A transient HTTP failure is retryable → None (the worker leaves lastfm_done unset).
    assert lastfm.top_tags("X", _active(cfg), http_get=lambda url, *, params=None: None) is None


def test_top_tags_empty_on_bad_json(cfg):
    # A garbage 200 body is terminal "no tags" → [] (don't loop on it).
    assert lastfm.top_tags("X", _active(cfg),
                           http_get=lambda url, *, params=None: b"<html>nope") == []


def test_top_tags_empty_on_completed_query_with_no_tags(cfg):
    # The common case for obscure / combined-credit artists: a real 200 with an empty tag list,
    # which must be terminal [] so the worker settles instead of looping.
    assert lastfm.top_tags("Obscure", _active(cfg), http_get=_json_get({"toptags": {"tag": []}})) == []


def test_top_tags_empty_without_key(cfg):
    # Default test cfg has no key — the client short-circuits without touching the network.
    def boom(url, *, params=None):
        raise AssertionError("must not hit the network without a key")
    assert lastfm.top_tags("X", cfg, http_get=boom) == []


def test_top_tags_empty_for_blank_or_unknown_artist(cfg):
    # Neither a blank name nor the "Unknown Artist" placeholder is worth a network round-trip.
    def boom(url, *, params=None):
        raise AssertionError("must not query for an unqueryable artist")
    assert lastfm.top_tags("", _active(cfg), http_get=boom) == []
    assert lastfm.top_tags("Unknown Artist", _active(cfg), http_get=boom) == []


# --- R3 candidate-source calls -----------------------------------------------


def test_similar_artists_parses_and_keeps_casing(cfg):
    payload = {"similarartists": {"artist": [{"name": "Black Sun Empire"}, {"name": "Phace"}]}}
    out = lastfm.similar_artists("Noisia", _active(cfg), http_get=_json_get(payload))
    assert out == ["Black Sun Empire", "Phace"]   # casing preserved — these feed a search query


def test_similar_artists_caps_at_num_similar(cfg):
    payload = {"similarartists": {"artist": [{"name": f"a{i}"} for i in range(20)]}}
    out = lastfm.similar_artists("X", _active(cfg, num_similar=3), http_get=_json_get(payload))
    assert out == ["a0", "a1", "a2"]


def test_similar_artists_empty_list_is_a_completed_query(cfg):
    # A niche artist with no similars: an empty *list*, not None — a real, cacheable answer.
    out = lastfm.similar_artists("X", _active(cfg), http_get=_json_get({"similarartists": {"artist": []}}))
    assert out == []


def test_similar_artists_none_on_transient_failure(cfg):
    # None body (HTTP failure) and unparseable body both => None, so the cache won't store them.
    assert lastfm.similar_artists("X", _active(cfg), http_get=lambda *a, **k: None) is None
    assert lastfm.similar_artists("X", _active(cfg),
                                  http_get=lambda *a, **k: b"<html>nope") is None


def test_similar_artists_sends_method(cfg):
    get = _json_get({"similarartists": {"artist": []}})
    lastfm.similar_artists("Noisia", _active(cfg), http_get=get)
    assert get.seen["params"]["method"] == "artist.getSimilar"
    assert get.seen["params"]["artist"] == "Noisia"


def test_top_tracks_parses_and_caps(cfg):
    payload = {"toptracks": {"track": [{"name": f"t{i}"} for i in range(5)]}}
    out = lastfm.top_tracks("X", _active(cfg, num_top_tracks=2), http_get=_json_get(payload))
    assert out == ["t0", "t1"]


def test_top_tracks_empty_on_failure(cfg):
    assert lastfm.top_tracks("X", _active(cfg), http_get=lambda *a, **k: None) == []
    assert lastfm.top_tracks("X", _active(cfg), http_get=lambda *a, **k: b"nope") == []


# --- R3 follow-up: tag source ------------------------------------------------


def test_tag_top_tracks_parses_artist_title_pairs(cfg):
    payload = {"tracks": {"track": [
        {"name": "Stigma", "artist": {"name": "Noisia"}},
        {"name": "Aztec", "artist": {"name": "Spor"}},
    ]}}
    out = lastfm.tag_top_tracks("neurofunk", _active(cfg), http_get=_json_get(payload))
    assert out == [("Noisia", "Stigma"), ("Spor", "Aztec")]   # (artist, title), casing preserved


def test_tag_top_tracks_caps_and_sends_method(cfg):
    payload = {"tracks": {"track": [
        {"name": f"t{i}", "artist": {"name": f"a{i}"}} for i in range(5)
    ]}}
    get = _json_get(payload)
    out = lastfm.tag_top_tracks("halftime", _active(cfg, num_tag_tracks=2), http_get=get)
    assert out == [("a0", "t0"), ("a1", "t1")]
    assert get.seen["params"]["method"] == "tag.getTopTracks"
    assert get.seen["params"]["tag"] == "halftime"


def test_tag_top_tracks_skips_entries_missing_artist_or_title(cfg):
    payload = {"tracks": {"track": [
        {"name": "ok", "artist": {"name": "A"}},
        {"name": "no-artist"},                      # missing artist → dropped
        {"name": "", "artist": {"name": "B"}},      # blank title → dropped
    ]}}
    out = lastfm.tag_top_tracks("x", _active(cfg), http_get=_json_get(payload))
    assert out == [("A", "ok")]


def test_tag_top_tracks_empty_on_failure(cfg):
    assert lastfm.tag_top_tracks("x", _active(cfg), http_get=lambda *a, **k: None) == []
    assert lastfm.tag_top_tracks("x", _active(cfg), http_get=lambda *a, **k: b"nope") == []
