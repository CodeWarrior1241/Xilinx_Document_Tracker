import json

from conftest import add_item

from geller.enrich import parse_items
from geller.llm import ApiBackend, extract_json
from geller.logscan import generic_text, scan
from geller.sources.answers import article_slug, parse_sitemap, record_to_result
from geller.sources.base import Context, in_scope, own_ids_from_slug
from geller.sources.base import parse_release, release_wanted
from geller.store import ItemRef
from geller.sync import SyncOptions, make_plan

LOG = """\
INFO: [Synth 8-7079] Multithreading enabled
ERROR: [Synth 8-439] module 'foo' not found [/src/top.v:12]
ERROR: [Synth 8-439] module 'bar' not found [/src/top.v:14]
CRITICAL WARNING: [Constraints 18-619] A clock with name 'clk' already exists
WARNING: [DRC NSTD-1] Unspecified I/O Standard: 3 out of 40 logical ports
"""


def test_scan_groups(tmp_path):
    p = tmp_path / "vivado.log"
    p.write_text(LOG)
    groups = scan(p, {"ERROR", "CRITICAL WARNING", "WARNING"})
    assert [(g.severity, g.message_id, g.count) for g in groups] == [
        ("ERROR", "Synth 8-439", 2), ("CRITICAL WARNING", "Constraints 18-619", 1), ("WARNING", "DRC NSTD-1", 1)]
    assert groups[2].norm == "check:nstd-1"


def test_generic_text():
    assert generic_text("module 'foo' not found [/src/top.v:12]") == "module not found"


def test_sitemap_and_slug():
    xml = """<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
    <url><loc>https://adaptivesupport.amd.com/s/article/000035326?language=en_US</loc><lastmod>2025-10-31T00:04:46.000Z</lastmod></url>
    </urlset>"""
    [(loc, mod)] = parse_sitemap(xml)
    assert article_slug(loc) == "000035326" and mod.startswith("2025-10-31")
    assert own_ids_from_slug("000035326") == [("kb", "kb:000035326")]
    assert own_ids_from_slug("66780") == [("ar", "ar:66780")]
    assert own_ids_from_slug("Vivado-2023-Known-Issues") == []


def test_record_to_result():
    data = {"heading": "66780 - AXI SmartConnect - Release Notes",
            "fields": [["Title", "x"], ["Description", "<p>Known issues for <b>SmartConnect</b>.</p>"],
                       ["Solution", "<ul><li>Upgrade to v1.0</li></ul>"], ["URL Name", "66780"]],
            "crumbs": ["Home", "IP AND TRANSCEIVERS"], "text": ""}
    res = record_to_result(data, "fallback", "https://u", 12000)
    assert [s.title for s in res.sections] == [
        "66780 - AXI SmartConnect - Release Notes — Description",
        "66780 - AXI SmartConnect - Release Notes — Solution"]
    assert res.sections[0].path == "Answer Record › IP AND TRANSCEIVERS"
    assert ("ar", "ar:66780") in res.own_ids


def test_release_and_scope():
    assert parse_release("2026.1 English") == "2026.1"
    assert release_wanted(True, "2026.1", ["latest"])
    assert not release_wanted(False, "2025.2", ["latest"])
    assert release_wanted(False, "2025.2", ["latest", "2025.2"])
    c = {"id_prefixes": ["UG", "DAAR"], "exclude_products": ["uprof"], "exclude_title_patterns": ["Register Reference"]}
    assert in_scope("UG901", "Synthesis", "User Guide", ["vivado"], c)
    assert in_scope("DAAR000040423", "Advisory", "Design Advisory", [], c)
    assert not in_scope("63856", "uProf notes", "", [], c)
    assert not in_scope("UG999", "x", "", ["amd-uprof-5"], c)
    assert not in_scope("AM015", "Versal Register Reference", "", [], {**c, "id_prefixes": ["AM"]})


def test_plan_new_changed_superseded(cfg, store):
    add_item(store, key="old-map", doc_id="UG901", release="2026.1", change_key="a")
    add_item(store, key="keep", doc_id="UG903", change_key="b")
    add_item(store, key="drop", doc_id="UG999", change_key="c")
    refs = [
        ItemRef(source="docs", key="new-map", title="UG901 2026.2", change_key="z", doc_id="UG901"),
        ItemRef(source="docs", key="keep", title="UG903", change_key="b2", doc_id="UG903"),
    ]
    ctx = Context(cfg=cfg, store=store, http=None)
    plan = make_plan(ctx, type("S", (), {"name": "docs"})(), refs, SyncOptions())
    assert [r.key for r in plan.new] == ["new-map"]
    assert [r.key for r in plan.changed] == ["keep"]
    old_id = store.items_for("docs")["old-map"]["id"]
    drop_id = store.items_for("docs")["drop"]["id"]
    # The 2026.2 map is not fetched yet, so the 2026.1 one stays searchable until it is.
    assert plan.superseded == [] and plan.held == {"UG901": old_id} and plan.gone == [drop_id]
    limited = make_plan(ctx, type("S", (), {"name": "docs"})(), refs, SyncOptions(limit=1))
    assert limited.superseded == [] and limited.gone == []  # incomplete discovery retires nothing


def test_parse_items_and_extract_json():
    reply = '```json\n{"items":[{"id":"12","summary":"s","keywords":["a"],"questions":[],"symptoms":["e"]}]}\n```'
    assert parse_items(reply) == {12: {"summary": "s", "keywords": ["a"], "questions": [], "symptoms": ["e"]}}
    assert extract_json('Sure: ["q1", "q2"]') == ["q1", "q2"]


def test_api_params_effort_only_for_non_haiku():
    assert "output_config" not in ApiBackend.request_params("s", "u", "claude-haiku-4-5", 100)
    assert ApiBackend.request_params("s", "u", "claude-sonnet-5-5", 100)["output_config"] == {"effort": "low"}
    json.dumps(ApiBackend.request_params("s", "u", "claude-sonnet-5-5", 100))
