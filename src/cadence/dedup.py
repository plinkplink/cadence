"""Dedup — catch a re-ingested duplicate by cleaned tags, then fuzzy tags, then audio (§8 P2).

Exact youtube_id dedup already happens at enqueue (§6). This is the *content* layer: two
different uploads of the same song land under different ids but are, once cleaned, the same
recording. Three escalating tiers, in order of confidence:

  1. **Exact normalized tag key** (`dedup_key`/`find_duplicate`) — the cheap "title-path" the
     spec calls easy. Tag cleanup has already stripped channel noise ("(Official Video)",
     "[HD]", view counts), so normalised-exact already behaves like a fuzzy match on raw
     titles. A collision → auto-demote the later copy (highest confidence, unchanged behaviour).
  2. **rapidfuzz near-match over the same key** (`find_fuzzy_duplicate`) — catches the residue
     tier 1 misses: "Song (Remastered 2011)" vs "Song", a stray word, minor punctuation the
     normaliser keeps. Pure-python, always available. This is the *weakest* signal (tags only,
     no audio), so a hit is **flagged for review** — recorded in `dup_review`, NOT auto-demoted.
     A false positive here would silently pull a track off the device, which is too costly to
     risk on a tag guess; a human confirms.
  3. **Chromaprint acoustic match** (`fpcalc_fingerprint`/`find_acoustic_duplicate`) — the real
     acoustic path. Needs the `fpcalc` binary (a static build in ~/.local/bin alongside ffmpeg,
     from acoustid.org). It compares the actual audio, so a hit above a high bit-match threshold
     is real proof of the same recording → auto-demote. When `fpcalc` is absent or the clip is
     too short to fingerprint, this tier no-ops and dedup degrades to exactly tiers 1+2.

Column layout (both additive; the frozen `fingerprint` column is untouched in meaning): the
exact tag key stays in `fingerprint` — it remains the dedup **done-flag** (`fingerprint IS NULL`
⇒ dedup hasn't run) and the exact-match index. The acoustic print gets its own
`acoustid_fingerprint` column (raw Chromaprint uint32s, base64-packed) rather than overloading
`fingerprint`: an acoustic print can't be exact-`WHERE`-matched (it needs fuzzy bit comparison),
and keeping the two separate preserves the exact-match SQL, the rename-uniqueness check in app.py,
and the done-flag semantics all at once. A tier-1/3 collision marks the *later* copy
`status='duplicate'` (kept off device sync, which is ready-only); a tier-2 near-match just sets
`dup_review` and stays `ready`.
"""

from __future__ import annotations

import base64
import logging
import re
import shutil
import struct
import subprocess
import unicodedata

from rapidfuzz import fuzz

log = logging.getLogger(__name__)

# Drop a trailing "feat./ft./featuring ..." clause — collaborators are tagged
# inconsistently across uploads and shouldn't split a song from itself. "with" is
# deliberately excluded: it's a common title word ("Gone with the Wind") and would mangle.
_FEAT = re.compile(r"\s*[\(\[]?\b(feat|ft|featuring)\b\.?.*$", re.IGNORECASE)
_NONWORD = re.compile(r"[^a-z0-9]+")
_KEY_SEP = "\x1f"  # unit separator: can't occur in a normalised (alnum-only) field


def dedup_key(artist: str | None, title: str | None) -> str:
    """A stable content key from cleaned tags: normalised `artist`<US>`title`."""
    return f"{_normalize(artist)}{_KEY_SEP}{_normalize(title)}"


def _normalize(s: str | None) -> str:
    """Fold accents, lowercase, strip feat-clutter and punctuation, collapse whitespace."""
    s = unicodedata.normalize("NFKD", s or "")
    s = s.encode("ascii", "ignore").decode("ascii").lower()
    s = _FEAT.sub("", s)
    s = _NONWORD.sub(" ", s)
    return " ".join(s.split())


def find_duplicate(conn, track_id: int, key: str) -> int | None:
    """Return the id of an earlier `ready` track sharing `key`, or None.

    `id < track_id` makes the earliest ingest canonical; restricting to `status='ready'`
    means we never point a new duplicate at an already-demoted one (the chain collapses to
    the original). Self is excluded both by the id bound and by it not yet being written.
    """
    row = conn.execute(
        "SELECT id FROM tracks "
        "WHERE fingerprint = ? AND id < ? AND status = 'ready' "
        "ORDER BY id LIMIT 1",
        (key, track_id),
    ).fetchone()
    return row["id"] if row else None


# --- Tier 2: rapidfuzz near-match over cleaned tags --------------------------------------

def _fuzz_key(artist: str | None, title: str | None) -> str:
    """A human-readable normalized "artist title" for fuzzy scoring (space-joined, no US sep).

    Same normalisation as `dedup_key` (accent-fold, lowercase, strip feat/punct) so the fuzzy
    layer judges the *same* cleaned text tier 1 does — it just scores similarity instead of
    requiring equality. Empty artist or title yields "" so an unnamed row can never match.
    """
    a, t = _normalize(artist), _normalize(title)
    return f"{a} {t}".strip() if a and t else ""


def fuzzy_ratio(a_artist, a_title, b_artist, b_title) -> float:
    """Similarity in [0, 100] of two (artist, title) pairs on their normalized keys.

    `WRatio` handles word reorder + partial overlap ("Song (Remastered)" vs "Song"), which is
    exactly the residue exact-key equality misses. 0 when either side is unnamed.
    """
    ka, kb = _fuzz_key(a_artist, a_title), _fuzz_key(b_artist, b_title)
    if not ka or not kb:
        return 0.0
    return float(fuzz.WRatio(ka, kb))


def find_fuzzy_duplicate(conn, track_id, artist, title, *, threshold) -> int | None:
    """Return the id of the closest earlier `ready` track whose tags fuzzy-match, or None.

    Backward-only (`id <`) and `ready`-only, mirroring `find_duplicate` so the earliest ingest
    stays canonical and a chain never points at an already-demoted row. Returns the *earliest*
    row scoring `>= threshold` (same canonical-earliest rule as the exact/acoustic tiers), not
    the single best — the row order is id-ascending, so the first hit is the earliest. This is
    used to *flag* (`dup_review`), never to demote — a tags-only guess is too weak to desync.
    """
    my_key = _fuzz_key(artist, title)
    if not my_key:
        return None
    for row in conn.execute(
        "SELECT id, artist, title FROM tracks "
        "WHERE id < ? AND status = 'ready' ORDER BY id",
        (track_id,),
    ):
        if fuzzy_ratio(artist, title, row["artist"], row["title"]) >= threshold:
            return row["id"]
    return None


# --- Tier 3: Chromaprint acoustic fingerprint (needs the `fpcalc` binary) -----------------

_FPCALC = "fpcalc"          # resolved on PATH, like ffmpeg (static build in ~/.local/bin)
_MAX_OFFSET = 40            # frames of slack when aligning two prints (~5s at ~8 frames/s):
                            # absorbs leading-silence / trim differences between re-uploads
_MIN_OVERLAP = 20          # require this many aligned frames or the score is untrustworthy


def fpcalc_available() -> bool:
    """True iff the `fpcalc` binary is on PATH (the acoustic tier no-ops when it isn't)."""
    return shutil.which(_FPCALC) is not None


def fpcalc_fingerprint(path, *, length_sec: int = 120) -> list[int] | None:
    """Raw Chromaprint fingerprint (list of uint32s) for `path`, or None.

    None — never an exception — on every "can't fingerprint" case so the caller degrades to the
    tag tiers: `fpcalc` absent, a clip too short to fingerprint (Chromaprint needs a few
    seconds; it prints "Empty fingerprint"), or any subprocess/parse failure. `-length` bounds
    both the print size and the runtime; `-raw` gives directly-comparable integers.
    """
    if not fpcalc_available():
        return None
    try:
        proc = subprocess.run(
            [_FPCALC, "-raw", "-plain", "-length", str(length_sec), str(path)],
            capture_output=True, text=True, timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("fpcalc failed on %s: %s", path, e)
        return None
    out = proc.stdout.strip()
    if proc.returncode != 0 or not out:
        # returncode 2 + "Empty fingerprint" on stderr for too-short clips — a terminal "no
        # print exists", not a transient error; treat as None and let tag dedup carry it.
        return None
    try:
        return [int(x) & 0xFFFFFFFF for x in out.split(",") if x]
    except ValueError:
        log.warning("fpcalc produced unparseable output on %s: %r", path, out[:80])
        return None


def encode_fp(ints: list[int]) -> str:
    """Pack a raw fingerprint into a compact base64 string for storage (little-endian uint32s)."""
    return base64.b64encode(struct.pack(f"<{len(ints)}I", *ints)).decode("ascii")


def decode_fp(s: str | None) -> list[int]:
    """Inverse of `encode_fp`; [] for a NULL/empty column so callers can treat it uniformly."""
    if not s:
        return []
    raw = base64.b64decode(s)
    return list(struct.unpack(f"<{len(raw) // 4}I", raw))


def fingerprint_similarity(a: list[int], b: list[int]) -> float:
    """Best bit-match fraction in [0, 1] of two raw fingerprints over a bounded offset search.

    Chromaprint frames are 32-bit; identical audio ⇒ identical ints ⇒ 1.0, unrelated audio ⇒
    ~0.5 (random bits). Two re-uploads of one song differ by codec noise + a small time offset,
    so we slide `b` against `a` within ±`_MAX_OFFSET` frames and take the best aligned score —
    without the offset search a few frames of leading silence tanks a true match (verified).
    """
    if not a or not b:
        return 0.0
    best = 0.0
    for off in range(-_MAX_OFFSET, _MAX_OFFSET + 1):
        xa, xb = (a[off:], b) if off >= 0 else (a, b[-off:])
        n = min(len(xa), len(xb))
        if n < _MIN_OVERLAP:
            continue
        bits = sum((xa[i] ^ xb[i]).bit_count() for i in range(n))
        score = 1.0 - bits / (32.0 * n)
        if score > best:
            best = score
    return best


def find_acoustic_duplicate(conn, track_id, fp: list[int], *, threshold) -> int | None:
    """Return the id of the earliest earlier `ready` track whose stored print matches `fp`.

    Backward-only + `ready`-only (same canonical-earliest rule as the tag tiers). Only compares
    rows that actually have an `acoustid_fingerprint` (pre-fpcalc-install tracks simply don't
    participate — documented degradation, not a bug). A match `>= threshold` is audio proof, so
    the worker auto-demotes on it.
    """
    if not fp:
        return None
    for row in conn.execute(
        "SELECT id, acoustid_fingerprint FROM tracks "
        "WHERE id < ? AND status = 'ready' AND acoustid_fingerprint IS NOT NULL "
        "ORDER BY id",
        (track_id,),
    ):
        if fingerprint_similarity(fp, decode_fp(row["acoustid_fingerprint"])) >= threshold:
            return row["id"]
    return None
