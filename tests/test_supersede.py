"""An older version is retired only once a latest version of the same document is indexed."""

import io

from conftest import add_item
from rich.console import Console

from geller.sources.base import Context, FetchResult, Source
from geller.store import ItemRef, Section
from geller.sync import SyncOptions, apply_plan, make_plan


class FakeSource(Source):
    name = "docs"

    def __init__(self, fail: set[str] = frozenset()):
        self.fail = set(fail)

    def fetch(self, ctx, ref):
        if ref.key in self.fail:
            raise RuntimeError("HttpError: 404")
        return FetchResult(sections=[Section(title="Intro", path="", url="u", text="new text " * 20)])


def new_ref(key="new-map", doc_id="UG901", change_key="z"):
    return ItemRef(source="docs", key=key, title=f"{doc_id} 2026.2", change_key=change_key, doc_id=doc_id,
                   release="2026.2", version="2026.2 English", latest=True)


def status(store, key, source="docs"):
    return store.items_for(source)[key]["status"]


def sync(ctx, src, refs):
    plan = make_plan(ctx, src, refs, SyncOptions())
    apply_plan(ctx, src, plan, refs, SyncOptions(), Console(file=io.StringIO()))
    return plan


def test_replacement_indexed_retires_old(cfg, store):
    add_item(store, key="old-map", release="2026.1")
    ctx = Context(cfg=cfg, store=store, http=None)
    plan = sync(ctx, FakeSource(), [new_ref()])
    assert status(store, "new-map") == "indexed" and status(store, "old-map") == "superseded"
    assert plan.held == {}


def test_failed_replacement_keeps_old_searchable(cfg, store):
    old = add_item(store, key="old-map", release="2026.1")
    ctx = Context(cfg=cfg, store=store, http=None)
    plan = sync(ctx, FakeSource(fail={"new-map"}), [new_ref()])
    assert status(store, "new-map") == "error" and status(store, "old-map") == "indexed"
    assert plan.held == {"UG901": old}
    # A later sync where the PDF appears retires the stand-in.
    sync(ctx, FakeSource(), [new_ref()])
    assert status(store, "new-map") == "indexed" and status(store, "old-map") == "superseded"


def test_wrongly_superseded_version_is_restored(cfg, store):
    """State left by the old engine: 2026.1 superseded while 2026.2 never downloaded."""
    older = add_item(store, key="older-map", release="2025.2")
    old = add_item(store, key="old-map", release="2026.1")
    failed = store.upsert_item(new_ref())
    store.mark_error(failed, "HttpError: 404", "z")
    store.set_status([older, old], "superseded")
    ctx = Context(cfg=cfg, store=store, http=None)
    plan = make_plan(ctx, FakeSource(), [new_ref()], SyncOptions())
    assert plan.restored == [old] and plan.held == {"UG901": old} and plan.superseded == []
    sync(ctx, FakeSource(fail={"new-map"}), [new_ref()])
    assert status(store, "old-map") == "indexed" and status(store, "older-map") == "superseded"


def test_given_up_replacement_still_restores(cfg, store):
    old = add_item(store, key="old-map", release="2026.1")
    failed = store.upsert_item(new_ref())
    for _ in range(3):
        store.mark_error(failed, "HttpError: 404", "z")
    store.set_status([old], "superseded")
    ctx = Context(cfg=cfg, store=store, http=None)
    plan = make_plan(ctx, FakeSource(), [new_ref()], SyncOptions())
    assert plan.given_up == 1 and plan.restored == [old] and plan.held == {"UG901": old}


def test_copy_in_another_source_counts_as_replacement(cfg, store):
    add_item(store, key="old-map", release="2026.1")
    add_item(store, source="portal", key="ug901-html", release="2026.2")
    ctx = Context(cfg=cfg, store=store, http=None)
    plan = make_plan(ctx, FakeSource(), [new_ref()], SyncOptions())
    old_id = store.items_for("docs")["old-map"]["id"]
    assert plan.superseded == [old_id] and plan.held == {}


def test_only_newest_old_version_is_kept(cfg, store):
    a = add_item(store, key="map-2025.2", release="2025.2")
    b = add_item(store, key="map-2026.1", release="2026.1")
    ctx = Context(cfg=cfg, store=store, http=None)
    plan = make_plan(ctx, FakeSource(), [new_ref()], SyncOptions())
    assert plan.held == {"UG901": b} and plan.superseded == [a]
