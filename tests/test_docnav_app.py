import hashlib
import json
import os

import pytest
from test_docnav import xdocs

from geller import docnav, docnav_app

INI = "[General]\nCatalogFileHost=https://www.xilinx.com\nCurrentFontSize=12\nDocTrayOption=Bar\n"
HUBS_OLD = b'<DesignHubs releaseDate="2026.06.10"><Hub title="a"/></DesignHubs>'
HUBS_NEW = b'<DesignHubs releaseDate="2026.08.25"><Hub title="b"/></DesignHubs>'


class Resp:
    def __init__(self, status=200, headers=None):
        self.status_code, self.headers = status, headers or {}


class FakeHttp:
    """HEAD says delta3-search.dat is newer on the CDN; the other index files are older."""

    def __init__(self):
        self.downloads = []

    def request(self, method, url, **kw):
        newer = url.endswith("delta3-search.dat")
        return Resp(200, {"Last-Modified": "Mon, 05 Oct 2026 10:00:00 GMT" if newer else "Tue, 27 Jan 2026 22:27:06 GMT"})

    def fetch_file(self, url, **kw):
        self.downloads.append(url.rsplit("/", 1)[-1])
        return 200, b"new index bytes", {}


def snapshot(d):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(d.iterdir()) if p.is_file()}


@pytest.fixture
def setup(cfg, tmp_path, monkeypatch):
    app = tmp_path / "appdata"
    app.mkdir()
    cfg["docnav"]["app_data_dir"] = str(app)
    (app / "xdocs.xml").write_bytes(xdocs("2026.06.10"))
    (app / "xhubs.xml").write_bytes(HUBS_OLD)
    (app / "docnav.ini").write_text(INI)
    for name in docnav_app.INDEX_FILES:
        (app / name).write_bytes(b"old index " + name.encode())
        os.utime(app / name, (1_780_000_000, 1_780_000_000))  # 2026-05-28, before the "newer" CDN date
    g = docnav.catalog_dir(cfg)
    g.mkdir(parents=True)
    (g / "xdocs.xml").write_bytes(xdocs("2026.08.25"))
    (g / "xhubs.xml").write_bytes(HUBS_NEW)
    (g / "state.json").write_text(json.dumps({"xdocs.xml": {"last_modified": "Tue, 25 Aug 2026 21:31:07 GMT"}}))
    monkeypatch.setattr(docnav_app, "running", lambda: False)
    return app


def test_dry_run_writes_nothing(cfg, setup):
    before = snapshot(setup)
    plan = docnav_app.push(cfg, FakeHttp(), dry_run=True)
    assert not plan["applied"] and snapshot(setup) == before
    files = {c["file"]: c["action"] for c in plan["changes"]}
    assert files == {"previous-xdocs.xml": "create", "xdocs.xml": "replace", "new-xdocs.xml": "create",
                     "previous-xhubs.xml": "create", "xhubs.xml": "replace", "new-xhubs.xml": "create",
                     "docnav.ini": "set key", "delta3-search.dat": "replace"}


def test_push_mirrors_docnav_update_and_restore_undoes_it(cfg, setup):
    before = snapshot(setup)
    http = FakeHttp()
    res = docnav_app.push(cfg, http)
    assert res["applied"] and res["backup"]
    assert docnav_app.release(setup / "xdocs.xml") == "2026.08.25"
    assert docnav_app.release(setup / "previous-xdocs.xml") == "2026.06.10"
    assert (setup / "new-xdocs.xml").read_bytes() == (setup / "xdocs.xml").read_bytes()
    ini = (setup / "docnav.ini").read_text().splitlines()
    assert ini == ["[General]", "CatalogFileHost=https://www.xilinx.com",
                   "CurrentCatalogWebModifiedDate=2026-08-25T21:31:07.000Z", "CurrentFontSize=12", "DocTrayOption=Bar"]
    assert http.downloads == ["delta3-search.dat"]
    assert docnav_app.push(cfg, http)["changes"] == []  # now in step: nothing more to do
    res = docnav_app.restore(cfg)
    assert sorted(res["removed"]) == ["new-xdocs.xml", "new-xhubs.xml", "previous-xdocs.xml", "previous-xhubs.xml"]
    assert snapshot(setup) == before  # byte-for-byte back to the original state


def test_nothing_written_while_docnav_runs(cfg, setup, monkeypatch):
    monkeypatch.setattr(docnav_app, "running", lambda: True)
    before = snapshot(setup)
    with pytest.raises(docnav_app.AppBusy):
        docnav_app.push(cfg, FakeHttp())
    assert docnav_app.sync(cfg, FakeHttp())["skipped"].startswith("DocNav is running")
    assert snapshot(setup) == before


def test_pull_adopts_newer_docnav_catalogue(cfg, setup):
    (setup / "xdocs.xml").write_bytes(xdocs("2026.10.01"))
    before = snapshot(setup)
    res = docnav_app.sync(cfg, FakeHttp())
    assert res["pulled"] == ["xdocs.xml"] and snapshot(setup)["xdocs.xml"] == before["xdocs.xml"]
    assert docnav_app.release(docnav.catalog_dir(cfg) / "xdocs.xml") == "2026.10.01"
    assert docnav.load_state(cfg)["xdocs.xml"]["origin"].startswith("docnav-app:")


def test_backups_are_pruned(cfg, setup):
    for _ in range(4):
        docnav_app.backup(cfg, ["xdocs.xml"])
    assert docnav_app.prune_backups(cfg, 2) and len(docnav_app.list_backups(cfg)) == 2


def test_ini_key_inserted_in_order(tmp_path):
    p = tmp_path / "docnav.ini"
    p.write_text("[General]\nA=1\nZ=2\n[Other]\nK=v\n")
    docnav_app._ini_set(p, "M", "3")
    assert p.read_text() == "[General]\nA=1\nM=3\nZ=2\n[Other]\nK=v\n"
    docnav_app._ini_set(p, "M", "4")
    assert "M=4" in p.read_text() and "M=3" not in p.read_text()
