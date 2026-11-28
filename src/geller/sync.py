"""Sync engine: discover -> diff against the manifest -> fetch new/changed -> store -> retire."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from rich.console import Console
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeRemainingColumn

from .sources import Context, FetchResult, Source
from .store import ItemRef, now

# Item metadata learned while fetching (HTTP validators) that discovery does not know about.
_KEEP_META = ("etag", "last_modified", "bytes")
MAX_ATTEMPTS = 3  # failed fetches of the same version before a sync stops retrying it


@dataclass
class SyncOptions:
    plan_only: bool = False
    limit: int | None = None
    only: set[str] | None = None
    refetch: bool = False
    revalidate: bool = False   # conditional re-download of unchanged items (sources that support it)


@dataclass
class Plan:
    source: str
    new: list[ItemRef] = field(default_factory=list)
    changed: list[ItemRef] = field(default_factory=list)
    revalidate: list[ItemRef] = field(default_factory=list)  # unchanged, but re-checked by ETag
    unchanged: int = 0
    given_up: int = 0                                        # repeatedly failing, version unchanged
    restored: list[int] = field(default_factory=list)       # item ids back from superseded/gone
    superseded: list[int] = field(default_factory=list)
    gone: list[int] = field(default_factory=list)
    # doc_id -> older item kept searchable because no latest version of that document is indexed
    # yet (e.g. the new PDF 404s); retired as soon as its replacement is indexed.
    held: dict[str, int] = field(default_factory=dict)
    complete: bool = True


def make_plan(ctx: Context, src: Source, refs: list[ItemRef], opts: SyncOptions) -> Plan:
    known = ctx.store.items_for(src.name)
    plan = Plan(source=src.name, complete=not (opts.limit or opts.only))
    discovered: set[str] = set()
    doc_ids_seen: set[str] = set()
    ready: set[str] = set()  # doc_ids whose discovered latest version is already indexed here
    for ref in refs:
        discovered.add(ref.key)
        if ref.doc_id:
            doc_ids_seen.add(ref.doc_id.upper())
        row = known.get(ref.key)
        if (row is not None and ref.doc_id and ref.latest
                and (row["status"] == "indexed"
                     or (row["status"] in ("superseded", "gone") and row["change_key"] == ref.change_key
                         and not opts.refetch))):  # the last case is restored below
            ready.add(ref.doc_id.upper())
        if row is None:
            plan.new.append(ref)
            continue
        stored = json.loads(row["meta"] or "{}")
        for k in _KEEP_META:
            if k in stored:
                ref.meta.setdefault(k, stored[k])
        if (row["status"] == "error" and row["attempts"] >= MAX_ATTEMPTS
                and row["change_key"] == ref.change_key and not opts.refetch):
            plan.given_up += 1  # e.g. a catalogue entry whose file 404s; retried when the entry changes
            continue
        if opts.refetch or row["change_key"] != ref.change_key or row["status"] in ("error", "pending"):
            plan.changed.append(ref)
        else:
            plan.unchanged += 1
            if row["status"] in ("superseded", "gone"):
                plan.restored.append(int(row["id"]))
            elif opts.revalidate and src.supports_revalidate and (ref.meta.get("etag") or ref.meta.get("last_modified")):
                plan.revalidate.append(ref)
    if plan.complete:
        older: dict[str, list] = {}  # doc_id -> undiscovered rows of a document that is still listed
        for key, row in known.items():
            if key in discovered or row["status"] == "gone":
                continue
            if row["doc_id"] and row["doc_id"].upper() in doc_ids_seen:
                older.setdefault(row["doc_id"].upper(), []).append(row)
            elif row["status"] != "superseded":
                plan.gone.append(int(row["id"]))
        covered = ready | ctx.store.indexed_latest_doc_ids(exclude_source=src.name)
        for doc_id, rows in older.items():
            keeper = None
            if doc_id not in covered:
                # The newest version that was indexed and current stays until a replacement is indexed.
                candidates = [r for r in rows if r["fetched_at"] and r["latest"]
                              and r["status"] in ("indexed", "superseded")]
                if candidates:
                    keeper = max(candidates, key=lambda r: (r["fetched_at"], r["id"]))
                    plan.held[doc_id] = int(keeper["id"])
                    if keeper["status"] == "superseded":
                        plan.restored.append(int(keeper["id"]))
            plan.superseded.extend(int(r["id"]) for r in rows
                                   if r is not keeper and r["status"] != "superseded")
    return plan


def apply_plan(ctx: Context, src: Source, plan: Plan, refs: list[ItemRef], opts: SyncOptions,
               console: Console) -> dict:
    store = ctx.store
    # Refresh metadata (latest flags, titles) for everything discovered; cheap and keeps filters right.
    ids_by_key: dict[str, int] = {}
    for ref in refs:
        ids_by_key[ref.key] = store.upsert_item(ref)
    store.set_status(plan.restored, "indexed")
    store.set_status(plan.superseded, "superseded")
    store.set_status(plan.gone, "gone")

    for ref in plan.revalidate:
        ref.meta["revalidate"] = True  # transient: read by the source, never stored
    todo = plan.new + plan.changed + plan.revalidate
    if opts.limit:
        todo = todo[: opts.limit]
    stats = {"fetched": 0, "sections": 0, "errors": 0, "not_modified": 0}
    if not todo:
        if plan.complete:
            store.set_meta(f"last_sync:{src.name}", now())
        return stats

    with Progress(
        TextColumn(f"[bold]{src.name}[/]"), BarColumn(), MofNCompleteColumn(),
        TextColumn("{task.fields[last]}", style="dim"), TimeRemainingColumn(),
        console=console, transient=False,
    ) as prog:
        task = prog.add_task(src.name, total=len(todo), last="")

        def on_result(ref: ItemRef, res: FetchResult | None, err: Exception | None) -> None:
            item_id = ids_by_key[ref.key]
            ref.meta.pop("revalidate", None)
            if err is not None:
                store.mark_error(item_id, f"{type(err).__name__}: {err}", ref.change_key)
                stats["errors"] += 1
            else:
                if res.title:
                    ref.title = res.title
                ref.meta.update({k: v for k, v in res.meta.items() if v is not None})
                store.upsert_item(ref)
                if res.not_modified:
                    stats["not_modified"] += 1
                else:
                    label = f"{ref.doc_id}: {ref.title}" if ref.doc_id else ""
                    n = store.replace_sections(item_id, res.sections, ref.own_ids + res.own_ids, label)
                    stats["fetched"] += 1
                    stats["sections"] += n
                store.mark_indexed(item_id, ref.change_key)
                if ref.latest and ref.doc_id:
                    kept = plan.held.pop(ref.doc_id.upper(), None)
                    if kept is not None:  # the replacement is in: retire the stand-in
                        store.set_status([kept], "superseded")
                        plan.superseded.append(kept)
            prog.update(task, advance=1, last=(ref.doc_id or ref.title or ref.key)[:48])

        src.fetch_many(ctx, todo, on_result)
    if plan.complete:
        store.set_meta(f"last_sync:{src.name}", now())
    return stats
