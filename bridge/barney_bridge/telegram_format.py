"""Claude's Markdown to Telegram HTML, and splitting into message-sized parts.

Telegram's HTML mode supports only a few tags. Anything it rejects is resent
as plain text by the caller, so this converter can stay small.
"""

from __future__ import annotations

import html
import re

# Telegram allows 4096 characters after entity parsing. Escaping can grow the
# text, so split the source well below that.
CHUNK = 3500

_FENCE_OPEN = re.compile(r"^\s*```\s*([\w+#.-]*)")
_FENCE_CLOSE = re.compile(r"^\s*```\s*$")
_QUOTE = re.compile(r"^\s*>\s?")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*)")
_BULLET = re.compile(r"^(\s*)[-*+]\s+(.*)")
_RULE = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$")


def split_markdown(text: str, limit: int = CHUNK) -> list[str]:
    """Split on line boundaries. A code block cut by a split is closed at the
    end of one part and reopened at the start of the next."""
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    fence: str | None = None

    def flush() -> None:
        nonlocal current, size
        if any(line.strip() for line in current):
            body = "\n".join(current)
            chunks.append(body + "\n```" if fence is not None else body)
        current, size = ([fence], len(fence) + 1) if fence is not None else ([], 0)

    for line in text.split("\n"):
        pieces = [line[i : i + limit // 2] for i in range(0, len(line), limit // 2)] or [""]
        for piece in pieces:
            if current and size + len(piece) + 1 > limit:
                flush()
            current.append(piece)
            size += len(piece) + 1
            if fence is None and _FENCE_OPEN.match(piece):
                fence = piece.strip()
            elif fence is not None and _FENCE_CLOSE.match(piece):
                fence = None
    if any(line.strip() for line in current) and current != [fence]:
        chunks.append("\n".join(current))
    return chunks


def _inline(text: str) -> str:
    codes: list[str] = []
    links: list[tuple[str, str]] = []

    def keep_code(m: re.Match) -> str:
        codes.append(m.group(1))
        return f"\x00{len(codes) - 1}\x00"

    def keep_link(m: re.Match) -> str:
        links.append((m.group(1), m.group(2)))
        return f"\x01{len(links) - 1}\x01"

    text = re.sub(r"`([^`\n]+)`", keep_code, text)
    text = re.sub(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)", keep_link, text)
    text = html.escape(text, quote=False)
    text = re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"(?<!\w)__(?=\S)(.+?)(?<=\S)__(?!\w)", r"<b>\1</b>", text)
    text = re.sub(r"(?<![\w*])\*(?=[^\s*])([^*\n]+?)(?<=[^\s*])\*(?![\w*])", r"<i>\1</i>", text)
    text = re.sub(r"(?<![\w_])_(?=[^\s_])([^_\n]+?)(?<=[^\s_])_(?![\w_])", r"<i>\1</i>", text)
    text = re.sub(r"~~(?=\S)(.+?)(?<=\S)~~", r"<s>\1</s>", text)

    def put_link(m: re.Match) -> str:
        label, url = links[int(m.group(1))]
        return f'<a href="{html.escape(url)}">{html.escape(label, quote=False)}</a>'

    text = re.sub(r"\x01(\d+)\x01", put_link, text)
    return re.sub(r"\x00(\d+)\x00", lambda m: f"<code>{html.escape(codes[int(m.group(1))], quote=False)}</code>", text)


def to_html(text: str) -> str:
    lines = text.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        fence = _FENCE_OPEN.match(line)
        if fence:
            lang, code = fence.group(1), []
            i += 1
            while i < len(lines) and not _FENCE_CLOSE.match(lines[i]):
                code.append(lines[i])
                i += 1
            i += 1
            body = html.escape("\n".join(code), quote=False)
            out.append(f'<pre><code class="language-{lang}">{body}</code></pre>' if lang else f"<pre>{body}</pre>")
            continue
        if line.lstrip().startswith("|"):
            table = []
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                table.append(lines[i])
                i += 1
            out.append("<pre>" + html.escape("\n".join(table), quote=False) + "</pre>")
            continue
        if _QUOTE.match(line):
            quote = []
            while i < len(lines) and _QUOTE.match(lines[i]):
                quote.append(_inline(_QUOTE.sub("", lines[i], count=1)))
                i += 1
            out.append("<blockquote>" + "\n".join(quote) + "</blockquote>")
            continue
        heading = _HEADING.match(line)
        bullet = _BULLET.match(line)
        if heading:
            out.append("<b>" + _inline(heading.group(1).replace("**", "")) + "</b>")
        elif _RULE.match(line):
            out.append("──────")
        elif bullet:
            out.append(bullet.group(1) + "• " + _inline(bullet.group(2)))
        else:
            out.append(_inline(line))
        i += 1
    return "\n".join(out)
