"""Answer Records and knowledge articles on adaptivesupport.amd.com (Salesforce Experience Cloud).

Discovery reads the public sitemaps (URL + lastmod). Content is rendered in headless Chromium,
because the pages are built by JavaScript; the record's labelled fields (Description, Solution,
...) become sections.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Iterator
from urllib.parse import parse_qs, unquote, urlparse

from .. import ids as idmod
from ..browser import render_records
from ..normalize import html_to_text, split_long
from ..store import ItemRef, Section
from .base import Context, FetchResult, ResultCallback, Source, own_ids_from_slug

_SM_NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
_SKIP_FIELDS = {"title", "url name", "article number", "article record type", "language",
                "publication status", "first published date", "last published date"}
BATCH = 100


def parse_sitemap(xml_text: str) -> list[tuple[str, str]]:
    """(loc, lastmod) pairs from a sitemap or sitemap index."""
    root = ET.fromstring(xml_text)
    out = []
    for node in root.findall("sm:url", _SM_NS) + root.findall("sm:sitemap", _SM_NS):
        loc = node.findtext("sm:loc", default="", namespaces=_SM_NS).strip()
        mod = node.findtext("sm:lastmod", default="", namespaces=_SM_NS).strip()
        if loc:
            out.append((loc, mod))
    return out


def article_slug(url: str) -> str:
    path = urlparse(url).path
    m = re.search(r"/s/article/([^/?#]+)", path)
    return unquote(m.group(1)) if m else path.rsplit("/", 1)[-1]


def record_to_result(data: dict, fallback_title: str, url: str, max_chars: int) -> FetchResult:
    heading = (data.get("heading") or "").strip()
    fields = {}
    for label, html in data.get("fields") or []:
        label = label.strip()
        # The site styles labels with text-transform: uppercase, which innerText reports.
        fields[label.title() if label.isupper() else label] = html
    title = heading or html_to_text(fields.get("Title", "")) or fallback_title
    crumbs = [c for c in (data.get("crumbs") or []) if c.lower() not in ("home",)]
    path = " › ".join(["Answer Record", *crumbs]) if crumbs else "Answer Record"
    sections: list[Section] = []
    for label, html in fields.items():
        if label.lower() in _SKIP_FIELDS:
            continue
        text = html_to_text(html)
        if not text:
            continue
        for n, part in enumerate(split_long(text, max_chars)):
            sections.append(Section(
                title=f"{title} — {label}" + (f" (part {n + 1})" if n else ""),
                text=part, path=path, url=url,
            ))
    if not sections:
        # Layout changed or a non-standard article: keep the page's main text.
        text = re.sub(r"\n{3,}", "\n\n", (data.get("text") or "").strip())
        if text:
            for n, part in enumerate(split_long(text, max_chars)):
                sections.append(Section(title=title + (f" (part {n + 1})" if n else ""),
                                        text=part, path=path, url=url))
    own = [x for x in idmod.extract(title[:40]) if x[0] in ("ar", "kb")]
    return FetchResult(sections=sections, title=title, own_ids=own)


class AnswersSource(Source):
    name = "answers"
    description = "adaptivesupport.amd.com Answer Records and knowledge articles"

    def discover(self, ctx: Context, only: set[str] | None = None) -> Iterator[ItemRef]:
        base = ctx.cfg["answers"]["base_url"].rstrip("/")
        language = ctx.cfg["answers"].get("language", "en_US")
        index = parse_sitemap(ctx.http.get_text(f"{base}/s/sitemap.xml", timeout=120))
        maps = [loc for loc, _ in index if re.search(r"sitemap-topicarticle-\d+\.xml$", loc)]
        seen: set[str] = set()
        for sm in maps:
            for loc, lastmod in parse_sitemap(ctx.http.get_text(sm, timeout=180)):
                # Each article is listed once per translation (en_US, ja, zh_CN).
                lang = parse_qs(urlparse(loc).query).get("language", [language])[0]
                if lang != language:
                    continue
                slug = article_slug(loc)
                if slug in seen:
                    continue
                seen.add(slug)
                if only and slug.upper() not in only and slug.lstrip("0").upper() not in only:
                    continue
                yield ItemRef(
                    source=self.name,
                    key=slug,
                    title=slug.replace("-", " "),
                    change_key=lastmod,
                    doc_type="Answer Record",
                    updated=lastmod[:10] or None,
                    url=loc,
                    own_ids=own_ids_from_slug(slug),
                )

    def fetch(self, ctx: Context, ref: ItemRef) -> FetchResult:
        results: list = []
        self.fetch_many(ctx, [ref], lambda r, res, err: results.append((res, err)))
        res, err = results[0]
        if err:
            raise err
        return res

    def fetch_many(self, ctx: Context, refs: list[ItemRef], on_result: ResultCallback) -> None:
        c = ctx.cfg["answers"]
        max_chars = int(ctx.cfg["docs"]["max_section_chars"])
        by_url = {r.url: r for r in refs}

        def handle(url: str, data, err) -> None:
            ref = by_url[url]
            if err is not None:
                on_result(ref, None, err)
                return
            res = record_to_result(data or {}, ref.title, url, max_chars)
            res.own_ids = ref.own_ids + [x for x in res.own_ids if x not in ref.own_ids]
            if not res.sections:
                on_result(ref, None, RuntimeError("rendered page had no article text"))
            else:
                on_result(ref, res, None)

        urls = [r.url for r in refs if r.url]
        for i in range(0, len(urls), BATCH):
            render_records(
                urls[i:i + BATCH], handle,
                workers=int(c["browser_workers"]), timeout_s=float(c["page_timeout_s"]),
                storage_state=ctx.cfg.auth_path, user_agent=None,
            )
