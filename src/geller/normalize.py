"""HTML -> compact Markdown-like text, and section splitting.

AMD's sources are already well structured (DITA topics, Salesforce record fields, Confluence
pages), so normalization is light: keep headings, list bullets, tables as pipe rows and code as
fenced blocks, and drop everything else.
"""

from __future__ import annotations

import hashlib
import re

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

_SKIP = {"script", "style", "noscript", "svg", "button", "form", "nav", "iframe"}
_BLOCK = {
    "p", "div", "section", "article", "header", "footer", "aside", "main", "figure", "figcaption",
    "blockquote", "dl", "dt", "dd", "body", "html", "center", "fieldset", "details", "summary",
}
_HEADINGS = {f"h{i}": i for i in range(1, 7)}
_LIST_LINE = re.compile(r"^((?:  )*)(- |\d+\. )(.*)$")


def text_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _inline(node) -> str:
    """Flatten a subtree to single-line text."""
    if isinstance(node, Comment):
        return ""
    if isinstance(node, NavigableString):
        return str(node)
    if not isinstance(node, Tag) or node.name in _SKIP:
        return ""
    if node.name == "br":
        return " "
    if node.name == "img":
        alt = node.get("alt") or ""
        return f"[image: {alt}]" if alt else ""
    return "".join(_inline(c) for c in node.children)


def _clean_inline(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def _table(tbl: Tag) -> str:
    rows = []
    header_done = False
    for tr in tbl.find_all("tr"):
        # Skip rows that belong to a nested table; they are rendered by the inner table's pass.
        if tr.find_parent("table") is not tbl:
            continue
        cells = [c for c in tr.find_all(["th", "td"]) if c.find_parent("tr") is tr]
        vals = [_clean_inline(_inline(c)).replace("|", "\\|") for c in cells]
        if not any(vals):
            continue
        rows.append("| " + " | ".join(vals) + " |")
        if not header_done and all(c.name == "th" for c in cells):
            rows.append("|" + "---|" * len(vals))
            header_done = True
    caption = tbl.find("caption")
    cap = f"Table: {_clean_inline(_inline(caption))}\n" if caption else ""
    return cap + "\n".join(rows)


def _render(node, out: list[str], list_depth: int = 0) -> None:
    if isinstance(node, Comment):
        return
    if isinstance(node, NavigableString):
        # Source formatting whitespace (newlines + indentation) is not content.
        out.append(re.sub(r"\s+", " ", str(node)))
        return
    if not isinstance(node, Tag) or node.name in _SKIP:
        return
    name = node.name
    if name in _HEADINGS:
        out.append(f"\n\n{'#' * _HEADINGS[name]} {_clean_inline(_inline(node))}\n\n")
        return
    if name == "br":
        out.append("\n")
        return
    if name == "img":
        out.append(_inline(node))
        return
    if name == "pre":
        code = node.get_text()
        out.append(f"\n\n```\n{code.strip(chr(10))}\n```\n\n")
        return
    if name == "table":
        out.append(f"\n\n{_table(node)}\n\n")
        return
    if name in ("ul", "ol"):
        out.append("\n")
        n = 0
        for li in node.find_all("li", recursive=False):
            n += 1
            bullet = f"{n}." if name == "ol" else "-"
            parts: list[str] = []
            for c in li.children:
                if isinstance(c, Tag) and c.name in ("ul", "ol"):
                    parts.append("\n")
                    sub: list[str] = []
                    _render(c, sub, list_depth + 1)
                    parts.append("".join(sub))
                else:
                    sub = []
                    _render(c, sub, list_depth + 1)
                    parts.append(_clean_inline("".join(sub)) + " ")
            body = "".join(parts).rstrip()
            out.append("\n" + "  " * list_depth + f"{bullet} {body}")
        out.append("\n\n")
        return
    block = name in _BLOCK or name == "li"
    if block:
        out.append("\n\n")
    for c in node.children:
        _render(c, out, list_depth)
    if block:
        out.append("\n\n")


def html_to_text(html: str) -> str:
    """Convert an HTML fragment or page to compact Markdown-like text."""
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    out: list[str] = []
    _render(soup, out)
    text = "".join(out)
    # Collapse runs of spaces inside lines; keep code blocks verbatim and nested-list indentation.
    lines = []
    in_code = False
    for line in text.split("\n"):
        if line.strip().startswith("```"):
            in_code = not in_code
            lines.append(line.strip())
            continue
        if in_code:
            lines.append(line.rstrip())
            continue
        m = _LIST_LINE.match(line)
        if m:
            lines.append(m.group(1) + m.group(2) + re.sub(r"[ \t ]+", " ", m.group(3)).strip())
        else:
            lines.append(re.sub(r"[ \t ]+", " ", line).strip())
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def split_long(text: str, max_chars: int) -> list[str]:
    """Split text at paragraph boundaries into chunks of at most ~max_chars."""
    if len(text) <= max_chars:
        return [text]
    chunks: list[str] = []
    cur = ""
    for para in text.split("\n\n"):
        if cur and len(cur) + len(para) + 2 > max_chars:
            chunks.append(cur)
            cur = ""
        while len(para) > max_chars:  # a single enormous paragraph or table
            cut = para.rfind("\n", 0, max_chars)
            cut = cut if cut > max_chars // 2 else max_chars
            chunks.append(para[:cut])
            para = para[cut:].lstrip("\n")
        cur = f"{cur}\n\n{para}" if cur else para
    if cur:
        chunks.append(cur)
    return chunks


_HEADING_LINE = re.compile(r"^(#{1,3}) (.+)$")


def split_by_headings(text: str, default_title: str) -> list[tuple[str, str]]:
    """Split Markdown-like text at level 1-3 headings into (title, body) pairs."""
    sections: list[tuple[str, str]] = []
    title = default_title
    buf: list[str] = []
    for line in text.split("\n"):
        m = _HEADING_LINE.match(line)
        if m:
            body = "\n".join(buf).strip()
            if body:
                sections.append((title, body))
            title = m.group(2).strip()
            buf = []
        else:
            buf.append(line)
    body = "\n".join(buf).strip()
    if body:
        sections.append((title, body))
    return sections
