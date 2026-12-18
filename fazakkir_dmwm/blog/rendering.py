"""Safe rendering and text helpers for blog articles.

Articles are written in a small Markdown subset: headings, paragraphs, bold and
italic text, links, bulleted and numbered lists, quotes, code, pictures and
horizontal rules. The text is parsed into blocks first, so the same structure
can be rendered as HTML, or written back as Markdown after translation.

Every piece of author text is HTML-escaped before any tag is added, and only the
tags produced here are emitted. Links are limited to web, e-mail and same-site
addresses, and pictures to HTTPS or the blog's own media path, so an author
(including a visitor who submits an article) cannot inject scripts, styles or
``javascript:`` links.
"""
from __future__ import annotations

import html
import re
import unicodedata
from dataclasses import dataclass, field

from django.utils.text import slugify

_FENCE = re.compile(r"^\s*(```|~~~)")
_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)(?:\s+#+)?\s*$")
_QUOTE = re.compile(r"^\s{0,3}>\s?(.*)$")
_BULLET = re.compile(r"^\s*[-*+]\s+(.*)$")
_NUMBERED = re.compile(r"^\s*(\d+)[.)]\s+(.*)$")
_RULE = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$")
_IMAGE = re.compile(r"^\s*!\[([^\]]*)\]\(([^)\s]+)\)\s*$")
_CODE_SPAN = re.compile(r"`([^`\n]+)`")
_LINK = re.compile(r"\[([^\]\n]+)\]\(([^)\s]+)\)")
_BARE_URL = re.compile(r"https?://[^\s<>\"'\x00]*[^\s<>\"'.,;:!?)\]\x00]")
_BOLD = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_ITALIC = re.compile(
    r"(?<![\w*])\*(?=\S)(.+?)(?<=\S)\*(?!\w)"
    r"|(?<![\w_])_(?=\S)(.+?)(?<=\S)_(?!\w)"
)
_SAFE_LINK = re.compile(r"^(https?://\S+|mailto:\S+|/(?![/\\])\S*|#\S*)$", re.IGNORECASE)
_SAFE_IMAGE = re.compile(r"^(https://\S+|/blog/media/\S+)$", re.IGNORECASE)
_EXTERNAL = re.compile(r"^https?://", re.IGNORECASE)
_PLACEHOLDER = re.compile("\x00(\\d+)\x00")


@dataclass
class Rendered:
    html: str
    headings: list[tuple[str, str, int]] = field(default_factory=list)


@dataclass
class Block:
    """One block of an article: a heading, paragraph, list, quote, code, picture or rule."""

    kind: str
    text: str = ""
    level: int = 0
    src: str = ""
    marker: str = ""
    ordered: bool = False
    start: int = 1
    items: list[str] = field(default_factory=list)
    children: list["Block"] = field(default_factory=list)


def ascii_slug(text: str) -> str:
    """A URL-safe ASCII slug; accents are folded and non-Latin text drops out."""
    folded = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii")
    return slugify(folded)


def _lines(source: str) -> list[str]:
    normalized = (source or "").replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    return normalized.split("\n")


def parse(source: str) -> list[Block]:
    """Split article Markdown into blocks."""
    lines = _lines(source)
    blocks: list[Block] = []
    paragraph: list[str] = []

    def flush() -> None:
        if paragraph:
            blocks.append(Block("paragraph", text="\n".join(line.strip() for line in paragraph)))
            paragraph.clear()

    index = 0
    while index < len(lines):
        line = lines[index]

        if not line.strip():
            flush()
            index += 1
            continue

        fence = _FENCE.match(line)
        if fence:
            flush()
            marker = fence.group(1)
            index += 1
            code_lines = []
            while index < len(lines) and not lines[index].strip().startswith(marker):
                code_lines.append(lines[index])
                index += 1
            index += 1  # the closing fence, when there is one
            blocks.append(Block("code", text="\n".join(code_lines), marker=marker))
            continue

        heading = _HEADING.match(line)
        if heading:
            flush()
            blocks.append(Block("heading", text=heading.group(2).strip(), level=len(heading.group(1))))
            index += 1
            continue

        if _RULE.match(line):
            flush()
            blocks.append(Block("rule"))
            index += 1
            continue

        image = _IMAGE.match(line)
        if image and _SAFE_IMAGE.match(image.group(2)):
            flush()
            blocks.append(Block("image", text=image.group(1), src=image.group(2)))
            index += 1
            continue

        if _QUOTE.match(line):
            flush()
            quoted = []
            while index < len(lines) and _QUOTE.match(lines[index]):
                quoted.append(_QUOTE.match(lines[index]).group(1))
                index += 1
            blocks.append(Block("quote", children=parse("\n".join(quoted))))
            continue

        if _BULLET.match(line) or _NUMBERED.match(line):
            flush()
            ordered = not _BULLET.match(line)
            pattern = _NUMBERED if ordered else _BULLET
            items: list[str] = []
            start = 1
            while index < len(lines):
                match = pattern.match(lines[index])
                if not match:
                    break
                if ordered and not items:
                    start = int(match.group(1))
                items.append(match.group(2 if ordered else 1).strip())
                index += 1
            blocks.append(Block("list", ordered=ordered, start=start, items=items))
            continue

        paragraph.append(line)
        index += 1

    flush()
    return blocks


def _anchor(url: str, label_markup: str) -> str:
    href = html.escape(url, quote=True)
    if _EXTERNAL.match(url):
        return (
            f'<a href="{href}" target="_blank" rel="noopener noreferrer nofollow">'
            f"{label_markup}</a>"
        )
    return f'<a href="{href}">{label_markup}</a>'


def _inline(text: str) -> str:
    """Render the inline markup of one line (code, links, emphasis)."""
    held: list[str] = []

    def hold(markup: str) -> str:
        held.append(markup)
        return f"\x00{len(held) - 1}\x00"

    def restore(value: str) -> str:
        return _PLACEHOLDER.sub(lambda match: held[int(match.group(1))], value)

    def code(match):
        return hold(f"<code>{html.escape(match.group(1), quote=True)}</code>")

    def link(match):
        label, target = match.group(1), match.group(2)
        label_markup = restore(html.escape(label, quote=True))
        if "\x00" in target or not _SAFE_LINK.match(target):
            return hold(label_markup)
        return hold(_anchor(target, label_markup))

    def bare(match):
        url = match.group(0)
        return hold(_anchor(url, html.escape(url, quote=True)))

    text = text.replace("\x00", "")
    text = _CODE_SPAN.sub(code, text)
    text = _LINK.sub(link, text)
    text = _BARE_URL.sub(bare, text)
    text = html.escape(text, quote=True)
    text = _BOLD.sub(r"<strong>\1</strong>", text)
    text = _ITALIC.sub(lambda match: f"<em>{match.group(1) or match.group(2)}</em>", text)
    return restore(text)


def _figure(alt: str, src: str) -> str:
    caption = f"<figcaption>{html.escape(alt, quote=True)}</figcaption>" if alt.strip() else ""
    return (
        '<figure class="bl-figure">'
        f'<img src="{html.escape(src, quote=True)}" alt="{html.escape(alt, quote=True)}" loading="lazy">'
        f"{caption}</figure>"
    )


def _unique_anchor(text: str, used: set[str]) -> str:
    base = ascii_slug(text)[:60] or "section"
    anchor, number = base, 2
    while anchor in used:
        anchor = f"{base}-{number}"
        number += 1
    used.add(anchor)
    return anchor


def _render_blocks(blocks: list[Block], headings: list, used: set[str]) -> str:
    out: list[str] = []
    for block in blocks:
        if block.kind == "paragraph":
            body = "<br>".join(_inline(line) for line in block.text.split("\n"))
            out.append(f"<p>{body}</p>")
        elif block.kind == "heading":
            level = 2 if block.level <= 2 else min(block.level, 4)
            anchor = _unique_anchor(block.text, used)
            if level <= 3:
                headings.append((anchor, block.text, level))
            out.append(f'<h{level} id="{anchor}">{_inline(block.text)}</h{level}>')
        elif block.kind == "code":
            code_text = html.escape(block.text, quote=True)
            out.append(f'<pre class="bl-code"><code>{code_text}</code></pre>')
        elif block.kind == "rule":
            out.append("<hr>")
        elif block.kind == "image":
            out.append(_figure(block.text, block.src))
        elif block.kind == "quote":
            inner = _render_blocks(block.children, headings, used)
            out.append(f"<blockquote>{inner}</blockquote>")
        elif block.kind == "list":
            tag = "ol" if block.ordered else "ul"
            extra = f' start="{block.start}"' if block.ordered and block.start != 1 else ""
            items = "".join(f"<li>{_inline(item)}</li>" for item in block.items)
            out.append(f"<{tag}{extra}>{items}</{tag}>")
    return "\n".join(out)


def render(source: str) -> Rendered:
    """Turn article Markdown into safe HTML plus its section headings."""
    headings: list[tuple[str, str, int]] = []
    body = _render_blocks(parse(source), headings, set())
    return Rendered(body, headings)


def render_html(source: str) -> str:
    return render(source).html


def to_markdown(blocks: list[Block]) -> str:
    """Write blocks back as Markdown, for example after their text was translated."""
    parts: list[str] = []
    for block in blocks:
        if block.kind == "paragraph":
            parts.append(block.text)
        elif block.kind == "heading":
            parts.append(f"{'#' * block.level} {block.text}")
        elif block.kind == "code":
            parts.append(f"{block.marker}\n{block.text}\n{block.marker}")
        elif block.kind == "rule":
            parts.append("---")
        elif block.kind == "image":
            parts.append(f"![{block.text}]({block.src})")
        elif block.kind == "quote":
            quoted = to_markdown(block.children).split("\n")
            parts.append("\n".join(f"> {line}" if line else ">" for line in quoted))
        elif block.kind == "list":
            lines = []
            for number, item in enumerate(block.items):
                mark = f"{block.start + number}." if block.ordered else "-"
                lines.append(f"{mark} {item}")
            parts.append("\n".join(lines))
    return "\n\n".join(parts)


def plain_text(source: str) -> str:
    """The readable text of a Markdown article, without the markup."""
    text = re.sub(r"```.*?```|~~~.*?~~~", " ", source or "", flags=re.S)
    text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"^\s{0,3}(?:#{1,6}|>|[-*+]|\d+[.)])\s+", "", text, flags=re.M)
    text = re.sub(r"\*\*|\*", "", text)
    return re.sub(r"\s+", " ", text).strip()


def word_count(source: str) -> int:
    return len(re.findall(r"\w+", plain_text(source)))


def reading_minutes(source: str) -> int:
    return max(1, round(word_count(source) / 200))


_EXCERPT_SKIP = re.compile(r"^\s{0,3}(?:#{1,6}\s.*|!\[.*)$", re.M)


def excerpt(source: str, limit: int = 220) -> str:
    """The opening words of an article, cut at a word boundary.

    Headings and pictures are left out, so the summary starts with the text.
    """
    text = plain_text(_EXCERPT_SKIP.sub(" ", source or ""))
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:")
    return f"{cut}…"
