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
    # The common case for obscure artists: a real 200 with an empty tag list → terminal [].
    payload = {"toptags": {"tag": []}}
    assert lastfm.top_tags("Obscure", _active(cfg), http_get=_json_get(payload)) == []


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
