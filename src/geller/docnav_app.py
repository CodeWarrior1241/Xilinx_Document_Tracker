"""Keep the DocNav application's own catalogue in step with Geller's.

DocNav keeps its working catalogue in a per-user Application Data Directory
(Linux: ~/.local/share/Xilinx/DocNav). Observed on 2026-10-08, clicking "Update Catalog" in DocNav
2026.1 does exactly this there:

  xdocs.xml            -> previous-xdocs.xml          (same for xhubs.xml)
  new-xdocs.xml        -> copied to xdocs.xml          (new-* is what its startup check downloaded)
  docnav.ini           CurrentCatalogWebModifiedDate = the web Last-Modified of xdocs.xml
  delta3-search.dat, delta3-phrases-search.dat, delta3-toc-contents.dat, patterns-search.dat
                       re-downloaded from the same CDN directory

Geller does the same when its catalogue is newer ("push"), and adopts DocNav's catalogue when
DocNav's is newer ("pull", which only reads DocNav's files). Safeguards:

  * nothing is written while DocNav is running (it rewrites its files when it exits)
  * every file about to be replaced or created is first backed up to
    $GELLER_HOME/docnav-app-backups/<timestamp>/ with a manifest; `restore` puts the directory
    back exactly, removing files the push created
  * `dry_run` reports every change without writing anything

`new-documents.json` (DocNav's own "new documents" notification list) is left to DocNav.
"""

from __future__ import annotations

import datetime as dt
import email.utils
import getpass
import hashlib
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile

from . import docnav
from .config import Config

APP_CATALOGUES = ("xdocs.xml", "xhubs.xml")
INDEX_FILES = ("delta3-search.dat", "delta3-phrases-search.dat", "delta3-toc-contents.dat", "patterns-search.dat")
INI_KEY = "CurrentCatalogWebModifiedDate"
BACKUPS = "docnav-app-backups"
_RELEASE = re.compile(rb'releaseDate="([^"]+)"')


class AppBusy(docnav.CatalogError):
    pass


# ------------------------------------------------------------------ locating DocNav
def app_dir(cfg: Config) -> pathlib.Path:
    """DocNav's Application Data Directory (Qt AppDataLocation for organization Xilinx, app DocNav)."""
    if cfg["docnav"].get("app_data_dir"):
        return pathlib.Path(cfg["docnav"]["app_data_dir"]).expanduser()
    home = pathlib.Path.home()
    if os.name == "nt":
        base = pathlib.Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = home / "Library" / "Application Support"
    else:
        base = pathlib.Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share")
    return base / "Xilinx" / "DocNav"


def _instance_socket() -> pathlib.Path:
    return pathlib.Path(os.environ.get("TMPDIR") or tempfile.gettempdir()) / f"DocNavInstance1{getpass.getuser()}_"


def running() -> bool:
    """True if a DocNav instance is running for this user.

    DocNav allows one instance per user through a local socket named DocNavInstance1<user>_; a live
    instance accepts connections on it, a crashed one leaves a dead socket file behind.
    """
    if os.name == "nt":
        try:
            out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq docnav.exe"], capture_output=True, text=True).stdout
            return "docnav.exe" in out.lower()
        except OSError:
            return False
    sock = _instance_socket()
    if sock.exists():
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(2)
        try:
            s.connect(str(sock))
            return True
        except OSError:
            pass
        finally:
            s.close()
    proc = pathlib.Path("/proc")
    if proc.is_dir():
        for p in proc.iterdir():
            if p.name.isdigit():
                try:
                    if os.readlink(p / "exe").endswith("/DocNav/bin/docnav"):
                        return True
                except OSError:
                    continue
    return False


def stale_lock() -> pathlib.Path | None:
    """The single-instance socket a crashed DocNav left behind (new launches quit silently while it exists)."""
    if os.name == "nt":
        return None
    sock = _instance_socket()
    return sock if sock.exists() and not running() else None


# ------------------------------------------------------------------ small helpers
def release(path: pathlib.Path) -> str | None:
    if not path.exists():
        return None
    with open(path, "rb") as f:
        m = _RELEASE.search(f.read(4096))
    return m.group(1).decode() if m else None


def _ini_get(path: pathlib.Path, key: str) -> str | None:
    if not path.exists():
        return None
    for line in path.read_text(errors="replace").splitlines():
        if line.startswith(f"{key}="):
            return line.split("=", 1)[1]
    return None


def _ini_set(path: pathlib.Path, key: str, value: str) -> None:
    """Set a [General] key in a QSettings ini file, keeping its alphabetical key order."""
    lines = path.read_text(errors="replace").splitlines() if path.exists() else ["[General]"]
    if "[General]" not in lines:
        lines = ["[General]", *lines]
    start = lines.index("[General]") + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("[")), len(lines))
    for i in range(start, end):
        if lines[i].startswith(f"{key}="):
            lines[i] = f"{key}={value}"
            break
    else:
        pos = next((i for i in range(start, end) if lines[i] and lines[i].split("=", 1)[0] > key), end)
        lines.insert(pos, f"{key}={value}")
    tmp = path.with_name(f".{path.name}.geller-tmp")
    tmp.write_text("\n".join(lines) + "\n")
    os.replace(tmp, path)


def _iso(http_date: str | None) -> str | None:
    """'Tue, 25 Aug 2026 21:31:07 GMT' -> '2026-08-25T21:31:07.000Z' (DocNav's ini format)."""
    if not http_date:
        return None
    try:
        return email.utils.parsedate_to_datetime(http_date).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    except (TypeError, ValueError):
        return None


def _sha(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _copy(src: pathlib.Path, dst: pathlib.Path) -> None:
    tmp = dst.with_name(f".{dst.name}.geller-tmp")
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)


def _cdn_newer(cfg: Config, http, local: pathlib.Path) -> bool:
    """True if the CDN copy of a DocNav index file is newer than the local one (HEAD + Last-Modified)."""
    if not local.exists():
        return True
    r = http.request("HEAD", docnav.catalog_url(cfg, local.name), timeout=60)
    lm = r.headers.get("Last-Modified")
    if not lm:
        return False
    try:
        return email.utils.parsedate_to_datetime(lm).timestamp() > local.stat().st_mtime
    except (TypeError, ValueError):
        return False


# ------------------------------------------------------------------ status
def status(cfg: Config) -> dict:
    d = app_dir(cfg)
    g = docnav.catalog_dir(cfg)
    lock = stale_lock()
    return {
        "app_dir": str(d), "exists": d.is_dir(), "running": running(), "stale_lock": str(lock) if lock else None,
        "app_current": release(d / "xdocs.xml"), "app_new": release(d / "new-xdocs.xml"),
        "app_previous": release(d / "previous-xdocs.xml"), "app_web_modified": _ini_get(d / "docnav.ini", INI_KEY),
        "geller_current": release(g / "xdocs.xml"), "backups": len(list_backups(cfg)),
    }


# ------------------------------------------------------------------ push (Geller -> DocNav)
def plan_push(cfg: Config, http, force: bool = False) -> dict:
    """Every change a push would make, without writing anything."""
    d = app_dir(cfg)
    g = docnav.catalog_dir(cfg)
    state = docnav.load_state(cfg)
    changes: list[dict] = []
    catalogues: list[str] = []

    def add(name: str, what: str) -> None:
        changes.append({"file": name, "action": "replace" if (d / name).exists() else "create", "what": what})

    for name in APP_CATALOGUES:
        src = g / name
        if not src.exists():
            continue
        src_rel, cur_rel = release(src), release(d / name)
        if not force and (cur_rel or "") >= (src_rel or ""):
            continue
        catalogues.append(name)
        if (d / name).exists():
            add(f"previous-{name}", f"becomes the current {name} (release {cur_rel})")
        add(name, f"release {cur_rel or '—'} → {src_rel}")
        add(f"new-{name}", f"release {release(d / f'new-{name}') or '—'} → {src_rel}")
    ini_value = None
    iso = _iso(state.get("xdocs.xml", {}).get("last_modified"))
    if "xdocs.xml" in catalogues and iso and _ini_get(d / "docnav.ini", INI_KEY) != iso:
        ini_value = iso
        changes.append({"file": "docnav.ini", "action": "set key",
                        "what": f"{INI_KEY}: {_ini_get(d / 'docnav.ini', INI_KEY) or '—'} → {iso}"})
    index: list[str] = []
    if catalogues and cfg["docnav"].get("app_index", True):
        for name in INDEX_FILES:
            if _cdn_newer(cfg, http, d / name):
                index.append(name)
                add(name, "newer copy on the CDN")
    return {"app_dir": str(d), "catalogues": catalogues, "ini_value": ini_value, "index": index, "changes": changes}


def push(cfg: Config, http, force: bool = False, dry_run: bool = False) -> dict:
    """Install Geller's catalogue into DocNav the way DocNav's own "Update Catalog" does."""
    plan = plan_push(cfg, http, force)
    plan["applied"] = False
    if dry_run or not plan["changes"]:
        return plan
    if running():
        raise AppBusy("DocNav is running; close it first (it rewrites its files when it exits)")
    d = app_dir(cfg)
    g = docnav.catalog_dir(cfg)
    plan["backup"] = backup(cfg, [c["file"] for c in plan["changes"]])
    for name in plan["catalogues"]:
        cur = d / name
        if cur.exists():
            os.replace(cur, d / f"previous-{name}")
        _copy(g / name, cur)
        _copy(g / name, d / f"new-{name}")
    if plan["ini_value"]:
        _ini_set(d / "docnav.ini", INI_KEY, plan["ini_value"])
    for name in plan["index"]:
        status_, data, _ = http.fetch_file(docnav.catalog_url(cfg, name), max_bytes=500_000_000)
        if status_ == 200 and data:
            tmp = d / f".{name}.geller-tmp"
            tmp.write_bytes(data)
            os.replace(tmp, d / name)
    plan["applied"] = True
    prune_backups(cfg, int(cfg["docnav"].get("app_backups_keep", 5)))
    return plan


# ------------------------------------------------------------------ pull (DocNav -> Geller)
def plan_pull(cfg: Config) -> list[str]:
    d = app_dir(cfg)
    g = docnav.catalog_dir(cfg)
    return [n for n in APP_CATALOGUES
            if (d / n).exists() and (release(d / n) or "") > (release(g / n) or "")]


def pull(cfg: Config, dry_run: bool = False) -> list[str]:
    """Adopt DocNav's catalogue when it is newer (the user clicked "Update Catalog" in DocNav).

    Reads DocNav's files only; writes Geller's own catalogue (keeping Geller's previous copy).
    """
    names = plan_pull(cfg)
    if dry_run or not names:
        return names
    d = app_dir(cfg)
    g = docnav.catalog_dir(cfg)
    g.mkdir(parents=True, exist_ok=True)
    state = docnav.load_state(cfg)
    for name in names:
        info = docnav.inspect(name, (d / name).read_bytes())
        if (g / name).exists():
            os.replace(g / name, g / f"previous-{name}")
        _copy(d / name, g / name)
        e = state.get(name, {})
        e.update(info, sha256=_sha(g / name), etag=None, last_modified=None,
                 origin=f"docnav-app:{d}", updated_at=docnav._now())
        state[name] = e
    docnav._save_state(cfg, state)
    return names


def sync(cfg: Config, http, dry_run: bool = False) -> dict:
    """Make both catalogues match: the newer side wins."""
    d = app_dir(cfg)
    if not d.is_dir():
        return {"skipped": f"DocNav has not been run for this user yet ({d} does not exist)"}
    if running() and not dry_run:
        return {"skipped": "DocNav is running; close it and run `geller catalog app`"}
    pulled = pull(cfg, dry_run=dry_run)
    pushed = push(cfg, http, dry_run=dry_run)
    return {"pulled": pulled, **pushed}


# ------------------------------------------------------------------ backups
def _backups_root(cfg: Config) -> pathlib.Path:
    return cfg.root / BACKUPS


def backup(cfg: Config, names: list[str]) -> str:
    """Copy the files a push is about to touch; record which ones did not exist yet."""
    d = app_dir(cfg)
    bid = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    dest = _backups_root(cfg) / bid
    dest.mkdir(parents=True)
    files = {}
    for name in dict.fromkeys(names):
        src = d / name
        if src.exists():
            shutil.copy2(src, dest / name)
            files[name] = {"existed": True, "sha256": _sha(src), "bytes": src.stat().st_size}
        else:
            files[name] = {"existed": False}
    (dest / "manifest.json").write_text(json.dumps(
        {"created": docnav._now(), "app_dir": str(d), "files": files}, indent=2))
    return bid


def list_backups(cfg: Config) -> list[dict]:
    root = _backups_root(cfg)
    out = []
    for p in sorted(root.iterdir()) if root.is_dir() else []:
        m = p / "manifest.json"
        if m.exists():
            man = json.loads(m.read_text())
            out.append({"id": p.name, "created": man["created"], "files": len(man["files"]),
                        "bytes": sum(f.get("bytes", 0) for f in man["files"].values())})
    return out


def restore(cfg: Config, bid: str | None = None) -> dict:
    """Put DocNav's files back exactly as they were before a push."""
    backups = list_backups(cfg)
    if not backups:
        raise docnav.CatalogError("no DocNav backups to restore")
    bid = bid or backups[-1]["id"]
    src = _backups_root(cfg) / bid
    if not (src / "manifest.json").exists():
        raise docnav.CatalogError(f"no backup named {bid}")
    if running():
        raise AppBusy("DocNav is running; close it first")
    man = json.loads((src / "manifest.json").read_text())
    d = pathlib.Path(man["app_dir"])
    restored, removed = [], []
    for name, info in man["files"].items():
        if info["existed"]:
            _copy(src / name, d / name)
            restored.append(name)
        elif (d / name).exists():
            (d / name).unlink()  # the push created it; the original state had no such file
            removed.append(name)
    return {"backup": bid, "restored": restored, "removed": removed, "app_dir": str(d)}


def prune_backups(cfg: Config, keep: int) -> list[str]:
    """Delete Geller's oldest DocNav backups beyond `keep` (index files make them large)."""
    backups = list_backups(cfg)
    gone = [b["id"] for b in backups[:-keep]] if keep > 0 else []
    for bid in gone:
        shutil.rmtree(_backups_root(cfg) / bid)
    return gone
