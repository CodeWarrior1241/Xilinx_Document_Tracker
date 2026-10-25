from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Iterator

from ..config import Config
from ..docnav import parse_release  # noqa: F401 - re-exported for the sources
from ..http import Http
from ..store import ItemRef, Section, Store


@dataclass
class Context:
    cfg: Config
    store: Store
    http: Http
    # Debug/smoke-test knobs, e.g. {"max_topics": 20}.
    opts: dict = field(default_factory=dict)


@dataclass
class FetchResult:
    sections: list[Section]
    title: str | None = None                      # replaces the discovery title when set
    own_ids: list[tuple[str, str]] = field(default_factory=list)
    meta: dict = field(default_factory=dict)      # merged into the item's metadata (e.g. ETag)
    not_modified: bool = False                    # revalidation said the stored copy is current


ResultCallback = Callable[[ItemRef, "FetchResult | None", "Exception | None"], None]


class Source:
    name = "base"
    description = ""
    # True when fetch() honours ref.meta["etag"] with a conditional request (`sync --revalidate`).
    supports_revalidate = False

    def enabled(self, cfg: Config) -> bool:
        return bool(cfg[self.name].get("enabled", True))

    def discover(self, ctx: Context, only: set[str] | None = None) -> Iterator[ItemRef]:
        raise NotImplementedError

    def fetch(self, ctx: Context, ref: ItemRef) -> FetchResult:
        raise NotImplementedError

    def fetch_many(self, ctx: Context, refs: list[ItemRef], on_result: ResultCallback) -> None:
        """Fetch refs one at a time. Sources with cheaper batch paths override this."""
        for ref in refs:
            try:
                res = self.fetch(ctx, ref)
            except Exception as e:  # noqa: BLE001 - recorded per item, sync continues
                on_result(ref, None, e)
            else:
                on_result(ref, res, None)


def release_wanted(latest: bool, release: str, wanted: list[str]) -> bool:
    if latest and "latest" in wanted:
        return True
    return bool(release) and release in wanted


def first(md: dict, key: str, default: str = "") -> str:
    vals = md.get(key) or []
    return str(vals[0]) if vals else default


def id_prefix(doc_id: str) -> str:
    m = re.match(r"[A-Za-z]+", doc_id or "")
    return m.group(0).upper() if m else ""


def in_scope(doc_id: str, title: str, doc_type: str, products: list[str], c: dict) -> bool:
    """Shared docs.amd.com scope rules: adaptive-computing ID prefixes, product and title exclusions."""
    if id_prefix(doc_id) not in {p.upper() for p in c.get("id_prefixes", [])}:
        return False
    prods = " ".join(products).lower()
    if any(x.lower() in prods for x in c.get("exclude_products", [])):
        return False
    t = (title or "").lower()
    if any(x.lower() in t for x in c.get("exclude_title_patterns", [])):
        return False
    inc = c.get("include_types") or []
    if inc and doc_type not in inc:
        return False
    if doc_type and doc_type in (c.get("exclude_types") or []):
        return False
    return True


def own_ids_from_slug(slug: str) -> list[tuple[str, str]]:
    """AR/KB identity from a URL slug: 000035326 -> kb, 66780 -> ar."""
    if re.fullmatch(r"0000\d{5}", slug):
        return [("kb", f"kb:{slug}")]
    if re.fullmatch(r"\d{4,6}", slug):
        return [("ar", f"ar:{int(slug)}")]
    return []
