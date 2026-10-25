"""docs.amd.com unstructured documents: PDFs found through the portal's search API (opt-in source
`pdfs`, for legacy documents no longer in the DocNav catalogue). Also home of the PDF parser."""

from __future__ import annotations

import io
import logging
import re
from collections import Counter
from typing import Iterator

from .. import docnav
from ..normalize import split_long
from ..store import ItemRef, Section
from .base import Context, FetchResult, Source, first, in_scope

PER_PAGE = 100


_SKIP_MARKS = {"table of contents", "contents", "revision history"}


def _outline(reader) -> list[tuple[str, int, list[str]]]:
    """(title, 0-based page, ancestor titles) for every outline entry, in page order.

    AMD book PDFs nest everything under one root bookmark (the book title), and the bookmarks
    mirror the DITA topics one-to-one (UG901: 680 bookmarks for 678 topics), so the full depth
    is needed to get topic-sized sections.
    """
    out: list[tuple[str, int, list[str]]] = []

    def walk(nodes, ancestors: list[str]) -> None:
        last = ""
        for n in nodes:
            if isinstance(n, list):  # children of the preceding entry
                walk(n, ancestors + ([last] if last else []))
                continue
            title = str(getattr(n, "title", "") or "").strip()
            last = title or last
            try:
                page = reader.get_destination_page_number(n)
            except Exception:  # noqa: BLE001 - malformed outline entries are common
                continue
            if title and page is not None and page >= 0:
                out.append((title, page, ancestors))

    try:
        walk(reader.outline, [])
    except Exception:  # noqa: BLE001
        return []
    roots = {t for t, _, anc in out if not anc}
    if len(roots) == 1:  # drop the single wrapper bookmark from every path
        out = [(t, p, anc[1:] if anc and anc[0] in roots else anc) for t, p, anc in out]
    out.sort(key=lambda x: x[1])  # stable: keeps outline order within a page
    return out


def _strip_running_lines(pages: list[str]) -> list[str]:
    """Remove running headers/footers: lines (digits ignored) that recur on many pages."""
    if len(pages) < 6:
        return pages
    norm = lambda s: re.sub(r"\d+", "#", s.strip())  # noqa: E731
    counts: Counter = Counter()
    for t in pages:
        counts.update({norm(line) for line in t.splitlines() if line.strip()})
    limit = max(3, len(pages) * 0.3)
    noisy = {line for line, c in counts.items() if c >= limit}
    return ["\n".join(line for line in t.splitlines() if norm(line) not in noisy) for t in pages]


def pdf_sections(data: bytes, doc_label: str, url: str | None, pages_per_section: int,
                 max_chars: int = 12000) -> list[Section]:
    from pypdf import PdfReader

    logging.getLogger("pypdf").setLevel(logging.ERROR)
    reader = PdfReader(io.BytesIO(data))
    pages = []
    for p in reader.pages:
        try:
            pages.append(p.extract_text() or "")
        except Exception:  # noqa: BLE001 - one bad page should not lose the document
            pages.append("")
    pages = _strip_running_lines(pages)
    n = len(pages)
    offsets, pos = [], 0
    for t in pages:
        offsets.append(pos)
        pos += len(t) + 2
    text = "\n\n".join(pages)

    # (char offset, title, path, page) for each section start.
    cuts: list[tuple[int, str, list[str], int]] = []
    marks = _outline(reader)
    if marks:
        cursor = 0
        for title, page, anc in marks:
            lo = max(offsets[page], cursor)
            hi = offsets[page + 1] if page + 1 < n else len(text)
            words = title.split()
            m = re.search(r"\s+".join(re.escape(w) for w in words), text[lo:hi]) if words else None
            start = lo + m.start() if m else lo
            cuts.append((start, title, anc, page))
            cursor = lo + m.end() if m else lo
        if cuts[0][0] > 0:
            cuts.insert(0, (0, "Front matter", [], 0))
    else:
        step = max(1, pages_per_section)
        cuts = [(offsets[s], f"Pages {s + 1}-{min(s + step, n)}", [], s) for s in range(0, n, step)]

    sections: list[Section] = []
    for i, (start, title, anc, page) in enumerate(cuts):
        end = cuts[i + 1][0] if i + 1 < len(cuts) else len(text)
        body = text[start:end].strip()
        if not body or title.strip().lower() in _SKIP_MARKS:
            continue
        path = " › ".join([doc_label, *anc])
        page_url = f"{url}#page={page + 1}" if url else None
        parts = split_long(body, max_chars)
        for k, part in enumerate(parts):
            t = title if len(parts) == 1 else f"{title} (part {k + 1}/{len(parts)})"
            sections.append(Section(title=t, text=part, path=path, url=page_url, page=page + 1))
    return sections


class PdfsSource(Source):
    name = "pdfs"
    description = "docs.amd.com unstructured PDFs (older data sheets, app notes, package files)"

    def discover(self, ctx: Context, only: set[str] | None = None) -> Iterator[ItemRef]:
        c = ctx.cfg["pdfs"]
        base = c["base_url"].rstrip("/")
        skip = docnav.doc_ids(ctx.cfg) if c.get("only_missing", True) else set()
        page = 1
        while True:
            body = {
                "query": "",
                "contentLocale": c["locale"],
                "filters": [
                    {"key": "ft:isUnstructured", "values": ["true"]},
                    {"key": "isLatest", "values": ["true"]},
                ],
                "paging": {"perPage": PER_PAGE, "page": page},
            }
            data = ctx.http.post_json(f"{base}/api/khub/clustered-search", body, timeout=120)
            for r in data.get("results", []):
                entry = (r.get("entries") or [{}])[0]
                doc = entry.get("document")
                if not doc:
                    continue
                md = {x["key"]: x.get("values") or [] for x in doc.get("metadata", [])}
                if (doc.get("mimeType") or first(md, "ft:mimeType")) != "application/pdf":
                    continue
                doc_id = first(md, "Document_ID") or first(md, "ft:clusterId")
                title = doc.get("title") or ""
                doc_type = first(md, "Document_Type")
                products = list(md.get("Product", []))
                if not in_scope(doc_id, title, doc_type, products, c):
                    continue
                folders = md.get("adaptnav_folder", [])
                if any(f in (c.get("exclude_folders") or []) for f in folders):
                    continue
                if only and doc_id.upper() not in only:
                    continue
                if doc_id.upper() in skip:
                    continue
                edition = doc.get("lastEditionDate") or first(md, "ft:lastEdition")
                revision = first(md, "Revision")
                yield ItemRef(
                    source=self.name,
                    key=doc["documentId"],
                    title=title,
                    change_key=f"{edition}|{revision}",
                    doc_id=doc_id,
                    doc_type=doc_type or None,
                    release=None,
                    version=revision or None,
                    latest=True,
                    updated=edition or None,
                    url=doc.get("viewerUrl"),
                    meta={"content_url": doc.get("contentUrl"), "filename": doc.get("filename"),
                          "products": products, "folders": folders},
                )
            paging = data.get("paging") or {}
            if paging.get("isLastPage", True) or not data.get("results"):
                break
            page += 1

    def fetch(self, ctx: Context, ref: ItemRef) -> FetchResult:
        c = ctx.cfg["pdfs"]
        url = ref.meta.get("content_url") or (
            f"{c['base_url'].rstrip('/')}/api/khub/documents/{ref.key}/content"
        )
        data = ctx.http.get_bytes(url, max_bytes=int(c["max_bytes"]), timeout=300)
        label = f"{ref.doc_id}: {ref.title}" if ref.doc_id else ref.title
        return FetchResult(
            sections=pdf_sections(data, label, ref.url, int(c["pages_per_section"]))
        )
