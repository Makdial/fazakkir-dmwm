"""Automatic translation of blog articles.

An article is parsed into blocks (see :mod:`blog.rendering`). Every piece of text
is translated: the title, the summary, headings, paragraphs, list items, quotes
and picture captions. Code blocks, pictures and rules are kept exactly as they
were written. The pieces are sent in batches to the first provider that answers:

1. the AI chat providers that the Ask assistant uses. They handle Wolof, and
   they keep Markdown and religious terms intact;
2. Google Cloud Translation (GOOGLE_TRANSLATE_API_KEY or GOOGLE_API_KEY);
3. LibreTranslate (LIBRETRANSLATE_URL or LIBRETRANSLATE_API_KEY);
4. MyMemory, a free service with no key and a small size limit per request.

The three machine-translation services do not offer Wolof, so Wolof text is only
produced by the AI providers.
"""
from __future__ import annotations

import logging
import os
import re
from functools import partial

import httpx

from knowledge.answer import ChatProvider, all_providers

from . import rendering

logger = logging.getLogger(__name__)

TIMEOUT = httpx.Timeout(45.0, connect=10.0)
BATCH_CHARS = 4000
BATCH_ITEMS = 40
MT_LANGUAGES = {"en", "fr", "ar", "es", "it"}
MYMEMORY_BYTES = 400
LANGUAGE_NAMES = {
    "en": "English",
    "fr": "French",
    "ar": "Modern Standard Arabic",
    "wo": "Wolof, as spoken in Senegal",
    "es": "Spanish",
    "it": "Italian",
}
_MARKER = re.compile(r"^\[\[(\d+)\]\][ \t]*$", re.MULTILINE)


class TranslationError(Exception):
    """No provider could translate the text."""


class _Unavailable(Exception):
    """A provider is not configured, so it is skipped without an error."""


def _slots(blocks: list[rendering.Block]):
    """Every (holder, key) pair whose value is text that needs translating."""
    for block in blocks:
        if block.kind in ("paragraph", "heading", "image"):
            yield block, "text"
        elif block.kind == "list":
            for index in range(len(block.items)):
                yield block.items, index
        elif block.kind == "quote":
            yield from _slots(block.children)


def _read(slot):
    holder, key = slot
    return holder[key] if isinstance(holder, list) else getattr(holder, key)


def _write(slot, value):
    holder, key = slot
    if isinstance(holder, list):
        holder[key] = value
    else:
        setattr(holder, key, value)


def _batches(texts: list[str], indexes: list[int]):
    batch: list[int] = []
    size = 0
    for index in indexes:
        length = len(texts[index])
        if batch and (size + length > BATCH_CHARS or len(batch) >= BATCH_ITEMS):
            yield batch
            batch, size = [], 0
        batch.append(index)
        size += length
    if batch:
        yield batch


def _ask(provider: ChatProvider, system: str, user: str) -> str:
    try:
        if provider.kind == "anthropic":
            response = httpx.post(
                provider.url,
                headers={
                    "x-api-key": provider.key,
                    "anthropic-version": "2023-06-01",
                    "Content-Type": "application/json",
                },
                json={
                    "model": provider.model,
                    "max_tokens": 4096,
                    "system": system,
                    "messages": [{"role": "user", "content": user}],
                    "temperature": 0.2,
                },
                timeout=TIMEOUT,
            )
        else:
            response = httpx.post(
                provider.url,
                headers={
                    "Authorization": f"Bearer {provider.key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": provider.model,
                    "temperature": 0.2,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                },
                timeout=TIMEOUT,
            )
    except httpx.HTTPError as exc:
        raise TranslationError(f"{provider.name} could not be reached") from exc

    if response.status_code != 200:
        raise TranslationError(f"{provider.name} answered HTTP {response.status_code}")
    try:
        payload = response.json()
        if provider.kind == "anthropic":
            return "".join(
                item.get("text", "")
                for item in payload.get("content") or []
                if item.get("type") == "text"
            )
        return payload["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise TranslationError(f"{provider.name} returned an unreadable answer") from exc


def _parse_marked(answer: str, count: int, name: str) -> list[str]:
    matches = list(_MARKER.finditer(answer or ""))
    found: dict[int, str] = {}
    for position, match in enumerate(matches):
        end = matches[position + 1].start() if position + 1 < len(matches) else len(answer)
        found[int(match.group(1))] = answer[match.end():end].strip()
    results = [found.get(number, "") for number in range(1, count + 1)]
    if not all(results):
        raise TranslationError(f"{name} left some parts untranslated")
    return results


def _llm_translate(provider: ChatProvider, texts: list[str], source: str, target: str) -> list[str]:
    system = (
        f"You translate articles for an Islamic knowledge website from "
        f"{LANGUAGE_NAMES.get(source, source)} into {LANGUAGE_NAMES.get(target, target)}. "
        "The text comes in numbered parts marked [[1]], [[2]] and so on. "
        "Translate every part faithfully and naturally, keeping its meaning, tone and line breaks. "
        "Keep each marker exactly as written, once, in the same order. "
        "Keep Markdown symbols (#, *, -, >, [ ], ( ), line breaks), web addresses, numbers and "
        "names unchanged. Keep Arabic phrases and Quran or hadith references as they are, "
        "and transliterate Arabic terms where the target language does so. "
        "Add no notes or explanations. Return only the translated parts with their markers."
    )
    user = "\n".join(f"[[{number}]]\n{text}" for number, text in enumerate(texts, 1))
    return _parse_marked(_ask(provider, system, user), len(texts), provider.name)


def _google(texts: list[str], source: str, target: str) -> list[str]:
    key = (
        os.environ.get("GOOGLE_TRANSLATE_API_KEY", "").strip()
        or os.environ.get("GOOGLE_API_KEY", "").strip()
    )
    if not key:
        raise _Unavailable
    response = httpx.post(
        "https://translation.googleapis.com/language/translate/v2",
        params={"key": key},
        json={"q": texts, "source": source, "target": target, "format": "text"},
        timeout=TIMEOUT,
    )
    if response.status_code != 200:
        raise TranslationError(f"Google Translate answered HTTP {response.status_code}")
    return [item["translatedText"] for item in response.json()["data"]["translations"]]


def _libretranslate(texts: list[str], source: str, target: str) -> list[str]:
    url = os.environ.get("LIBRETRANSLATE_URL", "").strip()
    key = os.environ.get("LIBRETRANSLATE_API_KEY", "").strip()
    if not (url or key):
        raise _Unavailable
    results = []
    for text in texts:
        payload = {"q": text, "source": source, "target": target, "format": "text"}
        if key:
            payload["api_key"] = key
        response = httpx.post(url or "https://libretranslate.com/translate", json=payload, timeout=TIMEOUT)
        if response.status_code != 200:
            raise TranslationError(f"LibreTranslate answered HTTP {response.status_code}")
        results.append(response.json()["translatedText"])
    return results


def _pieces(line: str) -> list[str]:
    """Split a line into word groups that each fit one MyMemory request."""
    pieces: list[str] = []
    current = ""
    for word in line.split(" "):
        candidate = f"{current} {word}" if current else word
        if current and len(candidate.encode("utf-8")) > MYMEMORY_BYTES:
            pieces.append(current)
            current = word
        else:
            current = candidate
    if current:
        pieces.append(current)
    return pieces


def _mymemory_call(text: str, source: str, target: str) -> str:
    response = httpx.get(
        "https://api.mymemory.translated.net/get",
        params={"q": text, "langpair": f"{source}|{target}"},
        timeout=TIMEOUT,
    )
    if response.status_code != 200:
        raise TranslationError(f"MyMemory answered HTTP {response.status_code}")
    data = response.json()
    if str(data.get("responseStatus")) != "200":
        raise TranslationError("MyMemory refused the request")
    candidate = (data.get("responseData") or {}).get("translatedText") or ""
    if not candidate or "MYMEMORY WARNING" in candidate.upper():
        raise TranslationError("MyMemory's daily limit was reached")
    return candidate


def _mymemory(texts: list[str], source: str, target: str) -> list[str]:
    results = []
    for text in texts:
        lines = []
        for line in text.split("\n"):
            if not line.strip():
                lines.append("")
                continue
            parts = [_mymemory_call(piece, source, target) for piece in _pieces(line.strip())]
            lines.append(" ".join(parts))
        results.append("\n".join(lines))
    return results


def _providers(source: str, target: str):
    for provider in all_providers():
        yield f"ai:{provider.name}", partial(_llm_translate, provider)
    if source in MT_LANGUAGES and target in MT_LANGUAGES:
        yield "google", _google
        yield "libretranslate", _libretranslate
        yield "mymemory", _mymemory


def _translate_batch(texts: list[str], source: str, target: str) -> tuple[list[str], str]:
    problems: list[str] = []
    for name, call in _providers(source, target):
        try:
            return call(texts, source, target), name
        except _Unavailable:
            continue
        except Exception as exc:  # noqa: BLE001 - any failure moves on to the next provider
            logger.warning("Blog translation with %s failed: %s", name, exc)
            problems.append(f"{name}: {exc}")
    if problems:
        raise TranslationError("; ".join(problems)[:400])
    raise TranslationError("No translation service is configured.")


def translate_texts(texts: list[str], source: str, target: str) -> tuple[list[str], str]:
    """Translate each text. Blank texts are returned unchanged.

    Returns the translations, in order, and the names of the providers used.
    """
    results = list(texts)
    used: list[str] = []
    indexes = [index for index, text in enumerate(texts) if text.strip()]
    for batch in _batches(texts, indexes):
        values, name = _translate_batch([texts[index] for index in batch], source, target)
        for index, value in zip(batch, values):
            results[index] = value
        if name not in used:
            used.append(name)
    return results, ", ".join(used)


def translate_article(title: str, excerpt: str, body: str, source: str, target: str) -> dict:
    """Translate an article's title, summary and Markdown body into ``target``."""
    blocks = rendering.parse(body)
    slots = list(_slots(blocks))
    texts = [title, excerpt] + [_read(slot) for slot in slots]
    translated, provider = translate_texts(texts, source, target)
    for slot, value in zip(slots, translated[2:]):
        _write(slot, value)
    return {
        "title": translated[0].strip()[:200],
        "excerpt": translated[1].strip()[:300],
        "body": rendering.to_markdown(blocks),
        "provider": provider[:80],
    }
