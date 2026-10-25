"""Retrieval: exact identifiers + BM25 (FTS5), optional Haiku query expansion and rerank, RRF fusion."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field

from . import ids as idmod
from .config import Config
from .llm import LLM, LLMError, extract_json
from .store import Store

STOPWORDS = set("""
a an and are as at be been but by can could did do does doing for from had has have how i if in
into is it its me my no not of on or our should so such than that the their them then there these
they this to too up use used using via was we were what when where which while who why will with
would you your get got set vs about any all also may might must need needs one two
""".split())

_TOKEN = re.compile(r"[A-Za-z0-9_]+")
_PHRASE = re.compile(r'"([^"]+)"')


@dataclass
class Filters:
    sources: list[str] = field(default_factory=list)
    doc_id: str | None = None
    release: str | None = None
    doc_type: str | None = None
    all_versions: bool = False

    def sql(self) -> tuple[str, list]:
        where, params = [], []
        if self.all_versions:
            where.append("i.status IN ('indexed', 'superseded')")
        elif self.release:
            where.append("i.status IN ('indexed', 'superseded') AND i.release = ?")
            params.append(self.release)
        else:
            where.append("i.status = 'indexed' AND i.latest = 1")
        if self.sources:
            where.append(f"i.source IN ({','.join('?' * len(self.sources))})")
            params.extend(self.sources)
        if self.doc_id:
            where.append("UPPER(i.doc_id) = ?")
            params.append(self.doc_id.upper())
        if self.doc_type:
            where.append("i.doc_type = ?")
            params.append(self.doc_type)
        return " AND ".join(where), params


@dataclass
class Hit:
    section_id: int
    score: float
    source: str
    doc_id: str | None
    doc_title: str
    title: str
    path: str
    release: str | None
    version: str | None
    doc_type: str | None
    updated: str | None
    url: str | None
    page: int | None
    snippet: str
    matched_ids: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


def fts_query(text: str) -> str | None:
    """Turn free text into a safe FTS5 query: quoted phrases kept, other terms OR-ed."""
    parts: list[str] = []
    for ph in _PHRASE.findall(text):
        toks = _TOKEN.findall(ph)
        if toks:
            parts.append('"' + " ".join(toks) + '"')
    rest = _PHRASE.sub(" ", text)
    seen: set[str] = set()
    for tok in _TOKEN.findall(rest):
        low = tok.lower()
        if low in STOPWORDS or (len(low) < 2 and not low.isdigit()) or low in seen:
            continue
        seen.add(low)
        parts.append(f'"{tok}"')
    if not parts:
        return None
    return " OR ".join(parts[:40])


def _query_terms(text: str) -> list[str]:
    return [t.lower() for t in _TOKEN.findall(text) if t.lower() not in STOPWORDS and len(t) > 2]


def make_snippet(body: str, terms: list[str], width: int) -> str:
    flat = re.sub(r"\s+", " ", body).strip()
    if len(flat) <= width:
        return flat
    low = flat.lower()
    best, best_score = 0, -1
    positions = sorted(p for t in terms for p in [low.find(t)] if p >= 0)
    for p in positions:
        window = low[max(0, p - width // 3): p - width // 3 + width]
        score = sum(1 for t in terms if t in window)
        if score > best_score:
            best, best_score = p, score
    start = max(0, best - width // 3)
    end = min(len(flat), start + width)
    out = flat[start:end]
    return ("… " if start > 0 else "") + out + (" …" if end < len(flat) else "")


def rrf(lists: list[list[int]], k: int = 60, weights: list[float] | None = None) -> list[tuple[int, float]]:
    scores: dict[int, float] = {}
    for li, lst in enumerate(lists):
        w = weights[li] if weights else 1.0
        for rank, sid in enumerate(lst):
            scores[sid] = scores.get(sid, 0.0) + w / (k + rank + 1)
    return sorted(scores.items(), key=lambda x: -x[1])


class Searcher:
    def __init__(self, cfg: Config, store: Store, llm: LLM | None = None):
        self.cfg = cfg
        self.store = store
        self.llm = llm

    # ---------------------------------------------------------------- legs
    def bm25(self, query: str, f: Filters, limit: int) -> list[int]:
        q = fts_query(query)
        if not q:
            return []
        where, params = f.sql()
        w = self.cfg["search"]["weights"]
        # Heading-only stubs ("Ch. 1: Introduction", wiki "Related Links") match on title and path
        # alone and win on length normalization; the identifier leg still reaches them.
        min_chars = int(self.cfg["search"].get("min_section_chars", 0))
        if min_chars > 0:
            where += " AND s.chars >= ?"
            params.append(min_chars)
        sql = (
            "SELECT s.id FROM fts JOIN sections s ON s.id = fts.rowid JOIN items i ON i.id = s.item_id "
            f"WHERE fts MATCH ? AND {where} ORDER BY bm25(fts, ?, ?, ?, ?, ?) LIMIT ?"
        )
        rows = self.store.db.execute(sql, [q, *params, *w, limit]).fetchall()
        return [r[0] for r in rows]

    def id_hits(self, norms: list[str], f: Filters, limit: int) -> list[int]:
        if not norms:
            return []
        where, params = f.sql()
        sql = (
            "SELECT x.section_id, MAX(x.own) AS own, COUNT(*) AS n FROM ids x "
            "JOIN sections s ON s.id = x.section_id JOIN items i ON i.id = s.item_id "
            f"WHERE x.norm IN ({','.join('?' * len(norms))}) AND {where} "
            "GROUP BY x.section_id ORDER BY own DESC, n DESC, i.updated DESC LIMIT ?"
        )
        return [r[0] for r in self.store.db.execute(sql, [*norms, *params, limit]).fetchall()]

    # ---------------------------------------------------------------- model helpers
    def expand(self, query: str) -> list[str]:
        system = (
            "You turn an FPGA engineer's question or pasted error message into keyword queries for a "
            "BM25 index of AMD/Xilinx documentation (Vivado, Vitis, HLS, IP product guides, device "
            "guides, Answer Records). Reply with a JSON array of at most 4 short keyword queries. "
            "Include likely message IDs, Tcl commands, property names, IP names, document IDs "
            "(UG/PG/DS) and synonyms. No prose."
        )
        try:
            data = extract_json(self.llm.complete(system, query, "cheap", max_tokens=300))
        except LLMError:
            return []
        return [str(x) for x in data if isinstance(x, (str, int))][:4] if isinstance(data, list) else []

    def rerank(self, query: str, hits: list[Hit], k: int) -> list[Hit]:
        system = (
            "Rank documentation excerpts by how directly they answer an FPGA engineer's query. "
            "Reply with a JSON array of excerpt numbers, most relevant first, omitting irrelevant ones."
        )
        lines = [
            f"[{n}] {h.doc_id or h.source} — {h.title} ({h.path})\n{h.snippet}"
            for n, h in enumerate(hits, 1)
        ]
        user = f"Query: {query}\n\nExcerpts:\n" + "\n\n".join(lines)
        try:
            order = extract_json(self.llm.complete(system, user, "cheap", max_tokens=200))
        except LLMError:
            return hits[:k]
        picked, seen = [], set()
        for n in order if isinstance(order, list) else []:
            try:
                idx = int(n) - 1
            except (TypeError, ValueError):
                continue
            if 0 <= idx < len(hits) and idx not in seen:
                seen.add(idx)
                picked.append(hits[idx])
        picked += [h for i, h in enumerate(hits) if i not in seen]
        return picked[:k]

    # ---------------------------------------------------------------- public
    def materialize(self, ranked: list[tuple[int, float]], terms: list[str],
                    id_norms: list[str]) -> list[Hit]:
        width = int(self.cfg["search"]["snippet_chars"])
        hits = []
        for sid, score in ranked:
            row = self.store.section(sid)
            if not row:
                continue
            matched = []
            if id_norms:
                matched = [
                    idmod.display(r[0]) for r in self.store.db.execute(
                        f"SELECT norm FROM ids WHERE section_id=? AND norm IN ({','.join('?' * len(id_norms))})",
                        [sid, *id_norms],
                    )
                ]
            snip_terms = terms + [m.lower().strip("[]") for m in matched]
            hits.append(Hit(
                section_id=sid, score=round(score, 5), source=row["source"], doc_id=row["doc_id"],
                doc_title=row["item_title"], title=row["title"] or row["item_title"],
                path=row["path"] or "", release=row["release"], version=row["version"],
                doc_type=row["doc_type"], updated=None, url=row["url"] or row["item_url"],
                page=row["page"], snippet=make_snippet(row["body"], snip_terms, width),
                matched_ids=matched,
            ))
        return hits

    @staticmethod
    def coverage(hit: Hit, body: str, terms: list[str]) -> float:
        """Fraction of distinct query terms present in the hit (identifier matches count as full)."""
        if hit.matched_ids:
            return 1.0
        uniq = set(terms)
        if not uniq:
            return 1.0
        hay = set(_TOKEN.findall(f"{hit.title} {hit.path} {body}".lower()))
        # Crude stemming so "constraints" matches "constraint".
        hay |= {w.rstrip("s") for w in hay}
        return sum(1 for t in uniq if t in hay or t.rstrip("s") in hay) / len(uniq)

    def search(self, query: str, f: Filters | None = None, k: int | None = None,
               expand: bool = False, rerank: bool = False, min_coverage: float | None = None) -> list[Hit]:
        hits = self._search(query, f, k, expand, rerank)
        floor = float(self.cfg["search"].get("min_coverage", 0.0)) if min_coverage is None else min_coverage
        if floor <= 0:
            return hits
        terms = _query_terms(query)
        kept = []
        for h in hits:
            row = self.store.db.execute("SELECT body, keywords FROM fts WHERE rowid=?", (h.section_id,)).fetchone()
            text = f"{row['body']} {row['keywords']}" if row else ""
            if self.coverage(h, text, terms) >= floor:
                kept.append(h)
        return kept

    def _search(self, query: str, f: Filters | None, k: int | None, expand: bool, rerank: bool) -> list[Hit]:
        f = f or Filters()
        k = k or int(self.cfg["search"]["k"])
        depth = max(k * 4, 24)
        id_norms = [norm for _, norm in idmod.extract(query) if not norm.startswith("doc:")]
        lists, weights = [], []
        ih = self.id_hits(id_norms, f, depth)
        if ih:
            lists.append(ih)
            weights.append(2.0)
        lists.append(self.bm25(query, f, depth))
        weights.append(1.0)
        terms = _query_terms(query)
        if expand and self.llm and self.llm.available:
            for q in self.expand(query):
                lists.append(self.bm25(q, f, depth))
                weights.append(0.7)
                terms += _query_terms(q)
        ranked = rrf(lists, weights=weights)
        if rerank and self.llm and self.llm.available:
            pool = self.materialize(ranked[:20], terms, id_norms)
            return self.rerank(query, pool, k)
        return self.materialize(ranked[:k], terms, id_norms)

    def lookup(self, raw: str, f: Filters | None = None, k: int = 8) -> dict:
        """Exact identifier lookup. Documents come from the manifest; IDs from the identifier index."""
        f = f or Filters()
        norms = idmod.normalize_query_id(raw)
        out: dict = {"query": raw, "normalized": norms, "documents": [], "hits": []}
        for norm in norms:
            if norm.startswith("doc:"):
                did = norm.split(":", 1)[1].upper()
                where, params = Filters(f.sources, did, f.release, f.doc_type, True).sql()
                rows = self.store.db.execute(
                    "SELECT i.*, (SELECT COUNT(*) FROM sections s WHERE s.item_id=i.id) AS n_sections "
                    f"FROM items i WHERE {where} ORDER BY i.latest DESC, i.release DESC", params,
                ).fetchall()
                out["documents"] += [
                    {"doc_id": r["doc_id"], "title": r["title"], "release": r["release"],
                     "version": r["version"], "latest": bool(r["latest"]), "status": r["status"],
                     "updated": r["updated"], "url": r["url"], "source": r["source"],
                     "sections": r["n_sections"], "item_id": r["id"]}
                    for r in rows
                ]
        id_norms = [n for n in norms if not n.startswith("doc:")]
        if id_norms:
            ranked = [(sid, 1.0) for sid in self.id_hits(id_norms, f, k)]
            out["hits"] = self.materialize(ranked, [], id_norms)
        return out
