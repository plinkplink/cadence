"""R4a taste profile — what the listener likes, distilled from their ratings.

The profile is the *multiplier* R4b's `candidate_score` ranks the audition queue with: prose for
the human (read-only in the dashboard) plus signed `tag_weights`/`artist_weights` for the scorer.
It lives in the `settings` k/v table (reusing the editable-prompt pattern), not a new column, so
there is no migration:

  - ``taste_profile_md``   — human-readable markdown prose
  - ``taste_weights_json`` — ``{"tag_weights": {...}, "artist_weights": {...}}``
  - ``ratings_since_profile`` — a counter the feedback endpoint bumps; the worker rebuilds the
    profile on its idle tier once it reaches ``[discovery].profile_refresh_every_n``.

**Weights are LLM-driven, with a deterministic floor.** `build_profile` asks the LLM
(`librarian.summarize_taste`) for prose + weights; if Ollama is down or the output fails schema
validation terminally, it falls back to a deterministic signed aggregation of the same shape
(🔥 ×2 / 👍 ×1 / 👎 −1 per tag/artist token, normalized to [-1, 1]). So a profile *always* exists
and R4b scoring never goes dead — the same empty-vs-failed discipline the enrichers follow.

The LLM seam (`summarize`) is injected so the default test suite stays offline and deterministic.
"""

from __future__ import annotations

import json
import logging
from collections import Counter

from . import librarian
from .config import Config
from .db import Database, get_setting, set_setting
from .librarian import TasteProfile

log = logging.getLogger("cadence.taste")

PROFILE_MD_KEY = "taste_profile_md"
WEIGHTS_KEY = "taste_weights_json"
COUNTER_KEY = "ratings_since_profile"

# Rating → signed contribution for the deterministic floor: a loved track counts double a liked
# one, a downvote is an equal-magnitude negative. Mirrors `discover._liked_tags`' 🔥×2/👍×1
# weighting and extends it with the 👎 negative the taste vector needs (the floor's whole job).
_RATING_WEIGHTS = {2: 2.0, 1: 1.0, -1: -1.0}

_MAX_DIGEST_ROWS = 300   # cap the LLM prompt size; far above any realistic rated-track count


def _norm(name: str | None) -> str:
    """Collapse whitespace + casefold — the form weights are keyed by (matches discover._norm)."""
    return " ".join((name or "").split()).casefold()


def _decode_list(blob: str | None) -> list[str]:
    try:
        out = json.loads(blob) if blob else []
        return out if isinstance(out, list) else []
    except (ValueError, TypeError):
        return []


def _gather_rated(conn) -> list[dict]:
    """Rated tracks (🔥/👍/👎), newest first, capped — the raw material for both build paths."""
    rows = conn.execute(
        "SELECT feedback, artist, genre, subgenre, mood, lastfm_tags, reason_tags, notes "
        "FROM tracks WHERE feedback IN (-1, 1, 2) "
        "ORDER BY id DESC LIMIT ?",
        (_MAX_DIGEST_ROWS,),
    ).fetchall()
    return [dict(r) for r in rows]


def _track_tags(row: dict) -> list[str]:
    """The tag tokens of one rated track: crowd tags + the LLM-inferred genre/subgenre/mood."""
    return _decode_list(row["lastfm_tags"]) + [row["subgenre"], row["genre"], row["mood"]]


def _deterministic_profile(rows: list[dict]) -> TasteProfile:
    """The floor: a signed tag/artist vector aggregated straight from ratings, no LLM.

    Each rated track adds its rating weight (🔥+2 / 👍+1 / 👎−1) to every tag token it carries and
    to its artist. The two vectors are independently normalized to [-1, 1] (divide by the max
    absolute weight) so they share the LLM output's scale, and a short prose summary is templated
    from the strongest positives/negatives."""
    tag_acc: Counter[str] = Counter()
    artist_acc: Counter[str] = Counter()
    for row in rows:
        w = _RATING_WEIGHTS.get(row["feedback"])
        if w is None:
            continue
        for tag in _track_tags(row):
            key = _norm(tag)
            if key:
                tag_acc[key] += w
        akey = _norm(row["artist"])
        if akey:
            artist_acc[akey] += w
    tag_weights = _normalize(tag_acc)
    artist_weights = _normalize(artist_acc)
    return TasteProfile(
        profile_md=_describe(tag_weights, artist_weights, len(rows)),
        tag_weights=tag_weights,
        artist_weights=artist_weights,
    )


def _normalize(acc: Counter[str]) -> dict[str, float]:
    """Scale a signed weight vector to [-1, 1] by its peak magnitude; drop exact zeros."""
    peak = max((abs(v) for v in acc.values()), default=0.0)
    if peak == 0.0:
        return {}
    return {k: round(v / peak, 3) for k, v in acc.items() if v != 0.0}


def _describe(tag_weights: dict[str, float], artist_weights: dict[str, float], n: int) -> str:
    """A plain-prose fallback summary when the LLM didn't write one (deterministic floor)."""
    def top(weights, positive):
        items = sorted(weights.items(), key=lambda kv: kv[1], reverse=positive)
        picked = [k for k, v in items if (v > 0) == positive][:5]
        return ", ".join(picked)

    likes = top(tag_weights, True) or "—"
    artists = top(artist_weights, True)
    dislikes = top(tag_weights, False)
    parts = [f"Taste profile from {n} rated track(s) (auto-generated, no LLM)."]
    parts.append(f"Leans toward: {likes}." + (f" Favourite artists: {artists}." if artists else ""))
    if dislikes:
        parts.append(f"Tends to avoid: {dislikes}.")
    return " ".join(parts)


def _digest(rows: list[dict]) -> str:
    """One line per rated track for the LLM prompt: rating glyph + artist/tags/notes."""
    glyph = {2: "🔥 loved", 1: "👍 liked", -1: "👎 disliked"}
    lines = []
    for row in rows:
        bits = [glyph.get(row["feedback"], "?"), f"artist: {row['artist'] or '?'}"]
        descr = ", ".join(t for t in (row["genre"], row["subgenre"], row["mood"]) if t)
        if descr:
            bits.append(descr)
        tags = _decode_list(row["lastfm_tags"]) + _decode_list(row["reason_tags"])
        if tags:
            bits.append("tags: " + ", ".join(tags))
        if row["notes"]:
            bits.append(f"notes: {row['notes']}")
        lines.append(" | ".join(bits))
    return "\n".join(lines)


def _sanitize(weights: dict) -> dict[str, float]:
    """Lowercase/strip keys and clamp values to [-1, 1] — the scorer trusts the stored blob.

    The LLM's keys are free-form; normalizing them the same way the floor does lets R4b look a
    candidate's own (normalized) tags/artist up against them. Non-numeric or empty entries drop."""
    out: dict[str, float] = {}
    for key, value in (weights or {}).items():
        nkey = _norm(str(key))
        if not nkey:
            continue
        try:
            out[nkey] = max(-1.0, min(1.0, round(float(value), 3)))
        except (TypeError, ValueError):
            continue
    return out


def build_profile(
    db: Database,
    cfg: Config,
    *,
    summarize=librarian.summarize_taste,
) -> TasteProfile:
    """(Re)build the taste profile from the rating history and store it; reset the counter.

    LLM-driven with a deterministic floor: when there are ratings and an LLM is configured, ask
    `summarize` for prose + weights and store the sanitized result; on a terminal validation
    failure or any transport error, fall back to `_deterministic_profile` so a usable profile is
    always written. With no ratings yet, store an empty profile (scores everything neutrally).
    Always resets `ratings_since_profile` to 0 — a build consumes the accumulated new ratings.
    """
    conn = db.conn()
    rows = _gather_rated(conn)
    if not rows:
        profile = TasteProfile()
    else:
        floor = _deterministic_profile(rows)
        profile = floor
        if cfg.llm.base_url:
            try:
                llm = summarize(_digest(rows), cfg)
                profile = TasteProfile(
                    profile_md=(llm.profile_md or "").strip() or floor.profile_md,
                    tag_weights=_sanitize(llm.tag_weights) or floor.tag_weights,
                    artist_weights=_sanitize(llm.artist_weights) or floor.artist_weights,
                )
                log.info("taste profile rebuilt via LLM from %d rated tracks", len(rows))
            except librarian.LLMError as e:
                # TagValidationError (terminal) or transport LLMError — the floor already holds.
                log.warning("taste profile LLM build failed (%s); using deterministic floor", e)
        else:
            log.info("taste profile rebuilt deterministically from %d rated tracks", len(rows))

    _store(conn, profile)
    return profile


def _store(conn, profile: TasteProfile) -> None:
    set_setting(conn, PROFILE_MD_KEY, profile.profile_md)
    set_setting(conn, WEIGHTS_KEY, json.dumps(
        {"tag_weights": profile.tag_weights, "artist_weights": profile.artist_weights}
    ))
    set_setting(conn, COUNTER_KEY, "0")


def load_profile(conn) -> dict:
    """Read the stored profile for the API/scorer. Absent keys yield an empty (neutral) profile."""
    raw = get_setting(conn, WEIGHTS_KEY)
    try:
        weights = json.loads(raw) if raw else {}
    except (ValueError, TypeError):
        weights = {}
    return {
        "profile_md": get_setting(conn, PROFILE_MD_KEY, ""),
        "tag_weights": weights.get("tag_weights", {}) if isinstance(weights, dict) else {},
        "artist_weights": weights.get("artist_weights", {}) if isinstance(weights, dict) else {},
        "ratings_since_profile": ratings_since_profile(conn),
        "has_profile": get_setting(conn, PROFILE_MD_KEY) is not None,
    }


def ratings_since_profile(conn) -> int:
    """How many ratings have landed since the last profile build (drives the worker refresh)."""
    try:
        return int(get_setting(conn, COUNTER_KEY, "0") or "0")
    except (ValueError, TypeError):
        return 0


def bump_rating_counter(conn) -> None:
    """+1 to the since-profile counter (called by the feedback endpoint on a real rating)."""
    set_setting(conn, COUNTER_KEY, str(ratings_since_profile(conn) + 1))
