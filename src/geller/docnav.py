"""The DocNav catalogue: the feed AMD's Documentation Navigator uses for "Update Catalog".

DocNav (the desktop app) has no query API, but its catalogue is a set of plain files on AMD's CDN.
With DocNav's default host and path (www.xilinx.com/support/documents/navigator/, redirecting to
download.amd.com/docnav/documents/navigator/) Geller uses:

  xdocs.xml          the document catalogue: product folders -> document-type groups -> documents,
                     each with a docs.amd.com link and a PDF on download.amd.com
  documentation.xml  the documentation-portal index: revision numbers and dates, file sizes,
                     Fluid Topics ids

Geller keeps the files under $GELLER_HOME/docnav/ the way DocNav's catalogue manager does:
  update   conditional download; the replaced copy is kept as previous-<file>
  revert   swap current and previous
  reset    load the catalogue installed with a local DocNav (offline fallback)
"""

from __future__ import annotations

import datetime as dt
import glob
import hashlib
import json
import os
import pathlib
import re
import shutil
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from urllib.parse import unquote

from .config import Config

# file name -> (expected root tag, XPath for one entry)
CATALOG_FILES = {
    "xdocs.xml": ("collection", ".//document"),
    "documentation.xml": ("docs", "doc"),
    "xhubs.xml": ("DesignHubs", ".//Hub"),
}
MIN_ENTRIES = 100  # a catalogue smaller than this is treated as a broken download

_SINGULAR = {
    "User Guides": "User Guide", "Product Guides": "Product Guide", "Data Sheets": "Data Sheet",
    "Application Notes": "Application Note", "White Papers": "White Paper",
    "Reference Guides": "Reference Guide", "Methodology Guides": "Methodology Guide",
    "Tutorials": "Tutorial", "Product Briefs": "Product Brief", "Release Notes": "Release Notes",
    "Errata": "Errata", "Design Advisories": "Design Advisory", "Library Guides": "Library Guide",
    "Architecture Manuals": "Architecture Manual", "Package Specifications": "Package Specification",
}


class CatalogError(RuntimeError):
    pass


@dataclass
class CatalogDoc:
    doc_id: str
    title: str
    doc_type: str
    download_url: str
    web_url: str
    version: str = ""          # "2026.1 English", "1.2 English", or "" when unversioned
    release: str = ""          # "2026.1", "1.2", or ""
    revision_date: str = ""
    filesize: int | None = None
    fluidtopics_id: str = ""
    folders: list[str] = field(default_factory=list)
    collections: list[str] = field(default_factory=list)
    function_tags: str = ""
    latest: bool = True

    @property
    def key(self) -> str:
        """Stable item key: the file path under /docnav/documents/ (unique per version)."""
        return self.download_url.split("/docnav/documents/", 1)[-1]


def catalog_dir(cfg: Config) -> pathlib.Path:
    return cfg.root / "docnav"


def catalog_url(cfg: Config, name: str) -> str:
    c = cfg["docnav"]
    return c["catalog_host"].rstrip("/") + "/" + c["catalog_path"].strip("/") + "/" + name


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def _state_path(cfg: Config) -> pathlib.Path:
    return catalog_dir(cfg) / "state.json"


def load_state(cfg: Config) -> dict:
    p = _state_path(cfg)
    return json.loads(p.read_text()) if p.exists() else {}


def _save_state(cfg: Config, state: dict) -> None:
    p = _state_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    os.replace(tmp, p)


def inspect(name: str, data: bytes) -> dict:
    """Validate a downloaded catalogue file; return its release date, version and entry count."""
    root_tag, entry_path = CATALOG_FILES.get(name, (None, None))
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise CatalogError(f"{name} is not valid XML: {e}") from e
    if root_tag and root.tag != root_tag:
        raise CatalogError(f"{name}: unexpected root element <{root.tag}>")
    entries = len(root.findall(entry_path)) if entry_path else 0
    if entries < MIN_ENTRIES:
        raise CatalogError(f"{name} has only {entries} entries; refusing to replace the catalogue")
    return {"release_date": root.get("releaseDate"), "version": root.get("version"), "entries": entries}


def update(cfg: Config, http, force: bool = False) -> dict:
    """Download newer catalogue files (conditional GET), keeping the replaced copy as previous-*.

    Returns {"changed": bool, "files": {name: {...}}, "diff": {...} when xdocs.xml changed}.
    """
    d = catalog_dir(cfg)
    d.mkdir(parents=True, exist_ok=True)
    state = load_state(cfg)
    report: dict = {"changed": False, "files": {}}
    for name in cfg["docnav"]["files"]:
        entry = dict(state.get(name, {}))
        cur = d / name
        headers = {}
        if cur.exists() and not force:
            if entry.get("etag"):
                headers["If-None-Match"] = entry["etag"]
            if entry.get("last_modified"):
                headers["If-Modified-Since"] = entry["last_modified"]
        r = http.request("GET", catalog_url(cfg, name), headers=headers or None, timeout=300)
        entry["checked_at"] = _now()
        if r.status_code == 304:
            report["files"][name] = {"status": "unchanged", **_summary(entry)}
            state[name] = entry
            continue
        data = r.content
        info = inspect(name, data)
        sha = hashlib.sha256(data).hexdigest()
        if cur.exists() and entry.get("sha256") == sha:
            status = "unchanged"
        else:
            tmp = d / f".{name}.new"
            tmp.write_bytes(data)
            if cur.exists():
                os.replace(cur, d / f"previous-{name}")
                entry["previous_release_date"] = entry.get("release_date")
            os.replace(tmp, cur)
            entry["updated_at"] = entry["checked_at"]
            status = "updated"
            report["changed"] = True
        entry.update(
            etag=r.headers.get("ETag"), last_modified=r.headers.get("Last-Modified"),
            url=getattr(r, "url", catalog_url(cfg, name)), sha256=sha, origin="web", **info,
        )
        state[name] = entry
        report["files"][name] = {"status": status, **_summary(entry)}
    _save_state(cfg, state)
    if report["files"].get("xdocs.xml", {}).get("status") == "updated" and (d / "previous-xdocs.xml").exists():
        report["diff"] = diff(cfg, limit=0)
    return report


def _summary(entry: dict) -> dict:
    return {k: entry.get(k) for k in ("release_date", "version", "entries", "last_modified", "checked_at")}


def status(cfg: Config) -> dict:
    d = catalog_dir(cfg)
    state = load_state(cfg)
    out = {}
    for name in cfg["docnav"]["files"]:
        e = state.get(name, {})
        out[name] = {
            "present": (d / name).exists(), "previous": (d / f"previous-{name}").exists(),
            "origin": e.get("origin"), **_summary(e), "updated_at": e.get("updated_at"),
        }
    return out


def revert(cfg: Config) -> list[str]:
    """Swap the current and previous catalogue files (DocNav's "Revert Catalog")."""
    d = catalog_dir(cfg)
    state = load_state(cfg)
    swapped = []
    for name in cfg["docnav"]["files"]:
        cur, prev = d / name, d / f"previous-{name}"
        if not (cur.exists() and prev.exists()):
            continue
        tmp = d / f".{name}.swap"
        os.replace(cur, tmp)
        os.replace(prev, cur)
        os.replace(tmp, prev)
        data = cur.read_bytes()
        e = state.get(name, {})
        e.update(inspect(name, data), sha256=hashlib.sha256(data).hexdigest(), etag=None,
                 last_modified=None, origin="reverted", updated_at=_now())
        state[name] = e
        swapped.append(name)
    _save_state(cfg, state)
    return swapped


def find_install(cfg: Config) -> pathlib.Path | None:
    """A local DocNav installation's resources directory (where the installed xdocs.xml lives)."""
    cands: list[pathlib.Path] = []
    if cfg["docnav"].get("install_dir"):
        cands.append(pathlib.Path(cfg["docnav"]["install_dir"]).expanduser())
    exe = shutil.which("docnav")
    if exe:
        cands.append(pathlib.Path(exe).resolve().parent.parent)
    for var in ("XILINX_VIVADO", "XILINX_VITIS"):
        if os.environ.get(var):  # <root>/<release>/Vivado -> <root>/DocNav
            cands.append(pathlib.Path(os.environ[var]).resolve().parent.parent / "DocNav")
    viv = shutil.which("vivado")
    if viv:  # <root>/<release>/Vivado/bin/vivado -> <root>/DocNav
        parents = pathlib.Path(viv).resolve().parents
        if len(parents) > 3:
            cands.append(parents[3] / "DocNav")
    home = pathlib.Path.home()
    cands += [pathlib.Path(p) for p in ("/tools/Xilinx/DocNav", "/opt/Xilinx/DocNav", "C:/Xilinx/DocNav",
                                        "C:/AMDDesignTools/DocNav")]
    cands += [home / "Xilinx" / "DocNav"]
    cands += [pathlib.Path(p) for p in glob.glob("/tools/Xilinx/*/DocNav")]
    for c in cands:
        res = resources_dir(c)
        if res:
            return res
    return None


def resources_dir(path: pathlib.Path) -> pathlib.Path | None:
    """The directory holding the installed xdocs.xml, given a DocNav install dir, its bin/, or the file."""
    if path.is_file():
        path = path.parent
    for res in (path / "bin" / "resources", path / "resources", path):
        if (res / "xdocs.xml").exists():
            return res
    return None


def reset(cfg: Config, source: pathlib.Path | None = None) -> pathlib.Path:
    """Load the catalogue installed with DocNav (DocNav's "Reset Catalog"); works offline."""
    res = resources_dir(source) if source else find_install(cfg)
    if not res:
        raise CatalogError("no DocNav installation found; pass --from <DocNav dir> or set docnav.install_dir")
    d = catalog_dir(cfg)
    d.mkdir(parents=True, exist_ok=True)
    state = load_state(cfg)
    for name in cfg["docnav"]["files"]:
        src = res / name
        if not src.exists():
            continue
        data = src.read_bytes()
        info = inspect(name, data)
        cur = d / name
        if cur.exists():
            os.replace(cur, d / f"previous-{name}")
        shutil.copyfile(src, cur)
        e = state.get(name, {})
        e.update(info, sha256=hashlib.sha256(data).hexdigest(), etag=None, last_modified=None,
                 origin=f"installed:{res}", updated_at=_now(), checked_at=_now())
        state[name] = e
    _save_state(cfg, state)
    return res


# ------------------------------------------------------------------ parsing
def _t(el, tag: str) -> str:
    return (el.findtext(tag) or "").strip()


def _version_from(web_url: str, download_url: str) -> str:
    m = re.search(r"Doc_Version=([^&]+)", web_url)
    if m:
        return unquote(m.group(1).replace("+", " ")).strip()
    m = re.search(r"_(v?\d+(?:\.\d+)*)_English\.pdf$", download_url)
    return f"{m.group(1)} English" if m else ""


def parse_release(version: str) -> str:
    m = re.match(r"\s*v?(\d{4}\.\d+|\d+(?:\.\d+)*)", version or "")
    return m.group(1) if m else ""


def _version_key(doc: CatalogDoc) -> tuple:
    nums = tuple(int(x) for x in re.findall(r"\d+", doc.version))
    return (nums, doc.revision_date)


def _int(s: str) -> int | None:
    return int(s) if s.isdigit() else None


def load(cfg: Config) -> list[CatalogDoc]:
    """Merge the current xdocs.xml and documentation.xml into one record per PDF."""
    d = catalog_dir(cfg)
    xpath = d / "xdocs.xml"
    if not xpath.exists():
        raise CatalogError("no DocNav catalogue yet; run `geller catalog update` (or `geller catalog reset`)")
    return parse(xpath.read_bytes(), (d / "documentation.xml").read_bytes() if (d / "documentation.xml").exists() else None)


def doc_ids(cfg: Config) -> set[str]:
    """Upper-case document IDs the current catalogue provides as PDFs (empty without a catalogue)."""
    try:
        return {r.doc_id.upper() for r in load(cfg) if r.doc_id and r.download_url.lower().endswith(".pdf")}
    except CatalogError:
        return set()


def parse(xdocs: bytes, documentation: bytes | None = None) -> list[CatalogDoc]:
    docs: dict[str, CatalogDoc] = {}
    root = ET.fromstring(xdocs)
    for cat in root.findall("catalog"):
        folder, collection = cat.get("label") or "", cat.get("collection") or ""
        for el in cat.iter("document"):
            url = _t(el, "downloadURL")
            if not url:
                continue
            rec = docs.get(url)
            if rec:
                if folder and folder not in rec.folders:
                    rec.folders.append(folder)
                if collection and collection not in rec.collections:
                    rec.collections.append(collection)
                continue
            web = _t(el, "webLocation").replace(" ", "%20")
            version = _version_from(web, url)
            raw_type = _t(el, "docType") or _t(el, "documentType") or _t(el, "doctype")
            docs[url] = CatalogDoc(
                doc_id=_t(el, "docID"), title=_t(el, "title"), doc_type=_SINGULAR.get(raw_type, raw_type),
                download_url=url, web_url=web, version=version, release=parse_release(version),
                revision_date=_t(el, "manualDate"), filesize=_int(_t(el, "filesize")),
                folders=[folder] if folder else [], collections=[collection] if collection else [],
                function_tags=_t(el, "functionTags"),
            )
    if documentation:
        for el in ET.fromstring(documentation).findall("doc"):
            url = _t(el, "downloadURL")
            if not url:
                continue
            rec = docs.get(url)
            if rec is None:
                version = _t(el, "file_revision_num") or _version_from(_t(el, "url"), url)
                raw_type = _t(el, "doctype")
                rec = docs[url] = CatalogDoc(
                    doc_id=_t(el, "docID"), title=_t(el, "displaytitle"),
                    doc_type=_SINGULAR.get(raw_type, raw_type), download_url=url, web_url=_t(el, "url"),
                    version=version, release=parse_release(version),
                    folders=[p for p in _t(el, "products").split(",") if p],
                    function_tags=_t(el, "functionTags"),
                )
            rec.revision_date = _t(el, "file_revision_date") or rec.revision_date
            rec.fluidtopics_id = _t(el, "fluidtopicsId") or rec.fluidtopics_id
            rec.filesize = _int(_t(el, "filesize")) or rec.filesize
            if not rec.version:
                rec.version = _t(el, "file_revision_num")
                rec.release = parse_release(rec.version)
    # Latest = the highest version of each document ID.
    groups: dict[str, list[CatalogDoc]] = {}
    for rec in docs.values():
        if rec.doc_id:
            groups.setdefault(rec.doc_id.upper(), []).append(rec)
    for recs in groups.values():
        if len(recs) > 1:
            best = max(recs, key=_version_key)
            for r in recs:
                r.latest = r is best
    return list(docs.values())


def diff(cfg: Config, limit: int = 50) -> dict:
    """Documents added or removed between previous-xdocs.xml and xdocs.xml."""
    d = catalog_dir(cfg)
    cur_p, prev_p = d / "xdocs.xml", d / "previous-xdocs.xml"
    if not (cur_p.exists() and prev_p.exists()):
        raise CatalogError("no previous catalogue to compare with (it appears after the next update)")

    def read(p: pathlib.Path, doc_name: str) -> tuple[dict[str, CatalogDoc], str | None]:
        data = p.read_bytes()
        docp = d / doc_name
        recs = parse(data, docp.read_bytes() if docp.exists() else None)
        return {r.download_url: r for r in recs}, ET.fromstring(data).get("releaseDate")

    cur, cur_rel = read(cur_p, "documentation.xml")
    # documentation.xml may not have changed in the same update; then both sides use the current one.
    prev_doc = "previous-documentation.xml" if (d / "previous-documentation.xml").exists() else "documentation.xml"
    prev, prev_rel = read(prev_p, prev_doc)
    order = lambda r: (r.doc_id, r.version)  # noqa: E731
    added = sorted((cur[u] for u in cur.keys() - prev.keys()), key=order)
    removed = sorted((prev[u] for u in prev.keys() - cur.keys()), key=order)
    # Same file, new revision: a PDF re-issued under the same name (date or size changed).
    revised = sorted(
        (cur[u] for u in cur.keys() & prev.keys()
         if (cur[u].revision_date, cur[u].filesize) != (prev[u].revision_date, prev[u].filesize)),
        key=order,
    )
    show = (lambda xs: xs[:limit]) if limit else (lambda xs: [])
    return {
        "previous_release": prev_rel, "current_release": cur_rel,
        "added": len(added), "removed": len(removed), "revised": len(revised),
        "added_docs": [(r.doc_id, r.version, r.title) for r in show(added)],
        "removed_docs": [(r.doc_id, r.version, r.title) for r in show(removed)],
        "revised_docs": [(r.doc_id, r.version, r.title) for r in show(revised)],
    }
