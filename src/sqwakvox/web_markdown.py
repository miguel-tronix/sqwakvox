"""Lightweight, XSS-safe Markdown-to-HTML renderer for agent responses."""

from __future__ import annotations

import html
import re

_INLINE_RE = re.compile(
    r"(`[^`]+`"
    r"|\*\*[^*\n]+?\*\*"
    r"|\*[^*\n]+?\*"
    r"|!\[[^\]\n]*\]\(https?://[^)\s]+\)"
    r"|\[[^\]\n]+\]\(https?://[^)\s]+\))"
)


def _format_inline(text: str) -> str:
    """Escape text and convert inline Markdown tokens to safe HTML."""
    parts: list[str] = []
    last = 0
    for match in _INLINE_RE.finditer(text):
        if match.start() > last:
            parts.append(html.escape(text[last : match.start()]))
        token = match.group(0)
        if token.startswith("`") and token.endswith("`"):
            parts.append(f"<code>{html.escape(token[1:-1])}</code>")
        elif token.startswith("**") and token.endswith("**"):
            parts.append(f"<strong>{html.escape(token[2:-2])}</strong>")
        elif token.startswith("*") and token.endswith("*"):
            parts.append(f"<em>{html.escape(token[1:-1])}</em>")
        elif token.startswith("!["):
            split = token.find("](")
            alt = token[2:split]
            src = token[split + 2 : -1]
            parts.append(
                f'<img src="{html.escape(src, quote=True)}" '
                f'alt="{html.escape(alt, quote=True)}" loading="lazy" />'
            )
        elif token.startswith("["):
            split = token.find("](")
            label = token[1:split]
            href = token[split + 2 : -1]
            parts.append(
                f'<a href="{html.escape(href, quote=True)}" '
                f'target="_blank" rel="noopener noreferrer">{html.escape(label)}</a>'
            )
        last = match.end()
    if last < len(text):
        parts.append(html.escape(text[last:]))
    return "".join(parts)


def render_markdown_html(markdown_text: str) -> str:
    """Render agent Markdown into an XSS-safe ``.md-body`` HTML fragment."""
    lines = markdown_text.replace("\r\n", "\n").split("\n")
    out: list[str] = ['<div class="md-body">']
    i = 0
    while i < len(lines):
        line = lines[i]
        trimmed = line.strip()
        if not trimmed:
            i += 1
            continue

        if trimmed.startswith("```"):
            lang = trimmed[3:].strip()
            i += 1
            code_lines: list[str] = []
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < len(lines) and lines[i].strip().startswith("```"):
                i += 1
            lang_attr = f' class="language-{html.escape(lang, quote=True)}"' if lang else ""
            out.append(
                f"<pre><code{lang_attr}>{html.escape(chr(10).join(code_lines))}</code></pre>"
            )
            continue

        heading = re.match(r"^(#{1,6})\s+(.+)$", trimmed)
        if heading:
            level = min(6, len(heading.group(1)))
            out.append(f"<h{level}>{_format_inline(heading.group(2))}</h{level}>")
            i += 1
            continue

        if re.match(r"^[-*]\s+", trimmed):
            items: list[str] = []
            while i < len(lines) and re.match(r"^[-*]\s+", lines[i].strip()):
                item_text = re.sub(r"^[-*]\s+", "", lines[i].strip())
                items.append(f"<li>{_format_inline(item_text)}</li>")
                i += 1
            out.append(f"<ul>{''.join(items)}</ul>")
            continue

        if re.match(r"^\d+\.\s+", trimmed):
            items = []
            while i < len(lines) and re.match(r"^\d+\.\s+", lines[i].strip()):
                item_text = re.sub(r"^\d+\.\s+", "", lines[i].strip())
                items.append(f"<li>{_format_inline(item_text)}</li>")
                i += 1
            out.append(f"<ol>{''.join(items)}</ol>")
            continue

        para_lines: list[str] = []
        while i < len(lines):
            cur = lines[i].strip()
            if (
                not cur
                or cur.startswith("```")
                or re.match(r"^#{1,6}\s+", cur)
                or re.match(r"^[-*]\s+", cur)
                or re.match(r"^\d+\.\s+", cur)
            ):
                break
            para_lines.append(_format_inline(lines[i]))
            i += 1
        out.append(f"<p>{'<br />'.join(para_lines)}</p>")

    out.append("</div>")
    return "".join(out)
