import json

import pytest
from conftest import add_item

from geller import docnav
from geller.sources.base import Context
from geller.sources.docs import DocsSource, folders_excluded
from geller.store import Section
from geller.sync import SyncOptions, make_plan

DL = "https://download.amd.com/docnav/documents"


def xdocs(release="2026.08.25", extra=""):
    filler = "".join(
        f"<document><title>Filler {i}</title><webLocation>https://x/{i}</webLocation><docID>PG{900 + i}</docID>"
        f"<downloadURL>{DL}/PG{900 + i}.pdf</downloadURL></document>"
        for i in range(docnav.MIN_ENTRIES)
    )
    return f"""<collection releaseDate="{release}" version="14.7.255">
  <catalog collection="Design Tools" label="Vivado Design Suite"><group label="User Guides">
    <document><title>Vivado Synthesis (UG901)</title><docType>User Guides</docType>
      <webLocation>https://docs.amd.com/access/sources/dita/map?Doc_Version=2026.1 English&amp;url=ug901</webLocation>
      <docID>UG901</docID><downloadURL>{DL}/UG901_2026.1_English.pdf</downloadURL></document>
    <document><title>Vivado Synthesis (UG901)</title><docType>User Guides</docType>
      <webLocation>https://docs.amd.com/access/sources/dita/map?Doc_Version=2025.2 English&amp;url=ug901</webLocation>
      <docID>UG901</docID><downloadURL>{DL}/UG901_2025.2_English.pdf</downloadURL></document>
    <document><title>No PDF</title><docID>UG999</docID><webLocation>https://x/999</webLocation></document>
    {filler}{extra}
  </group></catalog>
  <catalog collection="Silicon Devices" label="Virtex 6"><group label="User Guides">
    <document><title>Vivado Synthesis (UG901)</title><webLocation>https://docs.amd.com/access/sources/dita/map?Doc_Version=2026.1 English&amp;url=ug901</webLocation>
      <docID>UG901</docID><downloadURL>{DL}/UG901_2026.1_English.pdf</downloadURL></document>
    <document><title>Virtex-6 Clocking (UG362)</title><docID>UG362</docID><webLocation>https://x/ug362</webLocation>
      <downloadURL>{DL}/ug362.pdf</downloadURL></document>
  </group></catalog>
</collection>""".encode()


DOCUMENTATION = f"""<docs>
  <doc><displaytitle>Vivado Synthesis (UG901)</displaytitle><url>https://docs.amd.com/u</url>
    <fluidtopicsId>BpaDyk1wsu8</fluidtopicsId><docID>UG901</docID><doctype>User Guide</doctype>
    <file_revision_num>2026.1 English</file_revision_num><file_revision_date>2026-07-08</file_revision_date>
    <downloadURL>{DL}/UG901_2026.1_English.pdf</downloadURL><filesize>2866928</filesize></doc>
  <doc><displaytitle>New IP (PG500)</displaytitle><url>https://docs.amd.com/pg500</url><fluidtopicsId>z</fluidtopicsId>
    <docID>PG500</docID><doctype>Product Guide</doctype><file_revision_num>1.0 English</file_revision_num>
    <file_revision_date>2026-08-01</file_revision_date><downloadURL>{DL}/PG500_1.0_English.pdf</downloadURL>
    <products>versal-prime,vivado</products></doc>
</docs>""".encode()


def test_parse_merge_and_latest():
    recs = {r.download_url.rsplit("/", 1)[-1]: r for r in docnav.parse(xdocs(), DOCUMENTATION)}
    new = recs["UG901_2026.1_English.pdf"]
    old = recs["UG901_2025.2_English.pdf"]
    assert new.latest and not old.latest
    assert new.release == "2026.1" and new.doc_type == "User Guide"
    assert new.folders == ["Vivado Design Suite", "Virtex 6"]          # deduplicated across folders
    assert new.revision_date == "2026-07-08" and new.filesize == 2866928 and new.fluidtopics_id == "BpaDyk1wsu8"
    assert "PG500_1.0_English.pdf" in recs                             # only in documentation.xml
    assert not any(r.doc_id == "UG999" for r in recs.values())         # no PDF -> not a record
    assert recs["ug362.pdf"].version == "" and recs["ug362.pdf"].latest


def test_folder_exclusion_needs_all_folders():
    assert folders_excluded(["Virtex 6"], {"Virtex 6"})
    assert not folders_excluded(["Vivado Design Suite", "Virtex 6"], {"Virtex 6"})
    assert not folders_excluded([], {"Virtex 6"})


class FakeResponse:
    def __init__(self, status, content=b"", headers=None, url="https://download.amd.com/x"):
        self.status_code, self.content, self.headers, self.url = status, content, headers or {}, url


class FakeHttp:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def request(self, method, url, headers=None, **kw):
        self.calls.append((url, headers or {}))
        name = url.rsplit("/", 1)[-1]
        return self.responses[name].pop(0)


def test_update_rotates_and_honours_304(cfg):
    cfg["docnav"]["files"] = ["xdocs.xml", "documentation.xml"]
    http = FakeHttp({
        "xdocs.xml": [FakeResponse(200, xdocs("2026.06.10"), {"ETag": '"a"'}), FakeResponse(304),
                      FakeResponse(200, xdocs("2026.08.25", extra=f"<document><title>T</title><docID>UG1700</docID>"
                                                              f"<webLocation>w</webLocation><downloadURL>{DL}/UG1700.pdf</downloadURL></document>"),
                                   {"ETag": '"b"'})],
        "documentation.xml": [FakeResponse(200, DOCUMENTATION.replace(b"</docs>", b"".join(
            f"<doc><docID>X{i}</docID></doc>".encode() for i in range(docnav.MIN_ENTRIES)) + b"</docs>")),
            FakeResponse(304), FakeResponse(304)],
    })
    rep = docnav.update(cfg, http)
    assert rep["changed"] and rep["files"]["xdocs.xml"]["release_date"] == "2026.06.10"
    rep = docnav.update(cfg, http)
    assert not rep["changed"] and http.calls[2][1].get("If-None-Match") == '"a"'
    rep = docnav.update(cfg, http)
    assert rep["changed"] and rep["diff"]["added"] == 1 and rep["diff"]["previous_release"] == "2026.06.10"
    d = docnav.catalog_dir(cfg)
    assert (d / "previous-xdocs.xml").exists()
    assert docnav.revert(cfg) == ["xdocs.xml"]
    assert docnav.status(cfg)["xdocs.xml"]["release_date"] == "2026.06.10"


def test_update_rejects_broken_catalogue(cfg):
    http = FakeHttp({"xdocs.xml": [FakeResponse(200, b"<collection></collection>")]})
    cfg["docnav"]["files"] = ["xdocs.xml"]
    with pytest.raises(docnav.CatalogError):
        docnav.update(cfg, http)
    assert not (docnav.catalog_dir(cfg) / "xdocs.xml").exists()


def test_reset_from_installed(cfg, tmp_path):
    inst = tmp_path / "DocNav" / "bin" / "resources"
    inst.mkdir(parents=True)
    (inst / "xdocs.xml").write_bytes(xdocs("2026.06.10"))
    cfg["docnav"]["install_dir"] = str(tmp_path / "DocNav")
    assert docnav.reset(cfg) == inst
    assert docnav.status(cfg)["xdocs.xml"]["origin"].startswith("installed:")


def test_docs_discovery_and_revalidate_plan(cfg, store):
    d = docnav.catalog_dir(cfg)
    d.mkdir(parents=True)
    (d / "xdocs.xml").write_bytes(xdocs())
    (d / "documentation.xml").write_bytes(DOCUMENTATION)
    ctx = Context(cfg=cfg, store=store, http=None)
    refs = {r.key: r for r in DocsSource().discover(ctx)}
    assert "UG901_2026.1_English.pdf" in refs and "UG901_2025.2_English.pdf" not in refs  # latest only
    assert "ug362.pdf" not in refs                                                       # Virtex 6 only
    cfg["docs"]["releases"] = ["latest", "2025.2"]
    refs = {r.key: r for r in DocsSource().discover(ctx)}
    assert refs["UG901_2025.2_English.pdf"].latest is False
    # An unchanged, indexed item with a stored ETag is re-checked only with --revalidate.
    ref = refs["UG901_2026.1_English.pdf"]
    iid = add_item(store, key=ref.key, change_key=ref.change_key, sections=[Section(title="t", text="body text")])
    store.db.execute("UPDATE items SET meta=? WHERE id=?", (json.dumps({"etag": '"e1"'}), iid))
    src = DocsSource()
    assert make_plan(ctx, src, [ref], SyncOptions()).revalidate == []
    plan = make_plan(ctx, src, list(refs.values()), SyncOptions(revalidate=True))
    assert [r.key for r in plan.revalidate] == [ref.key] and ref.meta["etag"] == '"e1"'


def test_failed_item_retry_cap(cfg, store):
    from geller.store import ItemRef

    ref = ItemRef(source="docs", key="UG1642_2025.1_English.pdf", title="t", change_key="v1", doc_id="UG1642")
    iid = store.upsert_item(ref)
    ctx = Context(cfg=cfg, store=store, http=None)
    src = DocsSource()
    for _ in range(3):
        assert [r.key for r in make_plan(ctx, src, [ref], SyncOptions()).changed] == [ref.key]
        store.mark_error(iid, "HttpError: 404", ref.change_key)
    plan = make_plan(ctx, src, [ref], SyncOptions())
    assert plan.changed == [] and plan.given_up == 1
    ref.change_key = "v2"  # the catalogue entry changed: try again
    assert [r.key for r in make_plan(ctx, src, [ref], SyncOptions()).changed] == [ref.key]

