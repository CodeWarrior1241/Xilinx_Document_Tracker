"""SQLite store: manifest (items), sections, FTS5 index, identifier index, enrichment, usage.

Section text is stored once, in the FTS5 table (rowid = sections.id), which still supports
bm25() and snippet(). Enrichment is keyed by a hash of the section text, so a re-synced section
whose text did not change gets its keywords back without another model call.
"""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import sqlite3
import threading
from dataclasses import dataclass, field
from typing import Iterable

from . import ids as idmod
from .normalize import text_hash

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS items(
  id INTEGER PRIMARY KEY,
  source TEXT NOT NULL,
  key TEXT NOT NULL,
  doc_id TEXT, title TEXT, doc_type TEXT, release TEXT, version TEXT,
  latest INTEGER NOT NULL DEFAULT 1,
  updated TEXT, url TEXT, meta TEXT,
  change_key TEXT,
  status TEXT NOT NULL DEFAULT 'pending',
  fetched_at TEXT, seen_at TEXT, error TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  UNIQUE(source, key)
);
CREATE INDEX IF NOT EXISTS items_doc ON items(doc_id);
CREATE INDEX IF NOT EXISTS items_status ON items(source, status);
CREATE TABLE IF NOT EXISTS sections(
  id INTEGER PRIMARY KEY,
  item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  ord INTEGER NOT NULL,
  title TEXT, path TEXT, url TEXT, page INTEGER,
  text_hash TEXT NOT NULL,
  chars INTEGER NOT NULL DEFAULT 0,
  UNIQUE(item_id, ord)
);
CREATE INDEX IF NOT EXISTS sections_hash ON sections(text_hash);
CREATE TABLE IF NOT EXISTS ids(
  norm TEXT NOT NULL,
  kind TEXT NOT NULL,
  section_id INTEGER NOT NULL REFERENCES sections(id) ON DELETE CASCADE,
  own INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(norm, section_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ids_section ON ids(section_id);
CREATE TABLE IF NOT EXISTS enrich(
  text_hash TEXT PRIMARY KEY, model TEXT, data TEXT NOT NULL, created_at TEXT
);
CREATE TABLE IF NOT EXISTS usage(
  day TEXT, backend TEXT, model TEXT,
  calls INTEGER NOT NULL DEFAULT 0, tokens_in INTEGER NOT NULL DEFAULT 0,
  tokens_out INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(day, backend, model)
);
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY, command TEXT, started TEXT, finished TEXT, stats TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
  title, path, ids, keywords, body,
  tokenize = "porter unicode61 tokenchars '_'"
);
"""


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


@dataclass
class Section:
    title: str
    text: str
    path: str = ""
    url: str | None = None
    page: int | None = None


@dataclass
class ItemRef:
    """What discovery knows about one document before fetching it."""

    source: str
    key: str
    title: str
    change_key: str
    doc_id: str | None = None
    doc_type: str | None = None
    release: str | None = None
    version: str | None = None
    latest: bool = True
    updated: str | None = None
    url: str | None = None
    meta: dict = field(default_factory=dict)
    # Identifiers that name this item itself (an AR's own number, a design advisory's KB number).
    own_ids: list[tuple[str, str]] = field(default_factory=list)


def keywords_from_enrichment(data: dict) -> str:
    parts: list[str] = []
    if data.get("summary"):
        parts.append(str(data["summary"]))
    for key in ("keywords", "questions", "symptoms"):
        vals = data.get(key) or []
        if isinstance(vals, str):
            vals = [vals]
        parts.extend(str(v) for v in vals)
    return " ; ".join(p for p in parts if p)


class Store:
    def __init__(self, path: pathlib.Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(str(path), timeout=60, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        self.lock = threading.RLock()

    def close(self) -> None:
        self.db.close()

    # ---------------------------------------------------------------- meta / runs / usage
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self.lock, self.db:
            self.db.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def start_run(self, command: str) -> int:
        with self.lock, self.db:
            cur = self.db.execute("INSERT INTO runs(command, started) VALUES(?, ?)", (command, now()))
            return int(cur.lastrowid)

    def finish_run(self, run_id: int, stats: dict) -> None:
        with self.lock, self.db:
            self.db.execute(
                "UPDATE runs SET finished=?, stats=? WHERE id=?", (now(), json.dumps(stats), run_id)
            )

    def add_usage(self, backend: str, model: str, tokens_in: int, tokens_out: int) -> None:
        day = dt.date.today().isoformat()
        with self.lock, self.db:
            self.db.execute(
                "INSERT INTO usage(day, backend, model, calls, tokens_in, tokens_out) "
                "VALUES(?, ?, ?, 1, ?, ?) ON CONFLICT(day, backend, model) DO UPDATE SET "
                "calls=calls+1, tokens_in=tokens_in+excluded.tokens_in, "
                "tokens_out=tokens_out+excluded.tokens_out",
                (day, backend, model, tokens_in, tokens_out),
            )

    # ---------------------------------------------------------------- manifest
    def items_for(self, source: str) -> dict[str, sqlite3.Row]:
        rows = self.db.execute("SELECT * FROM items WHERE source=?", (source,)).fetchall()
        return {r["key"]: r for r in rows}

    def indexed_latest_doc_ids(self, exclude_source: str | None = None) -> set[str]:
        """Upper-cased doc_ids with an indexed latest version (in sources other than exclude_source)."""
        rows = self.db.execute(
            "SELECT DISTINCT UPPER(doc_id) FROM items WHERE status='indexed' AND latest=1 "
            "AND doc_id IS NOT NULL AND source IS NOT ?", (exclude_source,)).fetchall()
        return {r[0] for r in rows}

    def upsert_item(self, ref: ItemRef) -> int:
        """Insert or refresh an item's metadata. Never touches change_key or status."""
        with self.lock, self.db:
            row = self.db.execute(
                "SELECT id FROM items WHERE source=? AND key=?", (ref.source, ref.key)
            ).fetchone()
            vals = (
                ref.doc_id, ref.title, ref.doc_type, ref.release, ref.version, int(ref.latest),
                ref.updated, ref.url, json.dumps(ref.meta), now(),
            )
            if row:
                self.db.execute(
                    "UPDATE items SET doc_id=?, title=?, doc_type=?, release=?, version=?, "
                    "latest=?, updated=?, url=?, meta=?, seen_at=? WHERE id=?",
                    (*vals, row["id"]),
                )
                return int(row["id"])
            cur = self.db.execute(
                "INSERT INTO items(source, key, doc_id, title, doc_type, release, version, latest, "
                "updated, url, meta, seen_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (ref.source, ref.key, *vals),
            )
            return int(cur.lastrowid)

    def mark_seen(self, item_id: int) -> None:
        with self.lock, self.db:
            self.db.execute("UPDATE items SET seen_at=? WHERE id=?", (now(), item_id))

    def mark_indexed(self, item_id: int, change_key: str) -> None:
        with self.lock, self.db:
            self.db.execute(
                "UPDATE items SET status='indexed', change_key=?, fetched_at=?, error=NULL, "
                "attempts=0 WHERE id=?",
                (change_key, now(), item_id),
            )

    def mark_error(self, item_id: int, error: str, change_key: str | None = None) -> None:
        """Record a failed fetch. An item that was indexed before keeps its old sections (and its
        change key, so the next sync retries); a never-indexed item remembers which version failed."""
        with self.lock, self.db:
            self.db.execute(
                "UPDATE items SET error=?, attempts=attempts+1, "
                "change_key=CASE WHEN status='indexed' THEN change_key ELSE ? END, "
                "status=CASE WHEN status='indexed' THEN 'indexed' ELSE 'error' END WHERE id=?",
                (error[:1000], change_key, item_id),
            )

    def set_status(self, item_ids: Iterable[int], status: str) -> int:
        ids_ = list(item_ids)
        with self.lock, self.db:
            for i in ids_:
                self.db.execute("UPDATE items SET status=? WHERE id=?", (status, i))
        return len(ids_)

    # ---------------------------------------------------------------- sections
    def _delete_sections(self, item_id: int) -> None:
        sids = [r[0] for r in self.db.execute("SELECT id FROM sections WHERE item_id=?", (item_id,))]
        for sid in sids:
            self.db.execute("DELETE FROM fts WHERE rowid=?", (sid,))
        self.db.execute("DELETE FROM sections WHERE item_id=?", (item_id,))

    def replace_sections(
        self, item_id: int, sections: list[Section], own_ids: list[tuple[str, str]] | None = None,
        doc_label: str = "",
    ) -> int:
        """Replace an item's sections in one transaction. Returns the number stored."""
        own_ids = own_ids or []
        with self.lock, self.db:
            self._delete_sections(item_id)
            n = 0
            for ord_, sec in enumerate(sections):
                text = sec.text.strip()
                if not text:
                    continue
                h = text_hash(text)
                cur = self.db.execute(
                    "INSERT INTO sections(item_id, ord, title, path, url, page, text_hash, chars) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                    (item_id, ord_, sec.title, sec.path, sec.url, sec.page, h, len(text)),
                )
                sid = int(cur.lastrowid)
                found = idmod.extract(f"{sec.title}\n{text}")
                own_norms = {norm for _, norm in own_ids}
                all_ids = list(own_ids) + [x for x in found if x[1] not in own_norms]
                for kind, norm in all_ids:
                    self.db.execute(
                        "INSERT OR IGNORE INTO ids(norm, kind, section_id, own) VALUES(?, ?, ?, ?)",
                        (norm, kind, sid, int(norm in own_norms)),
                    )
                ids_text = " ".join(idmod.display(norm) for _, norm in all_ids)
                if doc_label:
                    ids_text = f"{doc_label} {ids_text}"
                row = self.db.execute("SELECT data FROM enrich WHERE text_hash=?", (h,)).fetchone()
                kw = keywords_from_enrichment(json.loads(row["data"])) if row else ""
                self.db.execute(
                    "INSERT INTO fts(rowid, title, path, ids, keywords, body) VALUES(?, ?, ?, ?, ?, ?)",
                    (sid, sec.title or "", sec.path or "", ids_text, kw, text),
                )
                n += 1
            return n

    def section(self, section_id: int) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT s.*, f.body, f.keywords, i.source, i.doc_id, i.title AS item_title, "
            "i.doc_type, i.release, i.version, i.url AS item_url, i.status, i.latest, i.key AS item_key "
            "FROM sections s JOIN fts f ON f.rowid = s.id JOIN items i ON i.id = s.item_id "
            "WHERE s.id=?",
            (section_id,),
        ).fetchone()

    def item_sections(self, item_id: int) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT id, ord, title, path, url, page, chars FROM sections WHERE item_id=? ORDER BY ord",
            (item_id,),
        ).fetchall()

    # ---------------------------------------------------------------- enrichment
    def put_enrichment(self, h: str, model: str, data: dict) -> None:
        kw = keywords_from_enrichment(data)
        with self.lock, self.db:
            self.db.execute(
                "INSERT INTO enrich(text_hash, model, data, created_at) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(text_hash) DO UPDATE SET model=excluded.model, data=excluded.data, "
                "created_at=excluded.created_at",
                (h, model, json.dumps(data), now()),
            )
            for (sid,) in self.db.execute("SELECT id FROM sections WHERE text_hash=?", (h,)).fetchall():
                self.db.execute("UPDATE fts SET keywords=? WHERE rowid=?", (kw, sid))

    def pending_enrichment(self, sources: list[str], limit: int,
                           section_ids: Iterable[int] | None = None) -> list[sqlite3.Row]:
        """Current sections with no enrichment yet, in source-priority order (optionally only
        `section_ids`, e.g. an evaluation pool)."""
        sources = [s for s in sources if s.isalpha()]  # names are interpolated into the ORDER BY
        order = " ".join(f"WHEN '{s}' THEN {n}" for n, s in enumerate(sources)) or "WHEN '' THEN 0"
        only, params = "", []
        if section_ids is not None:
            only = " AND s.id IN (SELECT value FROM json_each(?))"
            params.append(json.dumps(sorted({int(x) for x in section_ids})))
        return self.db.execute(
            "SELECT s.id, s.text_hash, s.title, s.path, i.source, i.doc_id, i.title AS item_title "
            "FROM sections s JOIN items i ON i.id = s.item_id "
            "LEFT JOIN enrich e ON e.text_hash = s.text_hash "
            f"WHERE e.text_hash IS NULL AND i.status='indexed' AND i.latest=1 AND s.chars >= 80{only} "
            f"ORDER BY CASE i.source {order} ELSE 99 END, i.updated DESC, s.id "
            "LIMIT ?",
            (*params, limit),
        ).fetchall()

    def body(self, section_id: int) -> str:
        row = self.db.execute("SELECT body FROM fts WHERE rowid=?", (section_id,)).fetchone()
        return row["body"] if row else ""

    # ---------------------------------------------------------------- maintenance
    def prune(self, statuses: list[str]) -> int:
        rows = self.db.execute(
            f"SELECT id FROM items WHERE status IN ({','.join('?' * len(statuses))})", statuses
        ).fetchall()
        with self.lock, self.db:
            for (iid,) in rows:
                self._delete_sections(iid)
                self.db.execute("DELETE FROM items WHERE id=?", (iid,))
        return len(rows)

    def optimize(self) -> None:
        with self.lock, self.db:
            self.db.execute("INSERT INTO fts(fts) VALUES('optimize')")

    def stats(self) -> dict:
        q = self.db.execute
        by_source: dict[str, dict] = {}
        for r in q("SELECT source, status, COUNT(*) AS n FROM items GROUP BY source, status"):
            by_source.setdefault(r["source"], {})[r["status"]] = r["n"]
        sections = {
            r["source"]: r["n"]
            for r in q(
                "SELECT i.source, COUNT(*) AS n FROM sections s JOIN items i ON i.id=s.item_id "
                "GROUP BY i.source"
            )
        }
        enriched = {
            r["source"]: r["n"]
            for r in q(
                "SELECT i.source, COUNT(*) AS n FROM sections s JOIN items i ON i.id=s.item_id "
                "JOIN enrich e ON e.text_hash=s.text_hash GROUP BY i.source"
            )
        }
        last_sync = {
            r["source"]: r["t"]
            for r in q("SELECT key AS source, value AS t FROM meta WHERE key LIKE 'last_sync:%'")
        }
        usage = [dict(r) for r in q(
            "SELECT backend, model, SUM(calls) AS calls, SUM(tokens_in) AS tokens_in, "
            "SUM(tokens_out) AS tokens_out FROM usage GROUP BY backend, model"
        )]
        errors = [dict(r) for r in q(
            "SELECT source, key, title, error FROM items WHERE error IS NOT NULL "
            "ORDER BY attempts DESC, id DESC LIMIT 5"
        )]
        size = self.path.stat().st_size if self.path.exists() else 0
        wal = pathlib.Path(str(self.path) + "-wal")
        size += wal.stat().st_size if wal.exists() else 0
        return {
            "items": by_source, "sections": sections, "enriched": enriched,
            "last_sync": {k.split(":", 1)[1]: v for k, v in last_sync.items()},
            "usage": usage, "errors": errors, "db_bytes": size,
        }
