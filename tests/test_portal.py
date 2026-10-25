from conftest import add_item

from geller.sources.portal import unavailable_pdfs
from geller.store import ItemRef, Section


def failed(store, key, doc_id, error, latest=True):
    iid = store.upsert_item(ItemRef(source="docs", key=key, title=doc_id, change_key="c1", doc_id=doc_id,
                                    latest=latest))
    store.mark_error(iid, error, "c1")


def test_unavailable_pdfs(store):
    failed(store, "ug1788", "UG1788", "HttpError: 404 https://download.amd.com/docnav/documents/UG1788.pdf")
    failed(store, "xapp627", "XAPP627", "DependencyError: cryptography>=3.1 is required for AES algorithm")
    # A 404 on one entry while the latest version is indexed: nothing for the portal to fill.
    failed(store, "ug901-old", "UG901", "HttpError: 404 https://download.amd.com/docnav/documents/UG901_old.pdf",
           latest=False)
    add_item(store, key="ug901", doc_id="UG901", sections=[Section(title="T", text="body")])
    assert unavailable_pdfs(store) == {"UG1788"}
