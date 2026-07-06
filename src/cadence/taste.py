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
from datetime import datetime, timezone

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

# --- Roadmap #7: reason chips as a signed taste signal -----------------------
#
# The reason chips are the *densest* per-interaction signal — a one-tap judgement about a specific
# quality of the track — but until now only ``too_poppy`` did anything (the mainstream guard in
# ``discover._blocked_artists``). This map is the single source of truth for the chip vocabulary:
#   chip name → (polarity, matchable quality tokens)
# where ``polarity`` is the chip's *inherent sentiment* about the quality it names (+1 = the listener
# is praising that quality, −1 = criticising it) and the tokens are the crowd-tag / descriptor tokens
# (`lastfm_tags`/`genre`/`subgenre`/`mood`, normalized the same way) that quality plausibly surfaces
# as on a candidate. The keys MUST stay in sync with `REASON_TAGS` in `static/app.js`
# (test_taste asserts this).
#
# A chip's contribution to the profile is ``polarity × |rating| × decay × chip_weight`` — the chip's
# *own* sentiment, scaled by how strongly (🔥/👍/👎 magnitude) and how recently the listener felt it.
# It rides the rating's magnitude, NOT its sign, so a chip is an absolute statement about the quality:
# a 👍 flagged "too repetitive" STILL down-weights the ``repetitive`` token (the interesting case),
# and a 👎 "too poppy" keeps pushing ``pop`` down — coherent with the mainstream guard rather than
# fighting it (a rating-sign multiply would perversely up-weight ``pop`` on the 👎 that guard blocks).
#
# **Which chips realistically match crowd tags** (measured against the live library, 2026-07-05):
# ``too_poppy`` is the one with real teeth — ``pop`` is a common `lastfm_tags` token, so criticising
# it sharpens the established pop-downweight; keep it EXACTLY as-is (the mainstream guard in
# ``discover._blocked_artists`` depends on the ``too_poppy`` key). ``too_mellow`` is the chip-vocab-v2
# split of the old ``wrong_energy`` (24×, the top chip): a live probe found it nearly always meant
# *too mellow / too little energy* (LLM cousins too_calm/too_chill/sleepy/low_energy/too_soft), so it
# now carries the matchable low-energy tokens (chill/ambient/downtempo/calm) — the tokens a candidate
# a runner would skip actually surfaces as. ``too_harsh`` is the rare directional counterpart. Both
# ``too_repetitive`` and ``too_poppy`` occasionally-to-often match. ``great_highs`` /
# ``buildup_too_long`` name production qualities with no crowd-tag counterpart, and
# ``not_for_running`` (canonicalizing the not_for_running/not_good_for_running synonym pair the LLM
# invented) is *profile-only* — there is no honest crowd-tag token for "unsuitable for running", so it
# carries none and contributes profile signal only if a candidate literally carries that word (an
# accepted no-op; the value is that the chip stops fragmenting into synonyms and reads cleanly).
#
# **Tag-targeted feedback (chip-vocab-v2).** Beyond the fixed vocabulary above, a `reason_tags` entry
# of the form ``tag:-<tag>`` / ``tag:+<tag>`` is a *tag-targeted* chip: the listener pointed at ONE of
# the track's own tags (from the ±-chip UI, whose vocabulary is the candidate's own
# lastfm_tags/genre/subgenre) and said "this specific tag is why I disliked it" (−) or "more of this"
# (+). It is matchable by construction — the token came straight from the candidate-tag vocabulary —
# and folds into `tag_weights` with the chip's sign dominating the rating sign exactly like a named
# chip: a ``tag:-soundtrack`` on a LIKED track STILL down-weights ``soundtrack`` (#42 polarity
# semantics). Parsed by `_parse_tag_targeted`; see `_chip_signal`.
REASON_CHIPS: dict[str, tuple[int, tuple[str, ...]]] = {
    "too_repetitive": (-1, ("repetitive",)),
    "too_poppy": (-1, ("pop", "poppy")),
    "too_mellow": (-1, ("chill", "ambient", "downtempo", "calm")),
    "too_harsh": (-1, ("harsh", "abrasive", "noise")),
    "great_highs": (+1, ("highs",)),
    "buildup_too_long": (-1, ("buildup",)),
    "not_for_running": (-1, ()),
}

# Legacy → canonical chip names (chip-vocab-v2). Historical `reason_tags` distilled under the old
# freeform regime (or the pre-split ``wrong_energy`` UI chip) must still resolve to a canonical
# chip's polarity/tokens so months of rating history don't go dark on the vocabulary change. Keys are
# in normalized snake_case form (`_norm(...).replace(" ", "_")`); they are intentionally NOT in
# `REASON_CHIPS` (so they never appear in the UI vocab / the JS↔Python consistency check) — this map
# is a read-time alias only. The `wrong_energy`→`too_mellow` mapping is the load-bearing one (the live
# probe's directional finding); the rest fold the LLM's invented synonyms onto their canonical chip.
_LEGACY_CHIPS: dict[str, str] = {
    "wrong_energy": "too_mellow",
    "too_calm": "too_mellow",
    "too_chill": "too_mellow",
    "sleepy": "too_mellow",
    "low_energy": "too_mellow",
    "too_soft": "too_mellow",
    "too_aggressive": "too_harsh",
    "too_intense": "too_harsh",
    "too_noisy": "too_harsh",
    "not_good_for_running": "not_for_running",
}

# Historical chips that named a specific crowd tag directly, before tag-targeted feedback existed —
# now expressed going forward as ``tag:-<tag>``, but preserved here so months of history keep their
# teeth. ``no_soundtracks`` (live: 7×) is the clear one: it points straight at the high-frequency
# ``soundtrack`` crowd tag (26× in the library) with an unambiguous negative sense. Unlike
# `_LEGACY_CHIPS` (name→canonical-name), these resolve straight to (polarity, tokens) since there is
# no canonical UI chip for them — they are a read-time alias only, never in the UI vocab.
_LEGACY_TOKEN_CHIPS: dict[str, tuple[int, tuple[str, ...]]] = {
    "no_soundtracks": (-1, ("soundtrack",)),
    "no_soundtrack": (-1, ("soundtrack",)),
}


def _resolve_chip(name: str) -> tuple[int, tuple[str, ...]]:
    """A `reason_tags` name → (polarity, tokens), resolving legacy aliases first. Unknown → (0, ())."""
    key = _norm(name).replace(" ", "_")
    key = _LEGACY_CHIPS.get(key, key)
    if key in REASON_CHIPS:
        return REASON_CHIPS[key]
    return _LEGACY_TOKEN_CHIPS.get(key, (0, ()))


def _parse_tag_targeted(name: str) -> tuple[str, int] | None:
    """Parse a tag-targeted `reason_tags` entry ``tag:±<tag>`` → ``(normalized tag, sign)``.

    Returns None for anything that isn't a well-formed tag-target (a named chip / free-form tag).
    The tag body is normalized the same way candidate tags are (`_norm`: casefold + collapse
    whitespace, spaces PRESERVED — tag tokens like ``drum and bass`` are space-form), so the folded
    weight lands on the exact key a candidate's own tag would match."""
    s = (name or "").strip()
    if len(s) < 5 or not s[:4].lower() == "tag:":
        return None
    body = s[4:]
    sign_ch = body[:1]
    if sign_ch not in ("+", "-"):
        return None
    tok = _norm(body[1:])
    if not tok:
        return None
    return (tok, 1 if sign_ch == "+" else -1)

_MAX_DIGEST_ROWS = 300   # cap the LLM prompt size; far above any realistic rated-track count

# Recency decay floor: even a very old rating keeps at least this fraction of its weight, so a
# hard-won 👎 never fully vanishes — the mainstream guard (discover._mainstream_guard) leans on old
# downvote signal. Also the semantics for an *undated* rating (feedback_at IS NULL): all ~270
# ratings predating the `feedback_at` column are treated as oldest = floor, never zero.
_DECAY_FLOOR = 0.25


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
    """Rated tracks (🔥/👍/👎), newest-*rated* first, capped — the raw material for both build paths.

    Ordering is by `feedback_at` (when the rating was set), NOT `id` (ingest order): a months-old
    upload rated yesterday is *recent* taste signal, and must not be truncated by the row cap the way
    `id DESC` would. `feedback_at DESC` puts freshly-rated rows first; SQLite sorts NULLs last under
    DESC, so undated ratings (predating the column) fall to the oldest end, with `id DESC` breaking
    ties and ordering the NULL block. The decay in `_deterministic_profile` reads `feedback_at`."""
    rows = conn.execute(
        "SELECT feedback, feedback_at, artist, genre, subgenre, mood, lastfm_tags, reason_tags, notes "
        "FROM tracks WHERE feedback IN (-1, 1, 2) "
        "ORDER BY feedback_at DESC, id DESC LIMIT ?",
        (_MAX_DIGEST_ROWS,),
    ).fetchall()
    return [dict(r) for r in rows]


def _track_tags(row: dict) -> list[str]:
    """The tag tokens of one rated track: crowd tags + the LLM-inferred genre/subgenre/mood.

    These ride the *signed* rating weight (a 👍's tags go up, a 👎's go down). Reason-chip quality
    tokens are handled separately (`_chip_signal`) because a chip is an absolute statement about a
    quality and must ride the rating *magnitude*, not its sign."""
    return _decode_list(row["lastfm_tags"]) + [row["subgenre"], row["genre"], row["mood"]]


def _chip_signal(row: dict) -> list[tuple[str, int]]:
    """Reason chips of one rated track as ``(quality token, polarity)`` pairs (roadmap #7 / v2).

    Reads the row's `reason_tags` and yields matchable ``(token, polarity)`` pairs from two families:

      * **Named chips** — a `REASON_CHIPS` key (or a `_LEGACY_CHIPS` alias for history), expanded to
        its matchable quality tokens with the chip's inherent polarity (+1 praise / −1 criticism).
      * **Tag-targeted chips** — a ``tag:±<tag>`` entry (chip-vocab-v2): the exact tag token the
        listener pointed at, with the chip's sign as polarity. Matchable by construction (the token
        came from the candidate-tag vocabulary), so the sign — not the rating sign — dominates.

    Unknown / free-form reason_tags (the LLM distils notes into one-off tags beyond the vocabulary)
    and chips with no crowd-tag counterpart drop silently — an unmapped chip is a graceful no-op,
    not an error. The caller scales polarity by the rating magnitude, decay and chip weight."""
    out: list[tuple[str, int]] = []
    for chip in _decode_list(row.get("reason_tags")):
        targeted = _parse_tag_targeted(str(chip))
        if targeted is not None:
            out.append(targeted)
            continue
        polarity, tokens = _resolve_chip(str(chip))
        if not polarity:
            continue
        for tok in tokens:
            key = _norm(tok)
            if key:
                out.append((key, polarity))
    return out


def _parse_iso(ts: str | None) -> datetime | None:
    """Parse a stored UTC-ISO `feedback_at`; None/garbage → None (caller applies the NULL policy)."""
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except (ValueError, TypeError):
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _decay_weight(feedback_at: str | None, now: datetime, halflife_days: float | None) -> float:
    """Recency multiplier in [_DECAY_FLOOR, 1.0] for a rating set at `feedback_at`.

    A rating `halflife_days` old counts half as much as a fresh one (`0.5 ** (age / halflife)`),
    floored at `_DECAY_FLOOR` so old signal (esp. a 👎) never fully vanishes. `halflife_days` falsy
    (0/None) disables decay → 1.0 for everything. **NULL policy:** an undated rating (feedback_at
    NULL — every rating predating the column) is treated as *oldest* and pinned to the floor, not
    given full weight; when the whole set is undated this scales every row uniformly and normalizes
    away (identical to no decay), and as fresh dated ratings accrue the undated ones fade to the
    floor — taste-drift tracking without a fabricated backfill date."""
    if not halflife_days or halflife_days <= 0:
        return 1.0
    ts = _parse_iso(feedback_at)
    if ts is None:
        return _DECAY_FLOOR
    age_days = (now - ts).total_seconds() / 86400.0
    if age_days <= 0:
        return 1.0
    return max(_DECAY_FLOOR, 0.5 ** (age_days / halflife_days))


def _deterministic_profile(
    rows: list[dict],
    *,
    halflife_days: float | None = None,
    now: datetime | None = None,
    chip_weight: float = 1.0,
) -> TasteProfile:
    """The floor: a signed tag/artist vector aggregated straight from ratings, no LLM.

    Each rated track adds its rating weight (🔥+2 / 👍+1 / 👎−1), scaled by a recency decay on
    `feedback_at` (see `_decay_weight`; `halflife_days` falsy = no decay), to every tag token it
    carries and to its artist. The two vectors are independently normalized to [-1, 1] (divide by
    the max absolute weight) so they share the LLM output's scale, and a short prose summary is
    templated from the strongest positives/negatives.

    Roadmap #7: each reason chip (`_chip_signal`) additionally folds its quality tokens into the tag
    vector with weight ``polarity × |rating| × decay × chip_weight`` — the chip's inherent sentiment,
    scaled by the rating *magnitude* (not sign) so a 👍 "too repetitive" still down-weights
    ``repetitive``. `chip_weight` (config, default 1.0) tunes / disables (0.0) the whole chip term."""
    now = now or datetime.now(timezone.utc)
    tag_acc: Counter[str] = Counter()
    artist_acc: Counter[str] = Counter()
    for row in rows:
        base = _RATING_WEIGHTS.get(row["feedback"])
        if base is None:
            continue
        decay = _decay_weight(row.get("feedback_at"), now, halflife_days)
        w = base * decay
        for tag in _track_tags(row):
            key = _norm(tag)
            if key:
                tag_acc[key] += w
        if chip_weight:
            chip_mag = abs(base) * decay * chip_weight
            for token, polarity in _chip_signal(row):
                tag_acc[token] += polarity * chip_mag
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
        floor = _deterministic_profile(
            rows,
            halflife_days=cfg.discovery.taste_halflife_days,
            chip_weight=cfg.discovery.chip_weight,
        )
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
