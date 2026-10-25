"""Rendering for humans (text), agents (md) and programs (json), with a character budget."""

from __future__ import annotations

import json
import sys

from rich.console import Console
from rich.markdown import Markdown

from .search import Hit


def clip(text: str, max_chars: int) -> str:
    if max_chars and len(text) > max_chars:
        return text[: max_chars - 40].rstrip() + f"\n\n… [truncated at {max_chars} chars]"
    return text


def hit_md(n: int, h: Hit) -> str:
    where = h.doc_id or h.source
    rel = f" · {h.release}" if h.release else ""
    page = f" · p.{h.page}" if h.page else ""
    ids = f" · matches {', '.join(h.matched_ids)}" if h.matched_ids else ""
    head = f"**{n}. {h.title}** — {where}{rel}{page}{ids}  `#{h.section_id}`"
    lines = [head]
    if h.path:
        lines.append(f"   {h.path}")
    if h.url:
        lines.append(f"   {h.url}")
    if h.snippet:
        lines.append(f"   > {h.snippet}")
    return "\n".join(lines)


def hits_md(hits: list[Hit], header: str | None = None) -> str:
    if not hits:
        return (f"{header}\n\n" if header else "") + "_No matches._"
    body = "\n\n".join(hit_md(n, h) for n, h in enumerate(hits, 1))
    return f"{header}\n\n{body}" if header else body


def emit(md: str, payload, fmt: str, max_chars: int = 0, console: Console | None = None) -> None:
    if fmt == "json":
        sys.stdout.write(json.dumps(payload, indent=2, default=lambda o: o.as_dict() if hasattr(o, "as_dict") else str(o)))
        sys.stdout.write("\n")
        return
    text = clip(md, max_chars)
    if fmt == "text" and sys.stdout.isatty():
        (console or Console()).print(Markdown(text))
    else:
        sys.stdout.write(text + "\n")
