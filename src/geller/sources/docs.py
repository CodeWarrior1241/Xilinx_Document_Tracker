"""Books and other PDFs listed in the DocNav catalogue, downloaded from download.amd.com.

This is what DocNav itself does when a user updates the catalogue and downloads documents: the
catalogue (docnav.py) says which PDFs exist and at which version; the PDFs come from AMD's DocNav
CDN, which serves them anonymously with ETags. Parsing follows each PDF's bookmark tree, which in
AMD's books mirrors the online topics one-to-one.
"""

from __future__ import annotations

import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from typing import Iterator

from .. import docnav
from ..store import ItemRef
from .base import Context, FetchResult, ResultCallback, Source, in_scope, release_wanted
from .pdfs import pdf_sections

CHUNK = 16  # documents in flight at once: bounds memory to a few dozen PDFs


def folders_excluded(folders: list[str], excluded: set[str]) -> bool:
    """True only if every catalogue folder the document appears in is excluded."""
    return bool(folders) and all(f in excluded for f in folders)


def _parse(data: bytes, label: str, url: str, pages_per_section: int, max_chars: int):
    # Module-level so the process pool can pickle it.
    return pdf_sections(data, label, url, pages_per_section, max_chars)


class DocsSource(Source):
    name = "docs"
    description = "DocNav catalogue: books and PDFs from download.amd.com"
    supports_revalidate = True

    def discover(self, ctx: Context, only: set[str] | None = None) -> Iterator[ItemRef]:
        c = ctx.cfg["docs"]
        excluded = set(c.get("exclude_folders") or [])
        for rec in docnav.load(ctx.cfg):
            if not rec.download_url.lower().endswith(".pdf"):
                continue
            if not release_wanted(rec.latest, rec.release, c["releases"]):
                continue
            if not in_scope(rec.doc_id, rec.title, rec.doc_type, [], c):
                continue
            if folders_excluded(rec.folders, excluded):
                continue
            if only and rec.doc_id.upper() not in only:
                continue
            yield ItemRef(
                source=self.name,
                key=rec.key,
                title=rec.title,
                change_key=f"{rec.version}|{rec.revision_date}|{rec.filesize or ''}",
                doc_id=rec.doc_id,
                doc_type=rec.doc_type or None,
                release=rec.release or None,
                version=rec.version or None,
                latest=rec.latest,
                updated=rec.revision_date or None,
                url=rec.web_url or rec.download_url,
                meta={"download_url": rec.download_url, "folders": rec.folders,
                      "fluidtopics_id": rec.fluidtopics_id, "filesize": rec.filesize},
            )

    def _download(self, ctx: Context, ref: ItemRef):
        # download.amd.com (Akamai NetStorage) answers If-Modified-Since with 304 but ignores
        # If-None-Match (checked 2026-10-09), so revalidation sends both validators.
        reval = bool(ref.meta.get("revalidate"))
        return ctx.http.fetch_file(
            ref.meta["download_url"], max_bytes=int(ctx.cfg["docs"]["max_bytes"]),
            etag=ref.meta.get("etag") if reval else None,
            last_modified=ref.meta.get("last_modified") if reval else None,
        )

    def fetch(self, ctx: Context, ref: ItemRef) -> FetchResult:
        out: list = []
        self.fetch_many(ctx, [ref], lambda r, res, err: out.append((res, err)))
        res, err = out[0]
        if err:
            raise err
        return res

    def fetch_many(self, ctx: Context, refs: list[ItemRef], on_result: ResultCallback) -> None:
        c = ctx.cfg["docs"]
        parse_workers = int(c.get("parse_workers") or 0) or min(4, os.cpu_count() or 1)
        dl_workers = max(1, int(c.get("download_workers", 2)))
        pps, max_chars = int(c["pages_per_section"]), int(c["max_section_chars"])
        # spawn, not fork: the parent has downloader threads running.
        mp = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(max_workers=parse_workers, mp_context=mp) as pool, \
                ThreadPoolExecutor(max_workers=dl_workers) as dl:
            for i in range(0, len(refs), CHUNK):
                chunk = refs[i:i + CHUNK]
                downloads = {dl.submit(self._download, ctx, r): r for r in chunk}
                parses = {}
                for fut in as_completed(downloads):
                    ref = downloads[fut]
                    try:
                        status, data, headers = fut.result()
                    except Exception as e:  # noqa: BLE001 - recorded per item
                        on_result(ref, None, e)
                        continue
                    meta = {"etag": headers.get("ETag"), "last_modified": headers.get("Last-Modified")}
                    if status == 304:
                        on_result(ref, FetchResult(sections=[], meta=meta, not_modified=True), None)
                        continue
                    meta["bytes"] = len(data)
                    label = f"{ref.doc_id}: {ref.title}" if ref.doc_id else ref.title
                    parses[pool.submit(_parse, data, label, ref.meta["download_url"], pps, max_chars)] = (ref, meta)
                for fut in as_completed(parses):
                    ref, meta = parses[fut]
                    try:
                        sections = fut.result()
                    except Exception as e:  # noqa: BLE001
                        on_result(ref, None, e)
                        continue
                    if not sections:
                        on_result(ref, None, RuntimeError("no extractable text (scanned or empty PDF)"))
                    else:
                        on_result(ref, FetchResult(sections=sections, meta=meta), None)
