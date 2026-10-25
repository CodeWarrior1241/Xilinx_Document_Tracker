from conftest import add_item

from geller.search import Filters, Searcher, fts_query, rrf
from geller.store import Section


def seed(store):
    add_item(store, key="ug901", doc_id="UG901", title="Vivado Design Suite User Guide: Synthesis", sections=[
        Section(title="FLATTEN_HIERARCHY", path="UG901 › Synthesis Settings",
                text="The -flatten_hierarchy option tells the tool to flatten the hierarchy. Use rebuilt."),
        Section(title="Multi-driven nets", path="UG901 › Messages",
                text="Synthesis issues [Synth 8-6859] when a net is multi-driven. Check your RTL."),
    ])
    add_item(store, key="ug901-old", doc_id="UG901", title="Vivado Synthesis 2025.2", release="2025.2",
             latest=False, sections=[Section(title="Old flatten", text="Legacy flatten_hierarchy text")])
    add_item(store, source="answers", key="000035326", doc_id=None, title="000035326 - Design Advisory GTM",
             own_ids=[("kb", "kb:000035326")], sections=[
                 Section(title="Description", text="Lane selection requirements for 112G long reach GTM."),
             ])


def test_fts_query_safe():
    assert fts_query('the "set_max_delay -datapath_only" path') == '"set_max_delay datapath_only" OR "path"'
    assert fts_query("the of and") is None
    assert fts_query('weird ( ) * : ^ chars report_timing') == '"weird" OR "chars" OR "report_timing"'


def test_bm25_and_latest_filter(cfg, store):
    seed(store)
    s = Searcher(cfg, store)
    hits = s.search("flatten hierarchy")
    assert hits and hits[0].title == "FLATTEN_HIERARCHY"
    assert all(h.release != "2025.2" for h in hits)  # non-latest excluded by default
    hits_old = s.search("flatten hierarchy", Filters(release="2025.2"))
    assert hits_old and hits_old[0].release == "2025.2"


def test_identifier_beats_prose(cfg, store):
    seed(store)
    hits = Searcher(cfg, store).search("ERROR: [Synth 8-6859] multi-driven net")
    assert hits[0].title == "Multi-driven nets"
    assert "[Synth 8-6859]" in hits[0].matched_ids


def test_lookup_kb_and_doc(cfg, store):
    seed(store)
    s = Searcher(cfg, store)
    res = s.lookup("000035326")
    assert res["hits"] and res["hits"][0].source == "answers"
    res = s.lookup("UG901")
    assert {d["release"] for d in res["documents"]} == {"2026.1", "2025.2"}


def test_resync_reuses_enrichment(cfg, store):
    iid = add_item(store, key="x", sections=[Section(title="T", text="some body text " * 10)])
    row = store.db.execute("SELECT text_hash FROM sections WHERE item_id=?", (iid,)).fetchone()
    store.put_enrichment(row["text_hash"], "m", {"summary": "s", "keywords": ["zebra"]})
    assert store.db.execute("SELECT keywords FROM fts").fetchone()[0].startswith("s ; zebra")
    store.replace_sections(iid, [Section(title="T", text="some body text " * 10)])
    assert "zebra" in store.db.execute("SELECT keywords FROM fts").fetchone()[0]
    assert Searcher(cfg, store).search("zebra")


def test_rrf():
    assert [sid for sid, _ in rrf([[1, 2, 3], [2, 3]])][:2] == [2, 3]
    assert rrf([[1], [2]], weights=[2.0, 1.0])[0][0] == 1


def test_prune(store):
    iid = add_item(store, key="gone", sections=[Section(title="t", text="text here")])
    store.set_status([iid], "gone")
    assert store.prune(["gone"]) == 1
    assert store.db.execute("SELECT COUNT(*) FROM fts").fetchone()[0] == 0


def test_min_section_chars_skips_stubs(cfg, store):
    add_item(store, key="ugx", doc_id="UG999", title="Clocking Guide", sections=[
        Section(title="Ch. 3: Clocking", path="UG999 › Ch. 3: Clocking", text="Ch. 3: Clocking"),
        Section(title="Clock Buffers", path="UG999 › Ch. 3: Clocking",
                text="Global clock buffers (BUFG) drive the clock routing; clocking resources are described here."),
    ])
    assert Searcher(cfg, store).search("clocking")[0].title == "Ch. 3: Clocking"
    cfg["search"]["min_section_chars"] = 40
    assert [h.title for h in Searcher(cfg, store).search("clocking")] == ["Clock Buffers"]
