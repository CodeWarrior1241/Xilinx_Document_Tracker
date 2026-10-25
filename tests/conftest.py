import pathlib

import pytest

from geller.config import Config
from geller.store import ItemRef, Section, Store


@pytest.fixture
def cfg(tmp_path: pathlib.Path) -> Config:
    c = Config.load(tmp_path)
    c.ensure_dirs()
    return c


@pytest.fixture
def store(cfg: Config) -> Store:
    s = Store(cfg.db_path)
    yield s
    s.close()


def add_item(store: Store, source="docs", key="k1", doc_id="UG901", title="Vivado Synthesis",
             sections=(), latest=True, release="2026.1", own_ids=(), change_key="c1") -> int:
    ref = ItemRef(source=source, key=key, title=title, change_key=change_key, doc_id=doc_id,
                  doc_type="User Guide", release=release, version=f"{release} English",
                  latest=latest, updated="2026-07-08", url=f"https://example/{key}",
                  own_ids=list(own_ids))
    iid = store.upsert_item(ref)
    store.replace_sections(iid, [Section(**s) if isinstance(s, dict) else s for s in sections],
                           list(own_ids), f"{doc_id}: {title}")
    store.mark_indexed(iid, change_key)
    return iid
