"""Offline back-test + calibration harness — the instrument that judges every scoring change.

Roadmap #1. The rated tracks (🔥/👍 = positives, 👎 = negatives) are the only *labelled* outcomes we
have, so this harness treats them as a held-out test set for the **production** scorer
(`discover.score_candidate`) and asks two questions:

  1. **Ranking AUC** — do liked tracks systematically out-score disliked ones? (The probability that
     a random positive out-scores a random negative; 0.5 is a coin-flip, 1.0 is perfect separation.)
  2. **Calibration** — a monotone map from a raw `candidate_score` to an interpretable *percentile*
     (and an isotonic P(like) floor), so the dashboard can say "≈ top-decile match" instead of a
     bare float that means nothing to a human.

**Leave-one-out is the non-negotiable.** For each rated track the held-out row is excluded from
*both* the taste-profile weights *and* the `ScoringContext` (library tag counts / novelty
denominator / dominant tempo bands). Otherwise a track's own rating leaks into the profile that
scores it and the AUC is inflated — the harness would grade its own homework.

**Deterministic + offline by design.** The profile is the deterministic floor
(`taste._deterministic_profile`) — the LLM is skipped entirely — so the harness is fast, reproducible
and needs no network. Results land in the `settings` k/v table beside `taste_weights_json`
(`taste_auc`, `taste_calibration_json`); the worker recomputes them at the profile-rebuild seam and a
manual rebuild triggers them too.

Honesty note: at n≈52 (and a lopsided positive/negative split) these numbers are a **floor lower
bound**, not a precise probability. The calibration is deliberately coarse (deciles) and never
displayed with false 2-decimal precision.
"""

from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timezone

from . import discover, taste
from .config import Config
from .db import Database, get_setting, set_setting

log = logging.getLogger("cadence.eval")

AUC_KEY = "taste_auc"
CALIBRATION_KEY = "taste_calibration_json"

_POSITIVE = (1, 2)   # 👍 / 🔥
_NEGATIVE = (-1,)    # 👎

# Roadmap #8 gate: a row is "tag-poor" when its crowd `lastfm_tags` are empty or thin (≤ this many).
# This is the population the acoustic content term is meant to rescue — crate-digger candidates whose
# every metadata term is ~0 — so the harness reports AUC on this subset *alongside* the overall AUC,
# letting the orchestrator judge whether `acoustic_bonus > 0` earns its keep exactly where tags fail.
_TAG_POOR_MAX_TAGS = 1


def _is_tag_poor(row: dict) -> bool:
    """True when a rated row carries ≤ `_TAG_POOR_MAX_TAGS` crowd `lastfm_tags` (the acoustic subset)."""
    return len(discover._decode(row.get("lastfm_tags"))) <= _TAG_POOR_MAX_TAGS


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _rated_rows(conn) -> list[dict]:
    """Every labelled track (🔥/👍/👎) with the fields the profile + scorer read. Newest first.

    The columns match `taste._track_tags`/`discover._candidate_tags` (crowd `lastfm_tags` + LLM
    `subgenre`/`genre`/`mood`) plus `artist`/`bpm`/`feedback` — so a row can be fed straight to both
    the deterministic profile builder and the pure scorer without reshaping. `reason_tags` (roadmap
    #7) feeds the chip polarity signal in the *profile* build only; a held-out row is scored by its
    `_candidate_tags` (which never reads chips), so the row's own chips cannot leak into its score."""
    rows = conn.execute(
        "SELECT feedback, feedback_at, artist, bpm, lastfm_tags, subgenre, genre, mood, reason_tags, "
        "audio_features FROM tracks WHERE feedback IN (-1, 1, 2) ORDER BY feedback_at DESC, id DESC"
    ).fetchall()
    return [dict(r) for r in rows]


def _loo_context(
    others: list[dict], cfg: Config, similar_cache: dict[str, list[str]] | None = None
) -> discover.ScoringContext:
    """Build a `ScoringContext` from a rated-row subset — the leave-one-out world for one held-out row.

    The DB-derived pieces of the production context are all rebuilt from `others` alone so the
    held-out row leaks into none of them: the taste weights (incl. the roadmap #7 reason-chip
    polarity signal, folded in from the `others` `reason_tags`) come from the deterministic floor over
    `others`, the dominant tempo bands from the liked tempos in `others`, and the novelty denominator
    (`library_counts`) from the tags in `others`. The roadmap #4 graph affinity is likewise built
    from the *others* profile weights against the (static) `similar_cache` — since the held-out row's
    artist only carries a non-zero weight when `others` also rates it, its own rating can never
    contribute to the affinity map that scores it. This holds for the *negative* side too (the
    graph-affinity unlock): a held-out 👎 whose artist no other row downvotes carries no negative
    weight in the `others` profile, so its cached similar list neither pushes candidates down nor
    counts toward the disliked-seed self-gate for that fold. The roadmap #8 acoustic model is
    likewise fit from `others` alone — the held-out row's own vector enters neither the liked/disliked
    centroids nor the standardization basis, the same leakage guard the profile weights follow.
    Everything else (the bonus weights) is config.

    The floor is built with the *same* recency decay production uses (`[discovery].taste_halflife_days`
    over `feedback_at`), so the harness grades what the live scorer actually computes rather than an
    undecayed shadow of it."""
    profile = (
        taste._deterministic_profile(
            others,
            halflife_days=cfg.discovery.taste_halflife_days,
            chip_weight=cfg.discovery.chip_weight,
        )
        if others else taste.TasteProfile()
    )
    liked_bpms = [r["bpm"] for r in others if r["feedback"] in _POSITIVE and r["bpm"] is not None]
    counts = discover.Counter()
    for row in others:
        for key in discover._unique_norm(discover._candidate_tags(row)):
            counts[key] += 1
    return discover.ScoringContext(
        tag_weights=profile.tag_weights,
        artist_weights=profile.artist_weights,
        bands=discover.dominant_bands_from_bpms(liked_bpms, cfg),
        library_counts=counts,
        neighbor_affinity=discover.build_neighbor_affinity(
            similar_cache or {}, profile.artist_weights,
            min_disliked_seeds=cfg.discovery.graph_min_disliked_seeds,
        ),
        acoustic=discover.build_acoustic_model(others),
        harmonic_bonus=cfg.discovery.harmonic_bonus,
        novelty_bonus=cfg.discovery.novelty_bonus,
        graph_bonus=cfg.discovery.graph_bonus,
        acoustic_bonus=cfg.discovery.acoustic_bonus,
    )


def score_loo(
    rows: list[dict], cfg: Config, similar_cache: dict[str, list[str]] | None = None
) -> list[tuple[int, float]]:
    """Leave-one-out score every rated row against a context/profile built from *all the others*.

    Returns `(feedback, score)` aligned to `rows`. This is the core anti-leakage step: each held-out
    row is scored by the same `discover.score_candidate` production uses, but through a profile +
    context (incl. the graph-affinity map) that has never seen that row."""
    out: list[tuple[int, float]] = []
    for i, held in enumerate(rows):
        ctx = _loo_context(rows[:i] + rows[i + 1:], cfg, similar_cache)
        score = discover.score_candidate(
            tags=discover._candidate_tags(held), artist=held["artist"], bpm=held["bpm"], ctx=ctx,
            features=discover._decode(held.get("audio_features")),
        )
        out.append((held["feedback"], score))
    return out


def ranking_auc(labelled: list[tuple[int, float]]) -> float | None:
    """Rank AUC = P(a random positive out-scores a random negative), ties counting ½.

    Returns None when either class is empty (a single rating, or all-same-sign) — there is nothing
    to separate, so there is no honest number to report. n is tiny, so the O(pos·neg) form is fine
    and exact (no sampling)."""
    pos = [s for fb, s in labelled if fb in _POSITIVE]
    neg = [s for fb, s in labelled if fb in _NEGATIVE]
    if not pos or not neg:
        return None
    wins = 0.0
    for p in pos:
        for n in neg:
            if p > n:
                wins += 1.0
            elif p == n:
                wins += 0.5
    return round(wins / (len(pos) * len(neg)), 4)


def _quantile(sorted_vals: list[float], q: float) -> float:
    """Linear-interpolated quantile of a pre-sorted list (numpy-free)."""
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = q * (len(sorted_vals) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def _pav(labels: list[int]) -> list[float]:
    """Pool-adjacent-violators isotonic fit: monotone non-decreasing P(like) over score-sorted labels."""
    blocks: list[list[float]] = []   # [sum, count]
    for y in labels:
        blocks.append([float(y), 1.0])
        while len(blocks) >= 2 and blocks[-2][0] / blocks[-2][1] > blocks[-1][0] / blocks[-1][1]:
            s2, c2 = blocks.pop()
            s1, c1 = blocks.pop()
            blocks.append([s1 + s2, c1 + c2])
    fitted: list[float] = []
    for total, count in blocks:
        fitted.extend([total / count] * int(count))
    return fitted


def _calibrate(labelled: list[tuple[int, float]]) -> dict:
    """Build the raw-score → percentile (+ isotonic P(like)) calibration from the LOO scores.

    Two monotone artefacts, both coarse on purpose (n≈52 forbids false precision):

      - ``deciles`` — 11 raw-score cut points at the 0/10/…/100th percentiles (the empirical CDF);
        `score_percentile` interpolates within them. Monotone non-decreasing by construction.
      - ``iso`` — a pool-adjacent-violators step function `[[raw_score, p_like], …]`, an *honest
        floor* for P(like) at or above a given score, monotone non-decreasing.
    """
    scores = sorted(s for _, s in labelled)
    cal: dict = {}
    if not scores:
        return cal
    cal["deciles"] = [round(_quantile(scores, k / 10.0), 4) for k in range(11)]
    # Isotonic P(like) over score-sorted labels (positives → 1, negatives → 0).
    by_score = sorted(((s, 1 if fb in _POSITIVE else 0) for fb, s in labelled))
    fitted = _pav([lbl for _, lbl in by_score])
    iso: list[list[float]] = []
    for (raw, _), p in zip(by_score, fitted):
        rp = round(p, 4)
        if not iso or iso[-1][1] != rp:
            iso.append([round(raw, 4), rp])
    cal["iso"] = iso
    return cal


def evaluate_rows(
    rows: list[dict], cfg: Config, similar_cache: dict[str, list[str]] | None = None
) -> dict:
    """The pure back-test: LOO-score `rows`, then compute AUC + calibration. No DB, no LLM.

    Degenerate inputs return gracefully rather than crash: 0 rows → empty result; 1 row or an
    all-same-sign set → `auc=None` (nothing to separate) but a (trivial) calibration still builds."""
    labelled = score_loo(rows, cfg, similar_cache)
    n_pos = sum(1 for fb, _ in labelled if fb in _POSITIVE)
    n_neg = sum(1 for fb, _ in labelled if fb in _NEGATIVE)
    # Roadmap #8 gate: the same LOO scores restricted to the tag-poor rows, so the AUC gain the
    # acoustic term is supposed to deliver *specifically where crowd tags fail* is directly readable
    # alongside the overall number (None when that subset lacks both classes — nothing to separate).
    tag_poor = [lab for row, lab in zip(rows, labelled) if _is_tag_poor(row)]
    return {
        "n": len(rows),
        "n_pos": n_pos,
        "n_neg": n_neg,
        "auc": ranking_auc(labelled),
        "auc_tag_poor": ranking_auc(tag_poor),
        "n_tag_poor": len(tag_poor),
        "n_tag_poor_pos": sum(1 for fb, _ in tag_poor if fb in _POSITIVE),
        "n_tag_poor_neg": sum(1 for fb, _ in tag_poor if fb in _NEGATIVE),
        "calibration": _calibrate(labelled),
        "computed_at": _now_iso(),
    }


def evaluate(conn, cfg: Config) -> dict:
    """Gather the rated tracks and back-test them (read-only; does not persist)."""
    return evaluate_rows(_rated_rows(conn), cfg, discover.load_similar_cache(conn))


def recompute_and_store(db: Database, cfg: Config) -> dict:
    """Recompute the back-test and persist it beside the taste weights. Returns the result.

    Cheap + deterministic, so the worker calls this after every profile rebuild (the same idle seam
    that nulls audition scores) and the manual rebuild endpoint calls it too. Stores the AUC and a
    self-describing calibration blob (with `n`/`computed_at`) in the `settings` k/v table."""
    conn = db.conn()
    result = evaluate(conn, cfg)
    set_setting(conn, AUC_KEY, "" if result["auc"] is None else str(result["auc"]))
    set_setting(conn, CALIBRATION_KEY, json.dumps({
        "computed_at": result["computed_at"],
        "n": result["n"],
        "n_pos": result["n_pos"],
        "n_neg": result["n_neg"],
        "auc": result["auc"],
        # Roadmap #8: the tag-poor-subset AUC + counts, persisted beside the overall number so the
        # dashboard/orchestrator can read the acoustic term's effect where crowd tags are absent.
        "auc_tag_poor": result["auc_tag_poor"],
        "n_tag_poor": result["n_tag_poor"],
        "n_tag_poor_pos": result["n_tag_poor_pos"],
        "n_tag_poor_neg": result["n_tag_poor_neg"],
        **result["calibration"],
    }))
    log.info("back-test: auc=%s over n=%d (%d+/%d-); tag-poor auc=%s over n=%d (%d+/%d-)",
             result["auc"], result["n"], result["n_pos"], result["n_neg"],
             result["auc_tag_poor"], result["n_tag_poor"],
             result["n_tag_poor_pos"], result["n_tag_poor_neg"])
    return result


def load_eval(conn) -> dict:
    """Read the stored back-test for the API/dashboard. Absent → a neutral, has_eval=False shape."""
    raw = get_setting(conn, CALIBRATION_KEY)
    try:
        cal = json.loads(raw) if raw else {}
    except (ValueError, TypeError):
        cal = {}
    auc_raw = get_setting(conn, AUC_KEY)
    try:
        auc = float(auc_raw) if auc_raw not in (None, "") else None
    except (ValueError, TypeError):
        auc = None
    return {
        "has_eval": bool(cal),
        "auc": auc,
        "n": cal.get("n", 0),
        "n_pos": cal.get("n_pos", 0),
        "n_neg": cal.get("n_neg", 0),
        # Roadmap #8 tag-poor-subset gate (absent in pre-#8 stored blobs → None/0, back-compatible).
        "auc_tag_poor": cal.get("auc_tag_poor"),
        "n_tag_poor": cal.get("n_tag_poor", 0),
        "n_tag_poor_pos": cal.get("n_tag_poor_pos", 0),
        "n_tag_poor_neg": cal.get("n_tag_poor_neg", 0),
        "computed_at": cal.get("computed_at"),
        "calibration": cal,
    }


# ---- display helpers (percentile → human label) ----------------------------


def score_percentile(score: float | None, calibration: dict | None) -> float | None:
    """Map a raw `candidate_score` to its percentile in the rated distribution via the deciles.

    Returns None when there is no calibration yet (caller falls back to the raw score). Coarse by
    design — interpolated between decile cut points, so it never implies more precision than n≈52
    can support."""
    if score is None or not calibration:
        return None
    deciles = calibration.get("deciles")
    if not deciles or len(deciles) < 2:
        return None
    if score <= deciles[0]:
        return 0.0
    if score >= deciles[-1]:
        return 100.0
    for k in range(1, len(deciles)):
        if score <= deciles[k]:
            lo, hi = deciles[k - 1], deciles[k]
            frac = 0.0 if hi <= lo else (score - lo) / (hi - lo)
            return round((k - 1 + frac) * 10.0, 1)
    return 100.0


def score_label(score: float | None, calibration: dict | None) -> str | None:
    """A decile-style human label for a raw score ("≈ top-decile match"), or None if uncalibrated.

    Bucketed to tens — never a false-precision percentage. Used by the API to enrich `score_why`."""
    pct = score_percentile(score, calibration)
    if pct is None:
        return None
    decile = int(pct // 10)
    if decile >= 9:
        return "≈ top-decile match"
    if pct >= 50:
        return f"≈ top {100 - decile * 10}% match"
    return "≈ lower half"
