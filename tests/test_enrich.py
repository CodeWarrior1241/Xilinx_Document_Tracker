import json
import re
import threading
import time

import pytest
from conftest import add_item

from geller import enrich
from geller.store import Section


class FakeLLM:
    def __init__(self, delay=0.0):
        self.calls = 0
        self.delay = delay
        self.lock = threading.Lock()

    def model_id(self, alias):
        return "fake-haiku"

    def complete(self, system, prompt, model="cheap", max_tokens=0):
        with self.lock:
            self.calls += 1
        time.sleep(self.delay)
        ids = re.findall(r"### id=(\d+)", prompt)
        return json.dumps({"items": [{"id": i, "summary": "s", "keywords": ["k"]} for i in ids]})


def seed(store, n=30):
    add_item(store, key="ug", doc_id="UG901", sections=[
        Section(title=f"Topic {i}", text=f"Section {i} body text about synthesis settings. " * 3) for i in range(n)
    ])


def test_store_is_only_read_on_the_calling_thread(cfg, store):
    seed(store)
    threads = set()
    body = store.body

    def recording_body(sid):
        threads.add(threading.current_thread().name)
        return body(sid)

    store.body = recording_body
    out = enrich.run_direct(cfg, store, FakeLLM(), 100, parallel=3)
    assert out["enriched"] == 30 and out["failed_calls"] == 0
    assert threads == {threading.current_thread().name}


def test_unexpected_error_cancels_queued_calls(cfg, store):
    seed(store)
    llm = FakeLLM(delay=0.05)

    def broken(*a, **kw):
        raise RuntimeError("disk full")

    store.put_enrichment = broken
    with pytest.raises(RuntimeError):
        enrich.run_direct(cfg, store, llm, 100, parallel=2)
    assert llm.calls < 5  # of 5 groups; queued ones were cancelled, not drained
