"""Source adapters. Each one discovers ItemRefs cheaply and fetches sections for new or changed items."""

from __future__ import annotations

from .base import Context, FetchResult, Source


def all_sources() -> dict[str, Source]:
    from .answers import AnswersSource
    from .docs import DocsSource
    from .pdfs import PdfsSource
    from .portal import PortalSource
    from .wiki import WikiSource

    srcs = [DocsSource(), PortalSource(), PdfsSource(), AnswersSource(), WikiSource()]
    return {s.name: s for s in srcs}


__all__ = ["Context", "FetchResult", "Source", "all_sources"]
