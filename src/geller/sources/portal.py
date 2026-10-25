"""docs.amd.com topic HTML through the documentation portal's API (opt-in source `portal`).

The DocNav catalogue (source `docs`) is the default for books. This source fills its gaps (books
the catalogue does not list yet, or whose PDF is missing from download.amd.com) and, for books
named in `portal.ids`, provides the higher-fidelity HTML (pipe tables, code blocks, one link per
topic) at the cost of one request per topic.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Iterator

from .. import docnav
from ..normalize import html_to_text, split_long
from ..store import ItemRef, Section
from .base import Context, FetchResult, Source, first, in_scope, own_ids_from_slug, parse_release, release_wanted


def unavailable_pdfs(store) -> set[str]:
    """Catalogue documents whose PDF download.amd.com answered 404 for, with no indexed latest
    version: the portal supplies them as HTML until the PDF comes back (seen 2026-10-12: UG1642,
    UG1788, UG905 and a dozen more)."""
    rows = store.db.execute(
        "SELECT DISTINCT UPPER(e.doc_id) FROM items e WHERE e.source = 'docs' AND e.status = 'error' "
        "AND e.error LIKE 'HttpError: 404%' AND e.doc_id IS NOT NULL AND NOT EXISTS ("
        "SELECT 1 FROM items i WHERE i.source = 'docs' AND i.status = 'indexed' AND i.latest = 1 "
        "AND UPPER(i.doc_id) = UPPER(e.doc_id))"
    )
    return {r[0] for r in rows}


def _flatten(nodes: list[dict]) -> list[dict]:
    out: list[dict] = []
    for n in nodes:
        out.append(n)
        out.extend(_flatten(n.get("children") or []))
    return out


class PortalSource(Source):
    name = "portal"
    description = ("docs.amd.com topic HTML (gaps in the DocNav catalogue, PDFs missing from the CDN, "
                   "or books listed in portal.ids)")

    def discover(self, ctx: Context, only: set[str] | None = None) -> Iterator[ItemRef]:
        c = ctx.cfg["portal"]
        base = c["base_url"].rstrip("/")
        locale = c["locale"]
        forced = {x.upper() for x in c.get("ids") or []} | unavailable_pdfs(ctx.store)
        skip = docnav.doc_ids(ctx.cfg) - forced if c.get("only_missing", True) else set()
        maps = ctx.http.get_json(f"{base}/api/khub/maps", timeout=300)
        for m in maps:
            md = {x["key"]: x.get("values") or [] for x in m.get("metadata", [])}
            if locale not in md.get("ft:locale", []):
                continue
            title = m.get("title") or first(md, "ft:title")
            doc_id = first(md, "Document_ID") or first(md, "ft:clusterId")
            latest = first(md, "isLatest") == "true"
            doc_version = first(md, "Doc_Version")
            release = parse_release(doc_version)
            if not release_wanted(latest, release, c["releases"]):
                continue
            products = list(md.get("Product", [])) + list(md.get("productname", []))
            doc_type = first(md, "Document_Type")
            if not in_scope(doc_id, title, doc_type, products, c):
                continue
            if only and doc_id.upper() not in only:
                continue
            if doc_id.upper() in skip:
                continue
            slug = first(md, "url")
            own = own_ids_from_slug(slug) if doc_id.upper().startswith("DAAR") else []
            edition = first(md, "ft:lastEdition")
            yield ItemRef(
                source=self.name,
                key=m["id"],
                title=title,
                change_key=f"{edition}|{doc_version}|{first(md, 'Revision')}",
                doc_id=doc_id,
                doc_type=doc_type,
                release=release or None,
                version=doc_version or first(md, "Revision") or None,
                latest=latest,
                updated=edition or None,
                url=f"{base}/r/{locale}/{slug}" if slug else None,
                meta={"products": products, "slug": slug},
                own_ids=own,
            )

    def fetch(self, ctx: Context, ref: ItemRef) -> FetchResult:
        c = ctx.cfg["portal"]
        base = c["base_url"].rstrip("/")
        topics = _flatten(ctx.http.get_json(f"{base}/api/khub/maps/{ref.key}/topics", timeout=120))
        max_topics = ctx.opts.get("max_topics")
        if max_topics:
            topics = topics[: int(max_topics)]

        def get(t: dict) -> str:
            ep = t.get("contentApiEndpoint")
            return ctx.http.get_text(f"{base}{ep}", timeout=90) if ep else ""

        with ThreadPoolExecutor(max_workers=max(1, int(c["workers"]))) as ex:
            bodies = list(ex.map(get, topics))

        label = f"{ref.doc_id}: {ref.title}" if ref.doc_id else ref.title
        sections: list[Section] = []
        for t, html in zip(topics, bodies):
            text = html_to_text(html)
            if not text:
                continue
            crumbs = [b for b in (t.get("breadcrumb") or []) if b]
            if crumbs and crumbs[-1] == t.get("title"):
                crumbs = crumbs[:-1]
            path = " › ".join([label, *crumbs])
            url = f"{base}{t['readerUrl']}" if t.get("readerUrl") else ref.url
            parts = split_long(text, int(c["max_section_chars"]))
            for n, part in enumerate(parts):
                title = t.get("title") or ref.title
                if len(parts) > 1:
                    title = f"{title} (part {n + 1}/{len(parts)})"
                sections.append(Section(title=title, text=part, path=path, url=url))
        return FetchResult(sections=sections)
