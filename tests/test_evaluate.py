import pytest
from conftest import add_item

from geller import evaluate as ev
from geller.store import Section

GOLDEN = '''
[[q]]
id = "msg"
kind = "msg"
query = "ERROR: [Synth 8-6859] net is driven by more than one source"
relevant = [{ id = "Synth 8-6859" }]

[[q]]
id = "howto"
kind = "howto"
query = "how do I flatten the hierarchy during synthesis"
relevant = [{ doc = "UG901", title = "flatten" }]

[[q]]
id = "kb"
kind = "howto"
query = "112G long reach lane selection"
relevant = [{ source = "answers", url = "000035326" }]

[[q]]
id = "missing"
query = "something the index does not have"
relevant = [{ doc = "UG999" }]
'''


def seed(store):
    add_item(store, key="ug901", doc_id="UG901", title="Vivado Design Suite User Guide: Synthesis", sections=[
        Section(title="FLATTEN_HIERARCHY", path="UG901 › Synthesis Settings",
                text="The -flatten_hierarchy option tells the tool to flatten the hierarchy. Use rebuilt."),
        Section(title="Multi-driven nets", path="UG901 › Messages",
                text="Synthesis issues [Synth 8-6859] for this condition. Check your RTL."),
        Section(title="Driver checks", path="UG901 › Messages",
                text="A net driven by more than one source is an error; every source must be removed but one."),
    ])
    add_item(store, source="answers", key="000035326", doc_id=None, title="000035326 - Design Advisory GTM",
             sections=[Section(title="Description", text="Lane selection requirements for 112G long reach GTM.")])


@pytest.fixture
def golden(tmp_path):
    p = tmp_path / "golden.toml"
    p.write_text(GOLDEN)
    return ev.load_golden(p)


def test_load_golden_validates(tmp_path):
    p = tmp_path / "bad.toml"
    p.write_text('[[q]]\nquery = "x"\nrelevant = [{ section = 3 }]\n')
    with pytest.raises(ValueError, match="bad relevant entry"):
        ev.load_golden(p)
    p.write_text('[[q]]\nid = "a"\nquery = "x"\nrelevant = [{ doc = "UG1" }]\n' * 2)
    with pytest.raises(ValueError, match="duplicate"):
        ev.load_golden(p)


def test_resolve_targets(store, golden):
    seed(store)
    ev.resolve_all(store, golden)
    rel = {q.id: q.relevant_ids for q in golden}
    titles = {qid: {store.section(s)["title"] for s in ids} for qid, ids in rel.items()}
    assert titles["msg"] == {"Multi-driven nets"}
    assert titles["howto"] == {"FLATTEN_HIERARCHY"}
    assert titles["kb"] == {"Description"}
    assert rel["missing"] == set()
    # `page` looks at the document title only; `title` also sees it.
    assert len(ev.resolve(store, {"page": "^Vivado Design Suite"})) == 3
    assert ev.resolve(store, {"page": "Messages"}) == set()
    assert len(ev.resolve(store, {"title": "Messages"})) == 2


def test_identifier_leg_ablation(cfg, store, golden):
    seed(store)
    rep = ev.evaluate(cfg, store, golden, ["bm25", "ids"], k=10)
    assert rep["answerable"] == 3 and rep["unanswerable"] == ["missing"]
    # BM25 alone prefers the prose section; the identifier leg puts the [Synth 8-6859] section first.
    assert rep["per_question"]["msg"]["bm25"]["rank"] != 1
    assert rep["per_question"]["msg"]["ids"]["rank"] == 1
    assert rep["configs"]["ids"]["all"]["hit@1"] == 1.0
    assert rep["configs"]["ids"]["by_kind"]["howto"]["n"] == 2
    md = ev.report_md(rep, golden)
    assert "| ids | 3 |" in md and "missing" in md


class FakeLLM:
    available = True

    def __init__(self):
        self.calls = 0

    def complete(self, system, user, model, max_tokens=0):
        self.calls += 1
        return '["flatten_hierarchy rebuilt"]' if "Query:" not in user else "[1]"


def test_expansions_cached_across_configs(cfg, store, golden):
    seed(store)
    llm = FakeLLM()
    ev.evaluate(cfg, store, golden, ["expand", "rerank"], llm, k=10)
    # 3 answerable questions: one expansion each (shared by both configs) + one rerank each.
    assert llm.calls == 3 + 3


def test_config_weights(cfg):
    w = cfg["search"]["weights"]
    assert ev.config_for(cfg, "bm25")["search"]["weights"] == [w[0], w[1], 0.0, 0.0, w[4]]
    assert ev.config_for(cfg, "enrich")["search"]["weights"] == w
    assert ev.config_for(cfg, "ids", search={"min_coverage": 0.0})["search"]["min_coverage"] == 0.0
    assert cfg["search"]["weights"] == w  # the base config is not modified


def test_pool_and_reused_expansions(cfg, store, golden):
    seed(store)
    llm = FakeLLM()
    rep = ev.evaluate(cfg, store, golden, ["ids", "expand"], llm, k=10)
    pooled = ev.pool(rep, golden)
    assert {s for q in golden for s in q.relevant_ids} <= pooled
    assert all(h in pooled for pq in rep["per_question"].values() for h in pq["ids"]["hits"])
    assert len(rep["expansions"]) == 3 and llm.calls == 3
    # A second run with the saved expansions asks the model for nothing.
    rep2 = ev.evaluate(cfg, store, golden, ["expand"], llm, k=10, expansions=rep["expansions"])
    assert llm.calls == 3 and rep2["configs"]["expand"] == rep["configs"]["expand"]


def test_pending_enrichment_restricted_to_sections(store):
    seed(store)
    ids = [r["id"] for r in store.pending_enrichment(["docs", "answers"], 100)]
    assert len(ids) >= 2
    assert [r["id"] for r in store.pending_enrichment(["docs"], 100, [ids[0]])] == [ids[0]]
    assert store.pending_enrichment(["docs"], 100, []) == []


def test_rescore_uses_saved_hits(cfg, store, golden, tmp_path):
    seed(store)
    rep = ev.evaluate(cfg, store, golden, ["bm25"], k=10)
    assert rep["per_question"]["msg"]["bm25"]["rank"] != 1
    # A pooled judgment marks the prose section relevant too; rescoring needs no new search.
    first = rep["per_question"]["msg"]["bm25"]["hits"][0]
    title = store.section(first)["title"]
    p = tmp_path / "g2.toml"
    p.write_text(GOLDEN.replace('relevant = [{ id = "Synth 8-6859" }]',
                                f'relevant = [{{ id = "Synth 8-6859" }}, {{ doc = "UG901", title = "^{title} ›" }}]'))
    golden2 = ev.load_golden(p)
    out = ev.rescore(rep, store, golden2)
    assert out["per_question"]["msg"]["bm25"]["rank"] == 1
    assert out["per_question"]["msg"]["bm25"]["hits"] == rep["per_question"]["msg"]["bm25"]["hits"]
    assert out["configs"]["bm25"]["all"]["hit@1"] > rep["configs"]["bm25"]["all"]["hit@1"]


def test_pooled_marker_is_provenance_only(tmp_path, store):
    seed(store)
    p = tmp_path / "g.toml"
    p.write_text('[[q]]\nid = "a"\nquery = "x"\nrelevant = [{ doc = "UG901", title = "^Driver checks ›", pooled = true }]\n')
    q = ev.load_golden(p)
    ev.resolve_all(store, q)
    assert len(q[0].relevant_ids) == 1
    p.write_text('[[q]]\nid = "a"\nquery = "x"\nrelevant = [{ pooled = true }]\n')
    with pytest.raises(ValueError):
        ev.load_golden(p)


def test_include_unanswerable_records_hits_without_scoring(cfg, store, golden):
    seed(store)
    golden[3].query = "synthesis flatten hierarchy"  # "missing": no relevant section, but has hits
    rep = ev.evaluate(cfg, store, golden, ["ids"], k=10, include_unanswerable=True)
    assert rep["per_question"]["missing"]["ids"]["hits"]
    assert rep["configs"]["ids"]["all"]["n"] == 3  # metrics still over the answerable three
    md = ev.report_md(rep, golden)
    assert "**missing**" not in md and "Not answerable from the index (1): missing" in md
