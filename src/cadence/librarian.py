"""The LLM librarian — turn a raw YouTube title into clean, structured tags (§8 P2, §11).

Calls the OpenAI-compatible Ollama endpoint over the LAN (§3) and **enforces structured
output**: the model is asked for a JSON object, which we validate against `TagSet` (Pydantic)
and retry on parse/validation failure. We never regex the model's prose (§11).

Tag *embedding* (mutagen) lives here too: one container-agnostic `write_tags` covers
opus/m4a/mp3 — "ID3" in the spec is loose for "embed tags in the file".

The HTTP call is factored behind an injectable `chat` callable so the gate test can drive
the validate-and-retry logic deterministically without a live Ollama.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable

import httpx
import mutagen
from pydantic import BaseModel, ValidationError

from .config import Config
from .pipeline import PipelineError


class LLMError(PipelineError):
    """LLM call failed (transport, bad response shape, or unparseable after retries)."""


class TagValidationError(LLMError):
    """The model answered but couldn't produce schema-valid tags after every retry.

    Distinct from a transport/shape `LLMError`: this failure is *deterministic* (the title
    genuinely can't be parsed into artist+title, e.g. a bare/non-music title), so retrying it
    every idle pass just burns the LLM. The worker treats it as terminal and falls back to
    placeholder tags rather than re-queuing the track forever (see worker._enrich)."""


class TagSet(BaseModel):
    artist: str
    title: str
    album: str | None = None
    year: int | None = None


class Characterization(BaseModel):
    """R2 descriptive attributes inferred by the LLM (genre/subgenre/mood) plus chips distilled
    from the user's free-text `notes`. All fields optional — the model returns null/[] when it
    genuinely can't tell, never a guess (mirrors TagSet's null discipline)."""

    genre: str | None = None
    subgenre: str | None = None
    mood: str | None = None
    reason_tags: list[str] = []


class TasteProfile(BaseModel):
    """R4a taste profile: the LLM's read of what the listener likes, in two parts.

    `profile_md` is human-readable prose (shown read-only in the dashboard). `tag_weights` and
    `artist_weights` are the structured signal R4b's `candidate_score` sums over: a signed weight
    in roughly [-1, 1] per normalized (lowercased) tag/subgenre/genre/mood token and per artist
    name — positive = surface more, negative = avoid. Keys are free-form (the model invents them
    from the rated tracks); `taste.build_profile` clamps the values and lowercases the keys so the
    scorer can look them up against a candidate's own tags/artist. All optional: an empty profile
    (no ratings yet) is valid and scores everything neutrally."""

    profile_md: str = ""
    tag_weights: dict[str, float] = {}
    artist_weights: dict[str, float] = {}


# A chat function maps (messages, cfg) -> the assistant's raw text content.
ChatFn = Callable[[list[dict], Config], str]

_SYSTEM = (
    "You are a meticulous music librarian. Given the raw title of a YouTube audio track, "
    "extract clean metadata. Strip channel noise like '(Official Video)', '[HD]', "
    "'Lyrics', 'ft.'-clutter, view counts, and emoji. Respond with ONLY a JSON object "
    'with keys: "artist" (string), "title" (string), "album" (string or null), '
    '"year" (integer or null). Use null when a field is genuinely unknown — never guess.'
)


_CHARACTERIZE_SYSTEM = (
    "You are a music taxonomist. Given a track's metadata (and optionally the listener's own "
    "notes), describe it. Respond with ONLY a JSON object with keys: "
    '"genre" (broad family, e.g. "electronic", or null), '
    '"subgenre" (specific style, e.g. "drum and bass", "industrial techno", or null), '
    '"mood" (one or two words, e.g. "dark, driving", or null), and '
    '"reason_tags" (array of short chips DISTILLED FROM THE LISTENER NOTES ONLY; '
    "[] if no notes are given). "
    "For reason_tags, PREFER these canonical chips whenever one fits the note's meaning: "
    "too_repetitive, too_poppy, too_mellow (too calm / low-energy / not enough drive), "
    "too_harsh (too aggressive / abrasive), buildup_too_long, great_highs, not_for_running. "
    'When the note clearly criticises or praises ONE specific named tag or genre of the track, '
    'emit a tag-targeted chip instead: "tag:-<tag>" if the note dislikes that tag (e.g. a note '
    'complaining it sounds like a film score → "tag:-soundtrack") or "tag:+<tag>" if the note wants '
    'more of it (e.g. "tag:+neurofunk"); use the tag name verbatim from the note, lowercased. '
    "If nothing above fits, you may use a short freeform snake_case tag. "
    "Use null/[] when genuinely unknown — never guess. Do not invent reason_tags from the title."
)


_TASTE_SYSTEM = (
    "You are a music-taste analyst. Given a digest of the tracks a listener has rated — loved (🔥), "
    "liked (👍), or disliked (👎), with their genres, sub-genres, moods, crowd tags, and the "
    "listener's own notes — write their taste profile. Respond with ONLY a JSON object with keys: "
    '"profile_md" (a short markdown prose summary, 2-4 sentences, of what they gravitate toward and '
    "what to avoid — write it for the listener to read), "
    '"tag_weights" (object mapping a lowercase genre/sub-genre/mood/crowd-tag token to a signed '
    "weight from -1.0 to 1.0: positive for tags on loved/liked tracks, negative for tags on "
    'disliked ones), and "artist_weights" (same, but mapping lowercase artist names to weights). '
    "Weight by strength: a loved track counts about double a liked one; a disliked track is "
    "negative. Only include tokens you actually saw in the digest — never invent genres or artists. "
    "Return {} for a weights object if there is nothing to put in it."
)


def _taste_prompt(digest: str) -> str:
    return (
        "Here is the listener's rating history. Each line is one rated track.\n\n"
        f"{digest}\n\n"
        "Return the JSON object describing their taste."
    )


def _user_prompt(raw_title: str, channel: str | None = None) -> str:
    lines = [f"Raw YouTube title:\n{raw_title}"]
    if channel:
        lines.append(
            f"Uploading channel (a HINT for the artist — often the artist, but may be noise "
            f'like a label or "<Artist> - Topic"; ignore it if it does not fit): {channel}'
        )
    lines.append("Return the JSON object.")
    return "\n\n".join(lines)


def _characterize_prompt(
    raw_title: str,
    artist: str | None,
    title: str | None,
    channel: str | None,
    notes: str | None,
) -> str:
    lines = []
    if artist or title:
        lines.append(f"Artist: {artist or '?'}\nTitle: {title or '?'}")
    lines.append(f"Raw YouTube title: {raw_title}")
    if channel:
        lines.append(f"Uploading channel (hint): {channel}")
    if notes:
        lines.append(
            "Listener notes (distill these into reason_tags — they are the ONLY source for "
            f"reason_tags):\n{notes}"
        )
    lines.append("Return the JSON object.")
    return "\n\n".join(lines)


def _validate_retry(
    messages: list[dict],
    model_cls: type[BaseModel],
    cfg: Config,
    chat: ChatFn,
    retries: int,
    what: str,
) -> BaseModel:
    """Drive an LLM call to a schema-valid `model_cls`, feeding bad replies back and retrying.

    Shared by `clean_tags` and `characterize`: never regex the prose — validate against the
    Pydantic model and re-ask on failure. Raises `TagValidationError` once every attempt is spent
    (a *deterministic* failure the worker treats as terminal). `messages` is mutated in place.
    """
    last_err: Exception | None = None
    for _ in range(retries + 1):
        content = chat(messages, cfg)
        try:
            return model_cls.model_validate_json(content)
        except (ValidationError, ValueError) as e:
            last_err = e
            # Feed the bad reply back and ask again — structured retry, not prose-scraping.
            messages.append({"role": "assistant", "content": content})
            messages.append({
                "role": "user",
                "content": "That was not a valid JSON object matching the schema. "
                           "Reply with ONLY the JSON object, nothing else.",
            })

    raise TagValidationError(
        f"{what} failed schema validation after {retries + 1} attempts: {last_err}"
    )


def clean_tags(
    raw_title: str,
    cfg: Config,
    *,
    chat: ChatFn | None = None,
    retries: int = 2,
    channel: str | None = None,
    system_prompt: str | None = None,
) -> TagSet:
    """raw_title (+ optional channel hint) -> validated TagSet via the LLM, retrying on failure.

    `system_prompt` overrides the built-in `_SYSTEM` librarian instructions (the dashboard lets
    the user edit it; the worker loads the edited value from `settings` and passes it through).
    `None` falls back to `_SYSTEM`, so a fresh install / unmodified prompt behaves as before.
    """
    chat = chat or _ollama_chat
    messages = [
        {"role": "system", "content": system_prompt or _SYSTEM},
        {"role": "user", "content": _user_prompt(raw_title, channel)},
    ]
    result = _validate_retry(messages, TagSet, cfg, chat, retries, "tag cleanup")
    assert isinstance(result, TagSet)  # narrow for type-checkers; _validate_retry returns model_cls
    return result


def characterize(
    raw_title: str,
    cfg: Config,
    *,
    artist: str | None = None,
    title: str | None = None,
    channel: str | None = None,
    notes: str | None = None,
    chat: ChatFn | None = None,
    retries: int = 2,
    system_prompt: str | None = None,
) -> Characterization:
    """Infer genre/subgenre/mood and distill the listener's `notes` into `reason_tags`.

    Same Ollama structured-output + validate-retry contract as `clean_tags` (R2). `reason_tags`
    is populated only when `notes` is given (the chips are distilled from that prose, never the
    title). A deterministic schema failure raises `TagValidationError`, which the worker treats
    as terminal (marks the track characterized with nulls rather than re-asking forever).
    """
    chat = chat or _ollama_chat
    messages = [
        {"role": "system", "content": system_prompt or _CHARACTERIZE_SYSTEM},
        {"role": "user", "content": _characterize_prompt(raw_title, artist, title, channel, notes)},
    ]
    result = _validate_retry(messages, Characterization, cfg, chat, retries, "characterization")
    assert isinstance(result, Characterization)
    return result


def summarize_taste(
    digest: str,
    cfg: Config,
    *,
    chat: ChatFn | None = None,
    retries: int = 2,
) -> TasteProfile:
    """Turn a digest of rated tracks into a `TasteProfile` (prose + signed weights), via the LLM.

    Same Ollama structured-output + validate-retry contract as `clean_tags`/`characterize` (R4a).
    A deterministic schema failure raises `TagValidationError` and a transport failure raises
    `LLMError`; `taste.build_profile` catches both and falls back to a deterministic aggregation,
    so a profile always exists even with Ollama down (the deterministic floor).
    """
    chat = chat or _ollama_chat
    messages = [
        {"role": "system", "content": _TASTE_SYSTEM},
        {"role": "user", "content": _taste_prompt(digest)},
    ]
    result = _validate_retry(messages, TasteProfile, cfg, chat, retries, "taste profile")
    assert isinstance(result, TasteProfile)
    return result


def _ollama_chat(messages: list[dict], cfg: Config) -> str:
    """Default chat backend: one synchronous POST to Ollama's OpenAI-compatible endpoint."""
    headers = {}
    if cfg.llm.gateway_token:
        headers["Authorization"] = f"Bearer {cfg.llm.gateway_token}"
    payload = {
        "model": cfg.llm.model,
        "messages": messages,
        "response_format": {"type": "json_object"},
        "temperature": 0,
        "stream": False,
    }
    url = cfg.llm.base_url.rstrip("/") + "/chat/completions"
    try:
        # Generous: a cold local model can spend tens of seconds loading into VRAM before
        # the first token. The librarian call is infrequent and runs on the serial worker.
        resp = httpx.post(url, json=payload, headers=headers, timeout=180.0)
        resp.raise_for_status()
    except httpx.HTTPError as e:
        raise LLMError(f"Ollama request failed: {e}") from e
    try:
        return resp.json()["choices"][0]["message"]["content"]
    except (KeyError, IndexError, ValueError) as e:
        raise LLMError(f"unexpected Ollama response shape: {e}") from e


def write_tags(path, tags: TagSet) -> None:
    """Embed cleaned tags into the audio file, container-agnostic (opus/m4a/mp3).

    Idempotent: overwrites the same keys on re-run. Values are written as lists, which all
    of mutagen's Vorbis/MP4/ID3 backends accept.
    """
    audio = mutagen.File(str(path), easy=True)
    if audio is None:
        raise PipelineError(f"mutagen could not open {path} for tagging")
    if audio.tags is None:
        with contextlib.suppress(Exception):  # some formats auto-create on first __setitem__
            audio.add_tags()

    audio["artist"] = [tags.artist]
    audio["title"] = [tags.title]
    if tags.album:
        audio["album"] = [tags.album]
    if tags.year:
        audio["date"] = [str(tags.year)]
    audio.save()
