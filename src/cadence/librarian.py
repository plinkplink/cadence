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

from typing import Callable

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


# A chat function maps (messages, cfg) -> the assistant's raw text content.
ChatFn = Callable[[list[dict], Config], str]

_SYSTEM = (
    "You are a meticulous music librarian. Given the raw title of a YouTube audio track, "
    "extract clean metadata. Strip channel noise like '(Official Video)', '[HD]', "
    "'Lyrics', 'ft.'-clutter, view counts, and emoji. Respond with ONLY a JSON object "
    'with keys: "artist" (string), "title" (string), "album" (string or null), '
    '"year" (integer or null). Use null when a field is genuinely unknown — never guess.'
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

    last_err: Exception | None = None
    for _ in range(retries + 1):
        content = chat(messages, cfg)
        try:
            return TagSet.model_validate_json(content)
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
        f"tag cleanup failed schema validation after {retries + 1} attempts: {last_err}"
    )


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
        try:
            audio.add_tags()
        except Exception:  # some formats auto-create on first __setitem__
            pass

    audio["artist"] = [tags.artist]
    audio["title"] = [tags.title]
    if tags.album:
        audio["album"] = [tags.album]
    if tags.year:
        audio["date"] = [str(tags.year)]
    audio.save()
