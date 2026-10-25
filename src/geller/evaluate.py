"""Retrieval-quality evaluation against a golden question set.

A golden set is a TOML file of `[[q]]` tables:

    [[q]]
    id = "bd-41-237-text"
    kind = "msg-text"                # free label; metrics are also reported per kind
    query = "Bus Interface property FREQ_HZ does not match between ..."
    relevant = [{ id = "BD 41-237" }, { doc = "UG994", title = "FREQ_HZ" }]

A section is relevant when it matches every field of any one `relevant` entry: `doc` (document
ID), `source`, `title` (regex over section title, path and document title, case-insensitive),
`page` (regex over the document or wiki page title only), `url` (substring of the section or
document URL) and `id` (the section contains that identifier: message, check, AR or KB number).
`pooled = true` records that an entry came from a pooled relevance judgment (see `pool`). Relevance is resolved from the index itself, not from search
results, so every configuration is scored against the same ground truth. Queries with no relevant
section in the index are listed and left out of the metrics.

Configurations are cumulative, as in the plan: `bm25` (title, path and body only), `ids` (plus the
identifier leg and the identifier column), `enrich` (plus Haiku's keyword column), `expand` (plus
query expansion), `rerank` (plus Haiku rerank of the top 20).
"""

from __future__ import annotations

import copy
import re
import tomllib
from dataclasses import dataclass, field

from . import ids as idmod
from .config import Config
from .search import Filters, Hit, Searcher
from .store import Store

CONFIGS: dict[str, dict[str, bool]] = {
    "bm25": {"ids": False, "keywords": False, "expand": False, "rerank": False},
    "ids": {"ids": True, "keywords": False, "expand": False, "rerank": False},
    "enrich": {"ids": True, "keywords": True, "expand": False, "rerank": False},
    "expand": {"ids": True, "keywords": True, "expand": True, "rerank": False},
    "rerank": {"ids": True, "keywords": True, "expand": True, "rerank": True},
}
OFFLINE_CONFIGS = ["bm25", "ids", "enrich"]
TARGET_KEYS = {"doc", "source", "title", "page", "url", "id"}
# Provenance only, ignored when matching: `pooled = true` marks a section added by a pooled
# relevance judgment rather than written from where the answer should be documented.
META_KEYS = {"pooled"}
# search.weights order: title, path, ids, keywords, body
_W_IDS, _W_KEYWORDS = 2, 3


@dataclass
class Question:
    id: str
    query: str
    kind: str
    relevant: list[dict]
    relevant_ids: set[int] = field(default_factory=set)


def load_golden(path) -> list[Question]:
    with open(path, "rb") as f:
        data = tomllib.load(f)
    out, seen = [], set()
    for n, q in enumerate(data.get("q", []), 1):
        qid = str(q.get("id") or f"q{n}")
        if qid in seen:
            raise ValueError(f"duplicate question id {qid!r}")
        seen.add(qid)
        if not q.get("query") or not q.get("relevant"):
            raise ValueError(f"question {qid!r} needs `query` and `relevant`")
        for t in q["relevant"]:
            bad = set(t) - TARGET_KEYS - META_KEYS
            if bad or not set(t) & TARGET_KEYS:
                raise ValueError(f"question {qid!r}: bad relevant entry {t!r} (keys: {sorted(TARGET_KEYS)})")
        out.append(Question(qid, q["query"], str(q.get("kind", "")), list(q["relevant"])))
    return out


def resolve(store: Store, target: dict) -> set[int]:
    """Section IDs in the searchable index (latest, indexed) matching every field of `target`."""
    where, params = Filters().sql()
    sql = ("SELECT s.id, s.title, s.path, i.title AS item_title FROM sections s "
           f"JOIN items i ON i.id = s.item_id WHERE {where}")
    if "doc" in target:
        sql += " AND UPPER(i.doc_id) = ?"
        params.append(str(target["doc"]).upper())
    if "source" in target:
        sql += " AND i.source = ?"
        params.append(target["source"])
    if "url" in target:
        sql += " AND (instr(s.url, ?) > 0 OR instr(i.url, ?) > 0)"
        params += [target["url"], target["url"]]
    if "id" in target:
        norms = idmod.normalize_query_id(str(target["id"]))
        if not norms:
            raise ValueError(f"not an identifier: {target['id']!r}")
        sql += f" AND s.id IN (SELECT section_id FROM ids WHERE norm IN ({','.join('?' * len(norms))}))"
        params += norms
    rx = re.compile(target["title"], re.I) if "title" in target else None
    rx_page = re.compile(target["page"], re.I) if "page" in target else None
    return {
        r["id"] for r in store.db.execute(sql, params)
        if (not rx or rx.search(f"{r['title'] or ''} › {r['path'] or ''} › {r['item_title'] or ''}"))
        and (not rx_page or rx_page.search(r["item_title"] or ""))
    }


def resolve_all(store: Store, questions: list[Question]) -> None:
    for q in questions:
        q.relevant_ids = set().union(*(resolve(store, t) for t in q.relevant))


class EvalSearcher(Searcher):
    """Searcher with the identifier leg switchable and query expansions cached across configs."""

    def __init__(self, cfg: Config, store: Store, llm, use_ids: bool, expansions: dict[str, list[str]]):
        super().__init__(cfg, store, llm)
        self.use_ids = use_ids
        self.expansions = expansions

    def id_hits(self, norms, f, limit):
        return super().id_hits(norms, f, limit) if self.use_ids else []

    def materialize(self, ranked, terms, id_norms):
        # Without the identifier leg, identifier matches must not pass the coverage floor either.
        return super().materialize(ranked, terms, id_norms if self.use_ids else [])

    def expand(self, query):
        if query not in self.expansions:
            self.expansions[query] = super().expand(query)
        return self.expansions[query]


def config_for(cfg: Config, name: str, weights: list[float] | None = None,
               search: dict | None = None) -> Config:
    """`cfg` with the config's legs switched off and `search` settings (min_coverage, ...) overridden."""
    spec = CONFIGS[name]
    data = copy.deepcopy(cfg.data)
    w = list(weights or data["search"]["weights"])
    if not spec["ids"]:
        w[_W_IDS] = 0.0
    if not spec["keywords"]:
        w[_W_KEYWORDS] = 0.0
    data["search"].update(search or {})
    data["search"]["weights"] = w
    return Config(data, cfg.root)


def first_rank(hits: list[Hit], relevant: set[int]) -> int | None:
    for n, h in enumerate(hits, 1):
        if h.section_id in relevant:
            return n
    return None


def metrics(ranks: list[int | None]) -> dict:
    n = len(ranks)
    if not n:
        return {"n": 0}
    return {
        "n": n,
        "hit@1": sum(1 for r in ranks if r and r <= 1) / n,
        "hit@5": sum(1 for r in ranks if r and r <= 5) / n,
        "hit@10": sum(1 for r in ranks if r and r <= 10) / n,
        "mrr@10": sum(1.0 / r for r in ranks if r and r <= 10) / n,
    }


def evaluate(cfg: Config, store: Store, questions: list[Question], configs: list[str], llm=None,
             k: int = 10, weights: list[float] | None = None, search: dict | None = None,
             progress=None, expansions: dict[str, list[str]] | None = None,
             include_unanswerable: bool = False) -> dict:
    """Run every config over the answerable questions; return metrics and per-question ranks.

    `expansions` ({query: [keyword queries]}, e.g. from an earlier report) are reused instead of
    asking the model again, so two runs differ only in what changed between them.
    `include_unanswerable` also searches questions with no known relevant section, so pooled
    judgment can find answers for them; they are recorded but left out of the metrics."""
    resolve_all(store, questions)
    answerable = [q for q in questions if q.relevant_ids]
    run = questions if include_unanswerable else answerable
    expansions = dict(expansions or {})
    report: dict = {
        "k": k, "search": search or {}, "questions": len(questions), "answerable": len(answerable),
        "unanswerable": [q.id for q in questions if not q.relevant_ids],
        "configs": {}, "per_question": {q.id: {"kind": q.kind, "n_relevant": len(q.relevant_ids)}
                                        for q in run},
    }
    for name in configs:
        spec = CONFIGS[name]
        s = EvalSearcher(config_for(cfg, name, weights, search), store, llm, spec["ids"], expansions)
        ranks: dict[str, int | None] = {}
        for q in run:
            hits = s.search(q.query, k=k, expand=spec["expand"], rerank=spec["rerank"])
            rank = first_rank(hits, q.relevant_ids)
            if q.relevant_ids:
                ranks[q.id] = rank
            report["per_question"][q.id][name] = {
                "rank": rank,
                "top": [f"{h.doc_id or h.source}: {h.title}" for h in hits[:3]],
                "hits": [h.section_id for h in hits],  # for pooled relevance judgments
            }
            if progress:
                progress(name, q.id)
        kinds = sorted({q.kind for q in answerable})
        report["expansions"] = expansions
        report["configs"][name] = {
            "all": metrics(list(ranks.values())),
            "by_kind": {kd: metrics([ranks[q.id] for q in answerable if q.kind == kd]) for kd in kinds},
        }
    return report


def rescore(report: dict, store: Store, questions: list[Question]) -> dict:
    """Re-score a saved report against the golden set as it is now (e.g. after pooled judgments
    added relevant sections), from the hits it recorded: no searches and no model calls, so
    expansions and reranks stay exactly as they were. Questions the report never ran are skipped."""
    resolve_all(store, questions)
    out = copy.deepcopy(report)
    ran = [q for q in questions if q.relevant_ids and q.id in report["per_question"]]
    out["answerable"] = len(ran)
    out["questions"] = len(questions)
    out["unanswerable"] = [q.id for q in questions if not q.relevant_ids]
    out["not_run"] = [q.id for q in questions if q.relevant_ids and q.id not in report["per_question"]]
    out["per_question"] = {q.id: report["per_question"][q.id] for q in ran}
    kinds = sorted({q.kind for q in ran})
    for name in report["configs"]:
        ranks = {}
        for q in ran:
            pq = out["per_question"][q.id]
            pq["n_relevant"] = len(q.relevant_ids)
            ranks[q.id] = next((n for n, sid in enumerate(pq[name]["hits"], 1) if sid in q.relevant_ids), None)
            pq[name]["rank"] = ranks[q.id]
        out["configs"][name] = {
            "all": metrics(list(ranks.values())),
            "by_kind": {kd: metrics([ranks[q.id] for q in ran if q.kind == kd]) for kd in kinds},
        }
    return out


def pool(report: dict, questions: list[Question]) -> set[int]:
    """Every relevant section plus every section any config retrieved: what to enrich (or judge)
    so that all configs are measured on the same footing."""
    out: set[int] = set()
    for q in questions:
        out |= q.relevant_ids
    for pq in report["per_question"].values():
        for name in report["configs"]:
            out.update(pq.get(name, {}).get("hits", []))
    return out


def report_md(report: dict, questions: list[Question], show_misses: bool = True) -> str:
    cols = ["hit@1", "hit@5", "hit@10", "mrr@10"]
    lines = [(f"### geller eval: {report['answerable']} of {report['questions']} questions answerable "
              f"from the index, k={report['k']}"), "",
             "| config | n | " + " | ".join(cols) + " |", "|---|---|" + "---|" * len(cols)]
    for name, r in report["configs"].items():
        m = r["all"]
        lines.append(f"| {name} | {m['n']} | " + " | ".join(f"{m[c]:.3f}" for c in cols) + " |")
    kinds = sorted({kd for r in report["configs"].values() for kd in r["by_kind"]})
    if len(kinds) > 1:
        lines += ["", "hit@5 by kind:", "",
                  "| config | " + " | ".join(f"{kd} (n={next(iter(report['configs'].values()))['by_kind'][kd]['n']})"
                                              for kd in kinds) + " |",
                  "|---|" + "---|" * len(kinds)]
        for name, r in report["configs"].items():
            lines.append(f"| {name} | " + " | ".join(f"{r['by_kind'][kd]['hit@5']:.3f}" for kd in kinds) + " |")
    if report["unanswerable"]:
        lines += ["", f"Not answerable from the index ({len(report['unanswerable'])}): "
                  + ", ".join(report["unanswerable"])]
    if show_misses and report["configs"]:
        last = list(report["configs"])[-1]
        byid = {q.id: q for q in questions}
        misses = [(qid, pq) for qid, pq in report["per_question"].items()
                  if pq["n_relevant"] and not (pq[last]["rank"] and pq[last]["rank"] <= 5)]
        if misses:
            lines += ["", f"Misses at 5 for `{last}` ({len(misses)}):", ""]
            for qid, pq in misses:
                top = "; ".join(pq[last]["top"]) or "no results"
                lines.append(f"- **{qid}** (rank {pq[last]['rank'] or '-'}, {pq['n_relevant']} relevant): "
                             f"{byid[qid].query[:90]} → {top}")
    return "\n".join(lines)


def check_md(questions: list[Question]) -> str:
    lines = ["| id | kind | relevant sections | query |", "|---|---|---|---|"]
    for q in questions:
        lines.append(f"| {q.id} | {q.kind} | {len(q.relevant_ids)} | {q.query[:80]} |")
    n = sum(1 for q in questions if q.relevant_ids)
    lines.append(f"\n{n} of {len(questions)} questions have at least one relevant section in the index.")
    return "\n".join(lines)
