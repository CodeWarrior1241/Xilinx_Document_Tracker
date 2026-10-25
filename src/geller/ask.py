"""`geller ask`: retrieve, then a cheap model writes a short answer that cites the excerpts."""

from __future__ import annotations

import re

from .llm import LLM
from .search import Filters, Searcher

SYSTEM = """\
You answer questions about AMD/Xilinx adaptive-computing tools and devices (Vivado, Vitis, \
Vitis HLS, PetaLinux, IP cores, device families) for an experienced FPGA engineer.

Use only the numbered documentation excerpts provided. Cite every claim with [n]. Be concise \
and concrete: commands, properties, settings, version caveats. If the excerpts do not answer \
the question, say so plainly and say what to search for next; do not fill gaps from memory.

End with one line exactly of the form:
Coverage: full | partial | none
"""

_COVERAGE = re.compile(r"^\s*Coverage:\s*(full|partial|none)\s*$", re.I | re.M)


def ask(searcher: Searcher, llm: LLM, question: str, f: Filters | None = None, k: int = 8,
        model: str = "cheap", per_excerpt: int = 3000, budget: int = 24000) -> dict:
    hits = searcher.search(question, f, k=k, expand=llm.available)
    parts, used, sources = [], 0, []
    for n, h in enumerate(hits, 1):
        body = searcher.store.body(h.section_id)[:per_excerpt]
        if used + len(body) > budget:
            break
        used += len(body)
        rel = f", {h.release}" if h.release else ""
        parts.append(f"[{n}] {h.doc_id or h.source}{rel} — {h.path} › {h.title}\n{body}")
        sources.append({"n": n, "section_id": h.section_id, "doc_id": h.doc_id, "title": h.title,
                        "path": h.path, "release": h.release, "url": h.url})
    if not parts:
        return {"answer": "No indexed documentation matched this question.", "coverage": "none",
                "sources": [], "model": None}
    user = "Excerpts:\n\n" + "\n\n".join(parts) + f"\n\nQuestion: {question}"
    mid = llm.model_id(model)
    text = llm.complete(SYSTEM, user, model, max_tokens=2500)
    m = _COVERAGE.search(text)
    coverage = m.group(1).lower() if m else "unknown"
    answer = _COVERAGE.sub("", text).strip()
    return {"answer": answer, "coverage": coverage, "sources": sources, "model": mid}
