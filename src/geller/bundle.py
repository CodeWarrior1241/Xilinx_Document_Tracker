"""Export / import the whole index as one tarball (for cloud sessions or a second machine)."""

from __future__ import annotations

import pathlib
import shutil
import sqlite3
import tarfile
import tempfile
import urllib.request

from .config import Config


def export(cfg: Config, out: pathlib.Path, include_auth: bool = False) -> pathlib.Path:
    db = cfg.db_path
    if not db.exists():
        raise FileNotFoundError(f"no index at {db}")
    with tempfile.TemporaryDirectory() as tmp:
        snap = pathlib.Path(tmp) / "geller.db"
        # A consistent copy even while WAL holds recent writes.
        src = sqlite3.connect(str(db))
        dst = sqlite3.connect(str(snap))
        with dst:
            src.backup(dst)
        src.close()
        dst.close()
        out.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(out, "w:gz") as tar:
            tar.add(snap, arcname="geller.db")
            if cfg.config_path.exists():
                tar.add(cfg.config_path, arcname="config.toml")
            if include_auth and cfg.auth_path.exists():
                tar.add(cfg.auth_path, arcname="auth/state.json")
    return out


def import_(cfg: Config, src: str, force: bool = False) -> pathlib.Path:
    if cfg.db_path.exists() and not force:
        raise FileExistsError(f"{cfg.db_path} exists; pass --force to replace it")
    with tempfile.TemporaryDirectory() as tmp:
        local = pathlib.Path(src)
        if src.startswith(("http://", "https://")):
            local = pathlib.Path(tmp) / "bundle.tar.gz"
            with urllib.request.urlopen(src) as r, open(local, "wb") as f:  # noqa: S310 - user-supplied URL
                shutil.copyfileobj(r, f)
        cfg.ensure_dirs()
        with tarfile.open(local, "r:gz") as tar:
            for m in tar.getmembers():
                if m.name not in ("geller.db", "config.toml", "auth/state.json"):
                    continue
                if m.name == "config.toml" and cfg.config_path.exists() and not force:
                    continue
                tar.extract(m, cfg.root, filter="data")
        for suffix in ("-wal", "-shm"):
            stale = pathlib.Path(str(cfg.db_path) + suffix)
            if stale.exists():
                stale.unlink()
    return cfg.db_path
