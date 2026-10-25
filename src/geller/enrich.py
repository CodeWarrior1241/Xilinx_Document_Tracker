"""Index-time enrichment: Haiku writes the words a searcher would use, so BM25 can find them.

Each section gets a one-line summary, keywords, the questions it answers and symptom phrases
(error text a user would paste). They land in the `keywords` FTS column. Results are keyed by
the section text's hash, so nothing is paid for twice.

Three ways to run it:
  direct   `geller enrich` calls the configured backend (cli or api)
  batch    `geller enrich --batch` submits an Anthropic Message Batch (50% price), `--collect` reads it
  packets  `geller enrich --export FILE` / `--import FILE` for a Claude Code session to process
"""

from __future__ import annotations

import json
import pathlib
from concurrent.futures import ThreadPoolExecutor, as_completed

from .config import Config
from .llm import LLM, CallCapReached, LLMError, extract_json
from .store import Store

SYSTEM = """\
You build search metadata for an index of AMD/Xilinx adaptive-computing documentation \
(Vivado, Vitis, Vitis HLS, PetaLinux, IP product guides, device user guides, data sheets, \
Answer Records). FPGA engineers search it with keyword (BM25) queries and pasted error messages.

For each section you are given, return:
- "summary": one sentence (at most 30 words) saying what the section tells the reader.
- "keywords": up to 12 search terms a user might type that do not already dominate the text: \
synonyms, expanded and abbreviated forms (e.g. "CDC" and "clock domain crossing"), Tcl commands, \
properties, IP names, device families, message IDs.
- "questions": up to 3 short questions this section answers, phrased the way an engineer would ask.
- "symptoms": up to 3 error messages, warnings or observable symptoms this section helps with, \
written as a user would paste or describe them; [] if none.

Use only facts present in the section. Reply with JSON only, no prose, in exactly this shape:
{"items": [{"id": "<section id>", "summary": "...", "keywords": [...], "questions": [...], "symptoms": [...]}]}
"""


def build_prompt(store: Store, rows, max_chars: int) -> str:
    parts = []
    for r in rows:
        body = store.body(r["id"])
        if len(body) > max_chars:
            body = body[:max_chars] + "\n[...truncated]"
        doc = " ".join(x for x in (r["doc_id"], r["item_title"]) if x)
        parts.append(
            f"### id={r['id']}\nDocument: {doc}\nLocation: {r['path'] or ''}\n"
            f"Section: {r['title'] or ''}\n\n{body}\n"
        )
    return "Sections:\n\n" + "\n".join(parts)


def parse_items(text: str) -> dict[int, dict]:
    data = extract_json(text)
    items = data.get("items", []) if isinstance(data, dict) else data
    out: dict[int, dict] = {}
    for it in items or []:
        try:
            sid = int(str(it.get("id")).strip().removeprefix("id="))
        except (TypeError, ValueError):
            continue
        out[sid] = {
            "summary": str(it.get("summary") or "")[:400],
            "keywords": [str(x) for x in (it.get("keywords") or [])][:16],
            "questions": [str(x) for x in (it.get("questions") or [])][:4],
            "symptoms": [str(x) for x in (it.get("symptoms") or [])][:4],
        }
    return out


def _batches(rows, size: int):
    for i in range(0, len(rows), size):
        yield rows[i:i + size]


def run_direct(cfg: Config, store: Store, llm: LLM, limit: int, sources: list[str] | None = None,
               parallel: int = 3, progress=None, section_ids=None) -> dict:
    ec = cfg["enrich"]
    priority = sources or ec["priority"]
    rows = store.pending_enrichment(priority, limit, section_ids)
    stats = {"pending_selected": len(rows), "enriched": 0, "failed_calls": 0, "stopped": ""}
    if not rows:
        return stats
    hash_of = {r["id"]: r["text_hash"] for r in rows}
    model = llm.model_id("cheap")
    groups = list(_batches(rows, int(ec["batch_size"])))
    # Prompts are read here, not in the workers: the store's one connection is shared, and SQLite
    # rejects concurrent use of a connection ("bad parameter or other API misuse", seen 2026-10-12
    # while this thread was writing enrichments). Workers only call the model.
    prompts = [build_prompt(store, g, int(ec["max_chars_per_section"])) for g in groups]
    task = progress.add_task("enrich", total=len(rows), last="") if progress else None

    def work(group, prompt):
        reply = llm.complete(SYSTEM, prompt, "cheap", max_tokens=350 * len(group) + 300)
        return group, parse_items(reply)

    with ThreadPoolExecutor(max_workers=max(1, parallel)) as ex:
        futs = [ex.submit(work, g, p) for g, p in zip(groups, prompts)]
        try:
            for fut in as_completed(futs):
                try:
                    group, items = fut.result()
                except CallCapReached as e:
                    stats["stopped"] = str(e)
                    for f in futs:
                        f.cancel()
                    continue
                except LLMError as e:
                    stats["failed_calls"] += 1
                    stats["stopped"] = stats["stopped"] or str(e)
                    continue
                for sid, data in items.items():
                    if sid in hash_of:
                        store.put_enrichment(hash_of[sid], model, data)
                        stats["enriched"] += 1
                if progress:
                    progress.update(task, advance=len(group))
        except BaseException:
            # Anything else (or Ctrl-C) ends the run now; without this the pool would first make
            # every queued model call.
            for f in futs:
                f.cancel()
            raise
    return stats


# ------------------------------------------------------------------ packets (host-agent mode)
def export_packets(cfg: Config, store: Store, limit: int, path: pathlib.Path,
                   sources: list[str] | None = None, section_ids=None) -> dict:
    ec = cfg["enrich"]
    rows = store.pending_enrichment(sources or ec["priority"], limit, section_ids)
    path.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with open(path, "w") as f:
        for i, group in enumerate(_batches(rows, int(ec["batch_size"]))):
            f.write(json.dumps({
                "packet_id": f"p{i:05d}",
                "system": SYSTEM,
                "prompt": build_prompt(store, group, int(ec["max_chars_per_section"])),
                "sections": {str(r["id"]): r["text_hash"] for r in group},
            }) + "\n")
            n += 1
    return {"packets": n, "sections": len(rows), "path": str(path)}


def import_results(store: Store, results_path: pathlib.Path, packets_path: pathlib.Path | None) -> dict:
    """Read {"packet_id", "output"} lines (output = the model's JSON reply, as text or object)."""
    hashes: dict[str, str] = {}
    if packets_path and packets_path.exists():
        for line in packets_path.read_text().splitlines():
            if line.strip():
                hashes.update(json.loads(line)["sections"])
    stats = {"lines": 0, "enriched": 0, "unparsed": 0}
    for line in results_path.read_text().splitlines():
        if not line.strip():
            continue
        stats["lines"] += 1
        rec = json.loads(line)
        out = rec.get("output")
        try:
            items = parse_items(out if isinstance(out, str) else json.dumps(out))
        except LLMError:
            stats["unparsed"] += 1
            continue
        for sid, data in items.items():
            h = hashes.get(str(sid))
            if h is None:
                row = store.db.execute("SELECT text_hash FROM sections WHERE id=?", (sid,)).fetchone()
                h = row["text_hash"] if row else None
            if h:
                store.put_enrichment(h, rec.get("model") or "packets", data)
                stats["enriched"] += 1
    return stats


# ------------------------------------------------------------------ Anthropic Message Batches
def submit_batch(cfg: Config, store: Store, llm: LLM, limit: int, sources: list[str] | None = None,
                 section_ids=None) -> dict:
    from .llm import ApiBackend

    if not isinstance(llm.backend, ApiBackend):
        raise LLMError("--batch needs the api backend (--backend api with an API key or `ant auth` profile)")
    from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
    from anthropic.types.messages.batch_create_params import Request

    ec = cfg["enrich"]
    rows = store.pending_enrichment(sources or ec["priority"], limit, section_ids)
    if not rows:
        return {"submitted": 0}
    model = llm.model_id("cheap")
    requests, mapping = [], {}
    for i, group in enumerate(_batches(rows, int(ec["batch_size"]))):
        cid = f"g{i:05d}"
        mapping[cid] = {str(r["id"]): r["text_hash"] for r in group}
        params = ApiBackend.request_params(
            SYSTEM, build_prompt(store, group, int(ec["max_chars_per_section"])), model,
            350 * len(group) + 300,
        )
        requests.append(Request(custom_id=cid, params=MessageCreateParamsNonStreaming(**params)))
    batch = llm.backend.client.messages.batches.create(requests=requests)
    store.set_meta(f"enrich_batch:{batch.id}", json.dumps({"model": model, "map": mapping}))
    return {"submitted": len(rows), "requests": len(requests), "batch_id": batch.id}


def collect_batches(store: Store, llm: LLM) -> dict:
    from .llm import ApiBackend

    if not isinstance(llm.backend, ApiBackend):
        raise LLMError("--collect needs the api backend")
    client = llm.backend.client
    stats = {"batches": 0, "ended": 0, "enriched": 0, "errored": 0, "pending": []}
    for row in store.db.execute("SELECT key, value FROM meta WHERE key LIKE 'enrich_batch:%'").fetchall():
        bid = row["key"].split(":", 1)[1]
        info = json.loads(row["value"])
        stats["batches"] += 1
        batch = client.messages.batches.retrieve(bid)
        if batch.processing_status != "ended":
            stats["pending"].append(bid)
            continue
        stats["ended"] += 1
        for res in client.messages.batches.results(bid):
            if res.result.type != "succeeded":
                stats["errored"] += 1
                continue
            msg = res.result.message
            text = "".join(b.text for b in msg.content if b.type == "text")
            store.add_usage("api-batch", info["model"], msg.usage.input_tokens, msg.usage.output_tokens)
            try:
                items = parse_items(text)
            except LLMError:
                stats["errored"] += 1
                continue
            hashes = info["map"].get(res.custom_id, {})
            for sid, data in items.items():
                h = hashes.get(str(sid))
                if h:
                    store.put_enrichment(h, info["model"], data)
                    stats["enriched"] += 1
        with store.lock, store.db:
            store.db.execute("DELETE FROM meta WHERE key=?", (row["key"],))
    return stats
