"""Unit tests for the ListenBrainz read client (post-R4 candidate source). The network is mocked
via the injectable `http_get` seam (same offline-gate pattern as lastfm.py / art.py), so these are
deterministic and offline.
"""

from __future__ import annotations

import dataclasses
import json

from cadence import listenbrainz


def _active(cfg, **over):
    """cfg with ListenBrainz active (enabled; it's unkeyed), optionally overriding other fields."""
    return dataclasses.replace(
        cfg, listenbrainz=dataclasses.replace(cfg.listenbrainz, enabled=True, **over)
    )


def _radio(tracks):
    """Build a fake LB Radio JSPF response body from `[(creator, title), …]`."""
    payload = {
        "payload": {
            "jspf": {
                "playlist": {"track": [{"creator": c, "title": t} for c, t in tracks]}
            }
        }
    }

    def get(url, *, params=None):
        get.seen = {"url": url, "params": params}
        return json.dumps(payload).encode()

    return get


def test_artist_radio_parses_creator_title_pairs(cfg):
    get = _radio([("Noisia", "Stigma"), ("Phace", "Imho")])
    out = listenbrainz.artist_radio("Noisia", _active(cfg), http_get=get)
    assert out == [("Noisia", "Stigma"), ("Phace", "Imho")]   # (artist, title), casing preserved


def test_artist_radio_builds_artist_prompt_and_hits_lb_radio(cfg):
    get = _radio([])
    listenbrainz.artist_radio("Rick Astley", _active(cfg, radio_mode="easy"), http_get=get)
    assert get.seen["url"].endswith("/explore/lb-radio")
    assert get.seen["params"]["prompt"] == "artist:(Rick Astley)"
    assert get.seen["params"]["mode"] == "easy"


def test_tag_radio_builds_tag_prompt(cfg):
    get = _radio([("Current Value", "Hz")])
    out = listenbrainz.tag_radio("neurofunk", _active(cfg), http_get=get)
    assert out == [("Current Value", "Hz")]
    assert get.seen["params"]["prompt"] == "tag:(neurofunk)"


def test_radio_caps_at_num_radio_tracks(cfg):
    get = _radio([(f"a{i}", f"t{i}") for i in range(10)])
    out = listenbrainz.artist_radio("X", _active(cfg, num_radio_tracks=2), http_get=get)
    assert out == [("a0", "t0"), ("a1", "t1")]


def test_radio_skips_entries_missing_artist_or_title(cfg):
    get = _radio([("A", "ok"), ("", "no-artist"), ("B", "")])
    out = listenbrainz.artist_radio("X", _active(cfg), http_get=get)
    assert out == [("A", "ok")]


def test_prompt_delimiters_are_stripped_from_the_seed(cfg):
    # Parens/commas would break the LB Radio prompt parse (or split it into spurious entities).
    get = _radio([])
    listenbrainz.artist_radio("AC/DC (live), remix", _active(cfg), http_get=get)
    assert get.seen["params"]["prompt"] == "artist:(AC/DC live remix)"


def test_radio_empty_on_http_failure(cfg):
    # Best-effort like the Last.fm candidate calls: any transport failure → [] ("nothing this pass").
    assert listenbrainz.artist_radio("X", _active(cfg), http_get=lambda *a, **k: None) == []


def test_radio_empty_on_bad_json(cfg):
    assert listenbrainz.tag_radio("x", _active(cfg), http_get=lambda *a, **k: b"<html>nope") == []


def test_radio_empty_on_missing_payload_shape(cfg):
    # A well-formed 200 that isn't the expected JSPF envelope must not blow up — just [].
    def get(url, *, params=None):
        return json.dumps({"payload": {}}).encode()

    assert listenbrainz.artist_radio("X", _active(cfg), http_get=get) == []


def test_radio_inactive_short_circuits_without_network(cfg):
    # Default test cfg has ListenBrainz disabled — must not touch the network.
    def boom(url, *, params=None):
        raise AssertionError("must not hit the network when ListenBrainz is disabled")
    assert listenbrainz.artist_radio("X", cfg, http_get=boom) == []


def test_radio_empty_for_blank_seed(cfg):
    def boom(url, *, params=None):
        raise AssertionError("must not query for a blank seed")
    assert listenbrainz.artist_radio("", _active(cfg), http_get=boom) == []
    assert listenbrainz.tag_radio("", _active(cfg), http_get=boom) == []
