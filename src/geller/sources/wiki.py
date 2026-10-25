"""AMD Adaptive Computing wiki (Confluence Cloud, public space) through the Confluence REST API."""

from __future__ import annotations

from typing import Iterator
from urllib.parse import quote

from ..normalize import html_to_text, split_by_headings, split_long
from ..store import ItemRef, Section
from .base import Context, FetchResult, Source

_SKIP_TITLES = {"table of contents", "contents", "on this page"}


class WikiSource(Source):
    name = "wiki"
    description = "xilinx-wiki.atlassian.net (AMD Adaptive Computing wiki)"

    def discover(self, ctx: Context, only: set[str] | None = None) -> Iterator[ItemRef]:
        c = ctx.cfg["wiki"]
        base = c["base_url"].rstrip("/")
        cql = f'space="{c["space"]}" and type=page order by lastmodified desc'
        url: str | None = (
            f"{base}/wiki/rest/api/content/search?cql={quote(cql)}&limit=100&expand=version"
        )
        while url:
            data = ctx.http.get_json(url, timeout=120)
            for p in data.get("results", []):
                pid = str(p["id"])
                title = p.get("title") or pid
                if only and pid not in only and title.upper() not in only:
                    continue
                ver = p.get("version") or {}
                when = ver.get("when") or ""
                webui = (p.get("_links") or {}).get("webui") or f"/spaces/{c['space']}/pages/{pid}"
                yield ItemRef(
                    source=self.name,
                    key=pid,
                    title=title,
                    change_key=f"{when}|{ver.get('number', '')}",
                    doc_type="Wiki",
                    updated=when[:10] or None,
                    url=f"{base}/wiki{webui}",
                    meta={"space": c["space"]},
                )
            nxt = (data.get("_links") or {}).get("next")
            url = f"{base}/wiki{nxt}" if nxt else None

    def fetch(self, ctx: Context, ref: ItemRef) -> FetchResult:
        c = ctx.cfg["wiki"]
        base = c["base_url"].rstrip("/")
        data = ctx.http.get_json(
            f"{base}/wiki/rest/api/content/{ref.key}?expand=body.export_view,ancestors", timeout=120
        )
        html = ((data.get("body") or {}).get("export_view") or {}).get("value") or ""
        crumbs = [a.get("title", "") for a in data.get("ancestors") or [] if a.get("title")]
        path = " › ".join(["Wiki", *crumbs, ref.title])
        max_chars = int(ctx.cfg["docs"]["max_section_chars"])
        sections: list[Section] = []
        for title, body in split_by_headings(html_to_text(html), ref.title):
            if title.strip().lower() in _SKIP_TITLES:
                continue  # the Confluence TOC macro: a list of this page's own headings
            for n, part in enumerate(split_long(body, max_chars)):
                t = title if n == 0 else f"{title} (cont.)"
                sections.append(Section(title=t, text=part, path=path, url=ref.url))
        return FetchResult(sections=sections)
