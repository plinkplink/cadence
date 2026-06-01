"""Dedup — catch a re-ingested duplicate by cleaned artist+title (§8 P2, deferred follow-up).

Exact youtube_id dedup already happens at enqueue (§6). This is the *content* layer: two
different uploads of the same song land under different ids but, once the librarian has
cleaned their tags, normalise to the same artist+title. We key on that.

v1 is the cheap "title-path" the spec calls easy: a normalised-exact key over cleaned tags.
Because tag cleanup has already stripped the channel noise ("(Official Video)", "[HD]",
view counts) that made copies differ, normalised-exact already behaves like a fuzzy match
on the raw titles. Chromaprint fingerprinting (needs the `fpcalc` binary) and rapidfuzz
near-matching are the deferred harder paths — see PASSDOWN.

The key is stored in the frozen-schema `fingerprint` column (its purpose is dedup); a
non-null `fingerprint` is also the idempotency flag — dedup has run for that track. A
collision marks the *later* copy `status='duplicate'`, which keeps the earliest ingest as
the canonical `ready` track and (per Phase 4) excludes the duplicate from device sync.
"""

from __future__ import annotations

import re
import unicodedata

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
