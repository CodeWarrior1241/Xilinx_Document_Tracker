"""`geller` command line."""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import shlex
import sys

from rich.console import Console
from rich.markup import escape
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn

from . import __version__
from . import ids as idmod
from .config import CONFIG_TEMPLATE, Config
from .output import emit, hits_md
from .search import Filters, Searcher
from .store import Store

err = Console(stderr=True)

SOURCE_NAMES = ["docs", "portal", "pdfs", "answers", "wiki"]
# Sources that read the DocNav catalogue (docs directly; portal and pdfs to skip what it covers).
CATALOG_SOURCES = {"docs", "portal", "pdfs"}


class UserError(RuntimeError):
    pass


# ------------------------------------------------------------------ helpers
def _cfg(args) -> Config:
    root = pathlib.Path(args.home).expanduser() if args.home else None
    cfg = Config.load(root)
    cfg.ensure_dirs()
    return cfg


def _store(cfg: Config) -> Store:
    return Store(cfg.db_path)


def _llm(cfg: Config, store: Store, backend: str | None = None):
    from .llm import LLM

    return LLM(cfg, store, backend)


def _filters(args) -> Filters:
    return Filters(
        sources=list(getattr(args, "source", None) or []),
        doc_id=getattr(args, "doc", None),
        release=getattr(args, "release", None),
        doc_type=getattr(args, "type", None),
        all_versions=bool(getattr(args, "all_versions", False)),
    )


def _fmt(args) -> str:
    return args.format or ("text" if sys.stdout.isatty() else "md")


def _section_ids(path: str) -> set[int]:
    """Section IDs from a file: one per line (`#` comments allowed), as `geller eval --pool-out` writes."""
    out = set()
    for line in pathlib.Path(path).read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            out.add(int(line))
    return out


def _only(raw: str | None) -> set[str] | None:
    if not raw:
        return None
    return {x.strip().upper() for x in raw.split(",") if x.strip()}


def _sources_for(cfg: Config, names: list[str] | None):
    from .sources import all_sources

    srcs = all_sources()
    if names:
        unknown = [n for n in names if n not in srcs]
        if unknown:
            raise UserError(f"unknown source(s): {', '.join(unknown)} (choose from {', '.join(srcs)})")
        return [srcs[n] for n in names]
    return [s for s in srcs.values() if s.enabled(cfg)]


# ------------------------------------------------------------------ commands
def cmd_init(args) -> int:
    cfg = _cfg(args)
    if not cfg.config_path.exists():
        cfg.config_path.write_text(CONFIG_TEMPLATE)
        err.print(f"wrote {cfg.config_path}")
    _store(cfg).close()
    err.print(f"index: {cfg.db_path}")
    err.print("next: [bold]geller sync --plan[/] to see what would be fetched, then [bold]geller sync[/]")
    return 0


def cmd_config(args) -> int:
    cfg = _cfg(args)
    if args.action == "path":
        print(cfg.config_path)
    elif args.action == "init":
        if cfg.config_path.exists() and not args.force:
            raise UserError(f"{cfg.config_path} exists (use --force to overwrite)")
        cfg.config_path.write_text(CONFIG_TEMPLATE)
        print(cfg.config_path)
    else:
        print(json.dumps(cfg.data, indent=2))
    return 0


def cmd_status(args) -> int:
    from .llm import find_claude

    cfg = _cfg(args)
    store = _store(cfg)
    st = store.stats()
    llm = _llm(cfg, store)
    st["home"] = str(cfg.root)
    st["backend"] = llm.backend_name
    st["claude_cli"] = find_claude(cfg["models"].get("cli_path", ""))
    st["logged_in_state"] = cfg.auth_path.exists()
    from . import docnav

    xd = docnav.status(cfg).get("xdocs.xml", {})
    st["docnav_catalog"] = xd
    if _fmt(args) == "json":
        print(json.dumps(st, indent=2))
        return 0
    cat = (f"DocNav catalogue release {xd.get('release_date')}, last checked {xd.get('checked_at')}"
           if xd.get("present") else "no DocNav catalogue yet (`geller catalog update`)")
    from . import docnav_app

    app = docnav_app.status(cfg)
    st["docnav_app"] = app
    if app["exists"]:
        cat += (f"; DocNav app catalogue {app['app_current'] or '—'}"
                + (" (in step)" if app["app_current"] == app["geller_current"] else " (not in step: `geller catalog app`)"))
    lines = [f"**Geller {__version__}** — home `{cfg.root}`, index {st['db_bytes'] / 1e6:.1f} MB, "
             f"model backend `{st['backend']}`, AMD session saved: {'yes' if st['logged_in_state'] else 'no'}",
             f"{cat}", ""]
    lines.append("| source | indexed | not yet fetched | superseded | gone | error | sections | enriched | last full sync |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for name in SOURCE_NAMES:
        it = st["items"].get(name, {})
        lines.append(
            f"| {name} | {it.get('indexed', 0)} | {it.get('pending', 0)} | {it.get('superseded', 0)} | "
            f"{it.get('gone', 0)} | {it.get('error', 0)} | {st['sections'].get(name, 0)} | "
            f"{st['enriched'].get(name, 0)} | {st['last_sync'].get(name, '—')} |"
        )
    if st["usage"]:
        lines += ["", "| backend | model | calls | tokens in | tokens out |", "|---|---|---|---|---|"]
        lines += [f"| {u['backend']} | {u['model']} | {u['calls']} | {u['tokens_in']} | {u['tokens_out']} |"
                  for u in st["usage"]]
    if st["errors"]:
        lines += ["", "Recent errors:"]
        lines += [f"- {e['source']} `{e['key']}` {e['title'] or ''}: {e['error'][:160]}" for e in st["errors"]]
    emit("\n".join(lines), st, _fmt(args))
    return 0


def _catalog_line(name: str, info: dict) -> str:
    rel = f"release {info['release_date']}" if info.get("release_date") else f"modified {info.get('last_modified') or '?'}"
    return f"{name}: {info.get('status', '')} · {rel} · {info.get('entries') or '?'} entries"


def _update_catalog(cfg: Config, http, force: bool = False) -> bool:
    """Refresh the DocNav catalogue before fetching. Returns False if no catalogue is usable."""
    from . import docnav

    try:
        with err.status("[bold]DocNav catalogue[/]: checking for updates…"):
            rep = docnav.update(cfg, http, force=force)
    except Exception as e:  # noqa: BLE001 - fall back to the local or installed catalogue
        if (docnav.catalog_dir(cfg) / "xdocs.xml").exists():
            err.print(f"[yellow]DocNav catalogue update failed ({escape(str(e))}); using the local copy[/]")
            return True
        try:
            res = docnav.reset(cfg)
            err.print(f"[yellow]DocNav catalogue update failed ({escape(str(e))}); loaded the installed catalogue from {res}[/]")
            return True
        except docnav.CatalogError:
            err.print(f"[red]DocNav catalogue unavailable: {escape(str(e))}[/]")
            return False
    for name, info in rep["files"].items():
        err.print(f"[bold]DocNav[/] {_catalog_line(name, info)}")
    d = rep.get("diff")
    if d:
        err.print(f"   catalogue {d['previous_release']} → {d['current_release']}: "
                  f"{d['added']} documents added, {d['revised']} revised, {d['removed']} removed (see `geller catalog diff`)")
    if cfg["docnav"].get("keep_app_in_step", True):
        _sync_app(cfg, http)
    return True


def _app_report(res: dict) -> list[str]:
    lines = []
    if res.get("skipped"):
        return [f"DocNav app: skipped — {res['skipped']}"]
    if res.get("pulled"):
        lines.append(f"DocNav app → Geller: adopted DocNav's newer {', '.join(res['pulled'])}")
    changes = res.get("changes") or []
    if not changes and not res.get("pulled"):
        return [f"DocNav app: in step (catalogue release {res.get('release') or app_release(res)})"]
    if changes:
        verb = "changed" if res.get("applied") else "would change (dry run)"
        lines.append(f"DocNav app {verb} in {res['app_dir']}:")
        lines += [f"   {c['action']:8} {c['file']}: {c['what']}" for c in changes]
        if res.get("backup"):
            lines.append(f"   backup: {res['backup']} (undo with `geller catalog app --restore`)")
    return lines


def app_release(res: dict) -> str:
    from . import docnav_app

    return docnav_app.release(pathlib.Path(res.get("app_dir", "")) / "xdocs.xml") or "?"


def _sync_app(cfg: Config, http, dry_run: bool = False) -> dict | None:
    """Keep the DocNav application's catalogue in step; never fatal to the caller."""
    from . import docnav, docnav_app

    try:
        res = docnav_app.sync(cfg, http, dry_run=dry_run)
    except docnav.CatalogError as e:
        err.print(f"[yellow]DocNav app: {escape(str(e))}[/]")
        return None
    for line in _app_report(res):
        err.print(escape(line))
    return res


def cmd_catalog(args) -> int:
    from . import docnav
    from .http import Http

    cfg = _cfg(args)
    if args.action == "update":
        return 0 if _update_catalog(cfg, Http(cfg), force=args.force) else 2
    if args.action == "app":
        return _cmd_app(cfg, args)
    if args.action == "revert":
        swapped = docnav.revert(cfg)
        err.print(f"reverted {', '.join(swapped)}" if swapped else "nothing to revert (no previous catalogue)")
        return 0
    if args.action == "reset":
        res = docnav.reset(cfg, pathlib.Path(args.from_).expanduser() if args.from_ else None)
        err.print(f"loaded the installed DocNav catalogue from {res}")
        return 0
    if args.action == "diff":
        d = docnav.diff(cfg, limit=args.limit)
        lines = [f"### DocNav catalogue {d['previous_release']} → {d['current_release']}: "
                 f"{d['added']} added, {d['revised']} revised, {d['removed']} removed"]
        lines += [f"+ {i} {v} — {t}" for i, v, t in d["added_docs"]]
        lines += [f"~ {i} {v} — {t}" for i, v, t in d["revised_docs"]]
        lines += [f"- {i} {v} — {t}" for i, v, t in d["removed_docs"]]
        emit("\n".join(lines), d, _fmt(args))
        return 0
    st = docnav.status(cfg)
    lines = ["### DocNav catalogue", "", "| file | present | release | entries | origin | last checked | last updated |",
             "|---|---|---|---|---|---|---|"]
    for name, s in st.items():
        lines.append(f"| {name} | {'yes' if s['present'] else 'no'}{' (+previous)' if s['previous'] else ''} | "
                     f"{s.get('release_date') or s.get('last_modified') or '—'} | {s.get('entries') or '—'} | "
                     f"{s.get('origin') or '—'} | {s.get('checked_at') or '—'} | {s.get('updated_at') or '—'} |")
    if any(s["present"] for s in st.values()):
        recs = docnav.load(cfg)
        pdfs = [r for r in recs if r.download_url.lower().endswith(".pdf")]
        lines += ["", f"{len(pdfs)} PDFs for {len({r.doc_id for r in pdfs if r.doc_id})} document IDs; "
                      f"{sum(1 for r in pdfs if r.latest)} are the latest version of their document."]
    emit("\n".join(lines), st, _fmt(args))
    return 0


def _cmd_app(cfg: Config, args) -> int:
    from . import docnav_app
    from .http import Http

    if args.backups:
        rows = docnav_app.list_backups(cfg)
        lines = ["| backup | created | files | MB |", "|---|---|---|---|"]
        lines += [f"| {b['id']} | {b['created']} | {b['files']} | {b['bytes'] / 1e6:.1f} |" for b in rows]
        emit("\n".join(lines) if rows else "_No DocNav backups yet._", rows, _fmt(args))
        return 0
    if args.restore:
        res = docnav_app.restore(cfg, None if args.restore == "latest" else args.restore)
        err.print(f"restored backup {res['backup']} into {res['app_dir']}: "
                  f"{len(res['restored'])} files put back, {len(res['removed'])} files removed "
                  f"({', '.join(res['restored'] + res['removed'])})")
        return 0
    st = docnav_app.status(cfg)
    err.print(f"DocNav app: {st['app_dir']} · catalogue {st['app_current'] or '—'} · Geller {st['geller_current'] or '—'}"
              f" · {'running' if st['running'] else 'not running'}")
    if st["stale_lock"]:
        err.print(f"[yellow]DocNav left a stale lock: {st['stale_lock']} — new DocNav launches quit silently "
                  "until it is deleted (DocNav is not running, so it is safe to remove)[/]")
    if args.force and not args.dry_run:
        if docnav_app.running():
            raise UserError("DocNav is running; close it first")
        res = docnav_app.push(cfg, Http(cfg), force=True)
        for line in _app_report(res):
            err.print(escape(line))
        return 0
    res = _sync_app(cfg, Http(cfg), dry_run=args.dry_run)
    return 0 if res is not None else 2


def cmd_sync(args) -> int:
    from .http import Http
    from .sources import Context
    from .sync import SyncOptions, apply_plan, make_plan

    cfg = _cfg(args)
    store = _store(cfg)
    http = Http(cfg)
    ctx = Context(cfg=cfg, store=store, http=http,
                  opts={"max_topics": args.max_topics} if args.max_topics else {})
    opts = SyncOptions(plan_only=args.plan, limit=args.limit, only=_only(args.ids), refetch=args.refetch,
                       revalidate=args.revalidate)
    run_id = store.start_run("sync" + (" --plan" if args.plan else ""))
    totals: dict = {}
    sources = _sources_for(cfg, args.source)
    catalog_ok = True
    if {s.name for s in sources} & CATALOG_SOURCES and cfg["docnav"]["update_before_sync"] and not args.no_catalog_update:
        catalog_ok = _update_catalog(cfg, http)
    for src in sources:
        if src.name == "docs" and not catalog_ok:
            totals[src.name] = {"error": "no DocNav catalogue"}
            continue
        with err.status(f"[bold]{src.name}[/]: discovering…"):
            try:
                refs = list(src.discover(ctx, opts.only))
            except Exception as e:  # noqa: BLE001 - one source failing should not stop the others
                err.print(f"[red]{src.name}: discovery failed: {escape(str(e))}[/]")
                totals[src.name] = {"error": str(e)}
                continue
        plan = make_plan(ctx, src, refs, opts)
        todo = len(plan.new) + len(plan.changed) + len(plan.revalidate)
        err.print(
            f"[bold]{src.name}[/]: {len(refs)} discovered · {len(plan.new)} new · {len(plan.changed)} changed · "
            f"{plan.unchanged} unchanged · {len(plan.superseded)} superseded · {len(plan.gone)} gone"
            + (f" · {len(plan.held)} older versions kept until their replacement is indexed" if plan.held else "")
            + (f" · revalidating {len(plan.revalidate)}" if plan.revalidate else "")
            + (f" · {plan.given_up} skipped after repeated failures" if plan.given_up else "")
            + (f" · fetching {min(todo, args.limit)}" if args.limit and not args.plan else "")
        )
        if args.plan:
            if args.verbose:
                for ref in (plan.new + plan.changed)[:50]:
                    tag = "new" if ref in plan.new else "changed"
                    err.print(f"   {tag:8} {ref.doc_id or ''} {ref.title[:90]}  ({ref.version or ref.updated or ''})")
            totals[src.name] = {"discovered": len(refs), "new": len(plan.new), "changed": len(plan.changed),
                                "superseded": len(plan.superseded), "gone": len(plan.gone)}
            continue
        try:
            stats = apply_plan(ctx, src, plan, refs, opts, err)
        except Exception as e:  # noqa: BLE001
            from .browser import BrowserUnavailable

            if isinstance(e, BrowserUnavailable):
                err.print(f"[red]{src.name}: {escape(str(e))}[/]")
                totals[src.name] = {"error": str(e)}
                continue
            raise
        totals[src.name] = stats
        err.print(f"   fetched {stats['fetched']} · {stats['sections']} sections · {stats['errors']} errors"
                  + (f" · {stats['not_modified']} confirmed current" if stats.get("not_modified") else ""))
    store.finish_run(run_id, totals)
    if not args.plan and not args.no_optimize:
        store.optimize()
    return 0


def cmd_enrich(args) -> int:
    from . import enrich

    cfg = _cfg(args)
    store = _store(cfg)
    sections = _section_ids(args.sections) if args.sections else None
    limit = args.limit or (len(sections) if sections else int(cfg["enrich"]["per_run_limit"]))
    sources = args.source or None
    if args.export:
        out = enrich.export_packets(cfg, store, limit, pathlib.Path(args.export), sources, sections)
        err.print(f"wrote {out['packets']} packets ({out['sections']} sections) to {out['path']}")
        return 0
    if args.import_:
        packets = pathlib.Path(args.packets) if args.packets else None
        out = enrich.import_results(store, pathlib.Path(args.import_), packets)
        err.print(f"imported {out['enriched']} section enrichments from {out['lines']} results "
                  f"({out['unparsed']} unparsed)")
        return 0
    if args.dry_run:
        rows = store.pending_enrichment(sources or cfg["enrich"]["priority"], limit, sections)
        err.print(f"{len(rows)} sections would be enriched in this run (limit {limit})")
        return 0
    llm = _llm(cfg, store, args.backend)
    if args.batch:
        out = enrich.submit_batch(cfg, store, llm, limit, sources, sections)
        err.print(f"submitted batch {out.get('batch_id')} with {out.get('submitted', 0)} sections; "
                  "collect later with `geller enrich --collect --backend api`")
        return 0
    if args.collect:
        out = enrich.collect_batches(store, llm)
        err.print(json.dumps(out))
        return 0
    if not llm.available:
        raise UserError(f"no model backend (backend={llm.backend_name}). Use --backend cli|api, or "
                        "--export/--import packets from a Claude Code session.")
    with Progress(TextColumn("[bold]enrich[/]"), BarColumn(), MofNCompleteColumn(), console=err) as prog:
        if sections:
            # An explicit list is the whole job; size the call cap to it (6 sections per call).
            llm.cap = max(llm.cap, -(-len(sections) // int(cfg["enrich"]["batch_size"])) + 10)
        out = enrich.run_direct(cfg, store, llm, limit, sources, args.parallel, prog, sections)
    msg = f"enriched {out['enriched']} of {out['pending_selected']} sections with {llm.model_id('cheap')} via {llm.backend_name}"
    if out["stopped"]:
        msg += f" (stopped: {out['stopped']})"
    err.print(msg)
    return 0


def cmd_update(args) -> int:
    rc = cmd_sync(args)
    if rc or args.no_enrich:
        return rc
    cfg = _cfg(args)
    store = _store(cfg)
    llm = _llm(cfg, store, None)
    if not llm.available:
        err.print("[yellow]no model backend; skipping enrichment (search still works)[/]")
        return 0
    eargs = argparse.Namespace(**{**vars(args), "export": None, "import_": None, "dry_run": False,
                                  "batch": False, "collect": False, "backend": None, "packets": None,
                                  "limit": args.enrich_limit, "parallel": 3})
    return cmd_enrich(eargs)


def cmd_search(args) -> int:
    cfg = _cfg(args)
    store = _store(cfg)
    llm = _llm(cfg, store, args.backend) if (args.expand or args.rerank) else None
    s = Searcher(cfg, store, llm)
    query = " ".join(args.query)
    hits = s.search(query, _filters(args), k=args.k, expand=args.expand, rerank=args.rerank)
    emit(hits_md(hits, f"### geller search: {query}"), [h.as_dict() for h in hits], _fmt(args), args.max_chars)
    return 0 if hits else 1


def cmd_lookup(args) -> int:
    cfg = _cfg(args)
    store = _store(cfg)
    s = Searcher(cfg, store)
    res = s.lookup(args.id, _filters(args), k=args.k)
    if not res["normalized"]:
        raise UserError(f"'{args.id}' does not look like a message ID, check ID, AR/KB number or document ID")
    lines = [f"### geller lookup: {args.id}  ({', '.join(idmod.display(n) for n in res['normalized'])})"]
    for d in res["documents"]:
        flag = "latest" if d["latest"] else d["status"]
        lines.append(f"- **{d['doc_id']}** {d['title']} — {d['release'] or d['version'] or ''} ({flag}, "
                     f"{d['sections']} sections, {d['source']}) {d['url'] or ''}")
    if res["hits"]:
        lines += ["", hits_md(res["hits"])]
    elif not res["documents"]:
        lines.append("_Not in the index. Try `geller search` with the message text, or sync more sources._")
    payload = {**res, "hits": [h.as_dict() for h in res["hits"]]}
    emit("\n".join(lines), payload, _fmt(args), args.max_chars)
    return 0 if (res["hits"] or res["documents"]) else 1


def cmd_explain(args) -> int:
    from .logscan import explain

    cfg = _cfg(args)
    store = _store(cfg)
    s = Searcher(cfg, store)
    sev = {"ERROR", "CRITICAL WARNING"}
    if args.warnings:
        sev.add("WARNING")
    if args.info:
        sev.add("INFO")
    path = pathlib.Path(args.logfile)
    if not path.exists():
        raise UserError(f"{path} not found")
    groups = explain(s, path, sev, args.max, args.per, _filters(args))
    lines = [f"### geller explain: {path.name} — {len(groups)} distinct message IDs ({', '.join(sorted(sev))})"]
    for g in groups:
        lines.append(f"\n#### {g.severity}: [{g.message_id}] ×{g.count} (first at line {g.first_line})")
        lines.append(f"> {g.example}")
        if g.hits:
            lines.append(hits_md(g.hits))
        else:
            lines.append("_No documentation found for this ID._")
    payload = [{"severity": g.severity, "id": g.message_id, "count": g.count, "first_line": g.first_line,
                "example": g.example, "hits": [h.as_dict() for h in g.hits]} for g in groups]
    emit("\n".join(lines), payload, _fmt(args), args.max_chars)
    return 0


def cmd_ask(args) -> int:
    from .ask import ask

    cfg = _cfg(args)
    store = _store(cfg)
    llm = _llm(cfg, store, args.backend)
    if not llm.available:
        raise UserError(f"`ask` needs a model backend (backend={llm.backend_name}); use `geller search` instead")
    question = " ".join(args.question)
    res = ask(Searcher(cfg, store, llm), llm, question, _filters(args), k=args.k, model=args.model)
    lines = [f"### geller ask ({res['model']}): {question}", "", res["answer"], "",
             f"Coverage: **{res['coverage']}**", "", "Sources:"]
    lines += [f"[{s['n']}] {s['path'] or s['doc_id'] or ''} › {s['title']} — {s['url']} (`#{s['section_id']}`)"
              for s in res["sources"]]
    emit("\n".join(lines), res, _fmt(args), args.max_chars)
    return 0


def cmd_eval(args) -> int:
    from . import evaluate as ev

    cfg = _cfg(args)
    store = _store(cfg)
    questions = ev.load_golden(args.golden)
    if args.only_kind:
        questions = [q for q in questions if q.kind in args.only_kind]
    if args.check:
        ev.resolve_all(store, questions)
        emit(ev.check_md(questions), [{"id": q.id, "kind": q.kind, "relevant": len(q.relevant_ids)}
                                      for q in questions], _fmt(args), args.max_chars)
        return 0
    if args.rescore:
        report = ev.rescore(json.loads(pathlib.Path(args.rescore).read_text()), store, questions)
        if args.json_out:
            pathlib.Path(args.json_out).write_text(json.dumps(report, indent=1))
        emit(ev.report_md(report, questions, show_misses=not args.no_misses), report, _fmt(args), args.max_chars)
        return 0
    names = list(ev.CONFIGS) if args.configs == "all" else [c.strip() for c in args.configs.split(",")]
    unknown = [n for n in names if n not in ev.CONFIGS]
    if unknown:
        raise UserError(f"unknown config(s): {', '.join(unknown)} (choose from {', '.join(ev.CONFIGS)}, all)")
    llm = None
    if any(ev.CONFIGS[n]["expand"] or ev.CONFIGS[n]["rerank"] for n in names):
        cfg["models"]["max_calls_per_run"] = max(int(cfg["models"]["max_calls_per_run"]), 3 * len(questions))
        llm = _llm(cfg, store, args.backend)
        if not llm.available:
            raise UserError(f"expand/rerank need a model backend (backend={llm.backend_name})")
    weights = [float(x) for x in args.weights.split(",")] if args.weights else None
    if weights and len(weights) != 5:
        raise UserError("--weights takes five numbers: title,path,ids,keywords,body")
    with Progress(TextColumn("[bold]eval[/] {task.description}"), BarColumn(), MofNCompleteColumn(),
                  console=err) as prog:
        task = prog.add_task("", total=None)
        done = {"n": 0}

        def tick(name: str, _qid: str) -> None:
            done["n"] += 1
            prog.update(task, description=name, completed=done["n"])

        search = {key: val for key, val in (("min_coverage", args.min_coverage),
                                             ("min_section_chars", args.min_section_chars)) if val is not None}
        expansions = json.loads(pathlib.Path(args.expansions_from).read_text()).get("expansions") \
            if args.expansions_from else None
        report = ev.evaluate(cfg, store, questions, names, llm, k=args.k, weights=weights,
                             search=search, progress=tick, expansions=expansions,
                             include_unanswerable=args.include_unanswerable)
    if args.json_out:
        pathlib.Path(args.json_out).write_text(json.dumps(report, indent=1))
    if args.pool_out:
        ids = sorted(ev.pool(report, questions))
        pathlib.Path(args.pool_out).write_text("".join(f"{i}\n" for i in ids))
        err.print(f"wrote {len(ids)} pooled section IDs to {args.pool_out}")
    emit(ev.report_md(report, questions, show_misses=not args.no_misses), report, _fmt(args), args.max_chars)
    return 0


def cmd_show(args) -> int:
    cfg = _cfg(args)
    store = _store(cfg)
    row = store.section(args.section_id)
    if not row:
        raise UserError(f"no section #{args.section_id}")
    ids_ = [row["id"]]
    if args.neighbors:
        sibs = store.item_sections(row["item_id"])
        pos = next(i for i, s in enumerate(sibs) if s["id"] == row["id"])
        ids_ = [s["id"] for s in sibs[max(0, pos - args.neighbors): pos + args.neighbors + 1]]
    parts, payload = [], []
    for sid in ids_:
        r = store.section(sid)
        head = (f"### {r['title']}  `#{sid}`\n{r['doc_id'] or r['source']}"
                f"{' · ' + r['release'] if r['release'] else ''}{' · p.' + str(r['page']) if r['page'] else ''}"
                f" — {r['path']}\n{r['url'] or r['item_url'] or ''}")
        parts.append(f"{head}\n\n{r['body']}")
        payload.append({"section_id": sid, "title": r["title"], "doc_id": r["doc_id"], "path": r["path"],
                        "url": r["url"] or r["item_url"], "release": r["release"], "page": r["page"],
                        "text": r["body"], "keywords": r["keywords"]})
    emit("\n\n---\n\n".join(parts), payload, _fmt(args), args.max_chars)
    return 0


def cmd_doc(args) -> int:
    cfg = _cfg(args)
    store = _store(cfg)
    res = Searcher(cfg, store).lookup(args.doc_id, _filters(args))
    docs = [d for d in res["documents"] if not args.release or d["release"] == args.release]
    if not docs:
        raise UserError(f"{args.doc_id} is not in the index (try `geller sync --source docs --ids {args.doc_id}`)")
    lines = []
    for d in docs:
        lines.append(f"### {d['doc_id']}: {d['title']}\n{d['release'] or d['version'] or ''} · "
                     f"{'latest' if d['latest'] else d['status']} · edition {d['updated']} · {d['url']}")
        if args.toc:
            for s in store.item_sections(d["item_id"]):
                lines.append(f"- `#{s['id']}` {s['title']}" + (f" (p.{s['page']})" if s["page"] else ""))
    emit("\n".join(lines), docs, _fmt(args), args.max_chars)
    return 0


def cmd_login(args) -> int:
    from . import auth

    cfg = _cfg(args)
    if args.import_state:
        p = auth.import_state(cfg, pathlib.Path(args.import_state))
        err.print(f"saved session to {p}")
        return 0
    if args.check:
        ok = auth.check(cfg)
        err.print("signed in" if ok else "not signed in (or the saved session expired)")
        return 0 if ok else 1
    err.print("Opening AMD sign-in… complete the login (and MFA) in the browser window."
              if not args.headless else "Signing in headlessly…")
    p = auth.login(cfg, headless=args.headless, timeout_s=args.timeout)
    err.print(f"[green]signed in[/]; session saved to {p} (mode 0600)")
    return 0


def cmd_logout(args) -> int:
    from . import auth

    cfg = _cfg(args)
    err.print("removed saved session" if auth.logout(cfg) else "no saved session")
    return 0


def cmd_prune(args) -> int:
    cfg = _cfg(args)
    store = _store(cfg)
    statuses = [s for s, on in (("superseded", args.superseded), ("gone", args.gone), ("error", args.errors)) if on]
    if not statuses:
        raise UserError("choose at least one of --superseded, --gone, --errors")
    n = store.prune(statuses)
    store.optimize()
    err.print(f"removed {n} items ({', '.join(statuses)})")
    return 0


def cmd_index(args) -> int:
    cfg = _cfg(args)
    store = _store(cfg)
    if args.reindex_ids:
        rows = store.db.execute("SELECT s.id, s.title, f.body FROM sections s JOIN fts f ON f.rowid=s.id").fetchall()
        with store.lock, store.db:
            for r in rows:
                store.db.execute("DELETE FROM ids WHERE section_id=? AND own=0", (r["id"],))
                for kind, norm in idmod.extract(f"{r['title']}\n{r['body']}"):
                    store.db.execute("INSERT OR IGNORE INTO ids(norm, kind, section_id, own) VALUES(?, ?, ?, 0)",
                                     (norm, kind, r["id"]))
        err.print(f"re-extracted identifiers for {len(rows)} sections")
    store.optimize()
    err.print("index optimized")
    return 0


def cmd_export(args) -> int:
    from .bundle import export

    cfg = _cfg(args)
    out = export(cfg, pathlib.Path(args.path), args.include_auth)
    err.print(f"wrote {out} ({out.stat().st_size / 1e6:.1f} MB)")
    return 0


def cmd_import(args) -> int:
    from .bundle import import_

    cfg = _cfg(args)
    p = import_(cfg, args.src, args.force)
    err.print(f"index restored to {p}")
    return 0


def cmd_skill(args) -> int:
    from . import skill

    if args.action == "show":
        print(skill.skill_text())
        return 0
    target = (pathlib.Path(args.project).expanduser() / ".claude" / "skills") if args.project \
        else pathlib.Path.home() / ".claude" / "skills"
    out = skill.install(target)
    err.print(f"installed {out}")
    err.print("Claude Code loads skills at session start; reload the VS Code window or start a new session.")
    return 0


def cmd_serve(args) -> int:
    from .mcp import Server

    Server(_cfg(args)).serve()
    return 0


def _vivado_call(cfg, name: str, a: dict) -> int:
    from .vivado import tools

    text, is_error = tools.call(cfg, name, a)
    sys.stdout.write(text + "\n")
    return 1 if is_error else 0


def cmd_vivado(args) -> int:
    from .vivado import session as S

    cfg = _cfg(args)
    act, sid = args.action, args.session
    if act == "versions":
        versions = S.installed(cfg)
        for v, exe in versions.items():
            print(f"{v}\t{exe}")
        if not versions:
            err.print(f"no Vivado under {cfg['vivado']['roots']} (set [vivado] roots in {cfg.config_path})")
        return 0 if versions else 1
    if act == "env":
        exe = S.find_vivado(cfg, args.version, args.vivado)
        for k, v in S.env_for(exe).items():
            print(f"export {k}={shlex.quote(v)}")
        return 0
    if act == "start":
        return _vivado_call(cfg, "vivado_start", {"working_dir": args.dir or ".", "session_type": args.type,
                                                  "version": args.version, "vivado_path": args.vivado,
                                                  "gui_mode": args.gui})
    if act in ("run", "source"):
        if not args.arg:
            raise UserError(f"geller vivado {act} needs " + ("Tcl text (or - for stdin)" if act == "run" else "a file"))
        if act == "source":
            path = pathlib.Path(args.arg).expanduser().resolve()
            if not path.is_file():
                raise UserError(f"no such file: {path}")
            command = f"source {{{path}}}"
        else:
            command = sys.stdin.read() if args.arg == "-" else args.arg
        return _vivado_call(cfg, "vivado_execute", {"command": command, "session_id": sid,
                                                    "timeout": args.timeout or cfg["vivado"]["command_timeout"],
                                                    "verbosity": args.verbosity})
    if act == "status":
        return _vivado_call(cfg, "vivado_status", {"session_id": sid, "action": args.arg or "session"})
    if act == "messages":
        return _vivado_call(cfg, "vivado_log_messages", {"session_id": sid, "filter": args.arg})
    if act == "history":
        return _vivado_call(cfg, "vivado_history", {"session_id": sid, "search_query": args.arg})
    if act == "list":
        return _vivado_call(cfg, "vivado_list_sessions", {})
    if act == "stop":
        if args.all:
            return _vivado_call(cfg, "vivado_cleanup", {"operation": "kill_all"})
        target = sid or S.resolve(cfg, None).id
        return _vivado_call(cfg, "vivado_stop", {"session_id": target, "close_vivado": not args.keep_running})
    if act == "cleanup":
        return _vivado_call(cfg, "vivado_cleanup", {"operation": args.arg or "cleanup_stale", "session_id": sid})
    if act == "attach-script":
        s, tcl = S.attach_script(cfg, args.dir or ".")
        err.print(f"session {s.id}: paste this line into the Vivado Tcl console, then use session_id {s.id}:")
        print(tcl)
        return 0
    raise UserError(f"unknown action {act}")


def cmd_ross(args) -> int:
    from . import rossimport as R

    cfg = _cfg(args)
    target = (pathlib.Path(args.project).expanduser() / ".claude" / "skills") if args.project \
        else pathlib.Path.home() / ".claude" / "skills"
    try:
        if args.action == "import":
            sel = None
            if args.families or args.skills or args.exclude:
                sel = {"families": args.families.split(",") if args.families else [],
                       "skills": args.skills.split(",") if args.skills else [],
                       "exclude": args.exclude.split(",") if args.exclude else []}
            report = R.fetch_and_import(args.tag, args.from_, selection=sel, tmp_root=cfg.root / "tmp")
            print(R.report_md(report))
            err.print("next: review `git diff --stat src/geller/ross`, run pytest, then `geller ross install`")
            return 0
        if args.action == "install":
            out = R.install(target, args.families.split(",") if args.families else None, args.force)
            err.print(f"installed {len(out['installed'])} Ross {out['tag']} skills into {out['target']}"
                      + (f"; removed {', '.join(out['removed'])}" if out["removed"] else ""))
            if out["skipped"]:
                err.print(f"[yellow]skipped (already there, not installed by Geller; --force to replace): "
                          f"{', '.join(out['skipped'])}[/]")
            project = pathlib.Path(args.project).expanduser().resolve() if args.project else None
            if args.mcp:
                err.print(R.register_mcp(project))
                if project is not None:
                    note = R.git_exclude(project)
                    if note:
                        err.print(note)
                err.print("Reload the VS Code window (or start a new Claude Code session) to load them.")
            else:
                scope = "local" if project else "user"
                err.print(f"These skills need Geller's MCP server: add --mcp, or run "
                          f"claude mcp add --scope {scope} geller -- geller serve"
                          + (" from that project directory" if project else ""))
            return 0
        st = R.status(target, check_upstream=not args.offline)
        for k, v in st.items():
            print(f"{k}: {v}")
        return 0
    except R.RossError as e:
        raise UserError(str(e)) from e


# ------------------------------------------------------------------ parser
def _add_output(p, max_chars: int = 0) -> None:
    p.add_argument("--format", choices=["text", "md", "json"], help="output format (default: text on a TTY, else md)")
    p.add_argument("--max-chars", type=int, default=max_chars, help="truncate output to this many characters")


def _add_filters(p) -> None:
    p.add_argument("--source", action="append", choices=SOURCE_NAMES,
                   help="restrict to a source (repeatable)")
    p.add_argument("--doc", help="restrict to one document ID, e.g. UG901")
    p.add_argument("--release", help="search a specific release, e.g. 2025.2")
    p.add_argument("--type", help='restrict to a document type, e.g. "Product Guide"')
    p.add_argument("--all-versions", action="store_true", help="include superseded documents")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="geller",
        description="Mirror and search AMD/Xilinx adaptive-computing documentation, Answer Records and wiki.",
    )
    ap.add_argument("-V", "--version", action="version", version=f"geller {__version__}")
    ap.add_argument("--home", default=os.environ.get("GELLER_HOME"), help="data directory (default ~/.local/share/geller)")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    p = sub.add_parser("init", help="create the data directory and a config template")
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("config", help="show the effective configuration")
    p.add_argument("action", nargs="?", choices=["show", "path", "init"], default="show")
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_config)

    p = sub.add_parser("status", help="index contents, last syncs, model usage, recent errors")
    _add_output(p)
    p.set_defaults(fn=cmd_status)

    def sync_args(p):
        p.add_argument("--source", action="append", choices=SOURCE_NAMES,
                       help="sync only this source (repeatable; default: all enabled)")
        p.add_argument("--plan", action="store_true",
                       help="show what would change; fetch no documents (the DocNav catalogue is still refreshed)")
        p.add_argument("--limit", type=int, help="fetch at most N new/changed items per source")
        p.add_argument("--ids", help="only these documents, comma-separated (UG901,PG313 or AR slugs/numbers)")
        p.add_argument("--refetch", action="store_true", help="re-fetch even unchanged items")
        p.add_argument("--revalidate", action="store_true",
                       help="re-check unchanged DocNav PDFs by ETag (cheap conditional requests)")
        p.add_argument("--no-catalog-update", action="store_true",
                       help="use the local DocNav catalogue as is (offline / reproducible runs)")
        p.add_argument("--no-optimize", action="store_true", help=argparse.SUPPRESS)
        p.add_argument("--max-topics", type=int, help=argparse.SUPPRESS)

    p = sub.add_parser("catalog", help="manage the DocNav catalogue (update, status, diff, revert, reset, app)")
    p.add_argument("action", nargs="?", choices=["update", "status", "diff", "revert", "reset", "app"], default="status",
                   help="app: keep the DocNav application's own catalogue in step with Geller's")
    p.add_argument("--force", action="store_true",
                   help="update: download even if the server says unchanged; app: copy into DocNav even if not newer")
    p.add_argument("--dry-run", action="store_true", help="app: list every change, write nothing")
    p.add_argument("--restore", nargs="?", const="latest", metavar="BACKUP",
                   help="app: put DocNav's files back from the latest (or named) backup")
    p.add_argument("--backups", action="store_true", help="app: list backups of DocNav's files")
    p.add_argument("--from", dest="from_", metavar="DIR", help="reset: DocNav installation to load the catalogue from")
    p.add_argument("--limit", type=int, default=50, help="diff: documents to list")
    _add_output(p)
    p.set_defaults(fn=cmd_catalog)

    p = sub.add_parser("sync", help="update the DocNav catalogue, then fetch new or changed documents")
    sync_args(p)
    p.set_defaults(fn=cmd_sync)

    p = sub.add_parser("update", help="sync, then enrich new sections within the per-run budget")
    sync_args(p)
    p.add_argument("--no-enrich", action="store_true")
    p.add_argument("--enrich-limit", type=int)
    p.set_defaults(fn=cmd_update)

    p = sub.add_parser("enrich", help="have Haiku write search keywords for sections (incremental)")
    p.add_argument("--limit", type=int, help="sections this run (default enrich.per_run_limit)")
    p.add_argument("--source", action="append", choices=SOURCE_NAMES)
    p.add_argument("--backend", choices=["auto", "cli", "api", "none"])
    p.add_argument("--parallel", type=int, default=3, help="concurrent model calls")
    p.add_argument("--dry-run", action="store_true", help="count pending sections only")
    p.add_argument("--sections", metavar="FILE",
                   help="enrich only these section IDs (one per line, e.g. from `geller eval --pool-out`)")
    p.add_argument("--export", metavar="FILE", help="write work packets (JSONL) for a Claude Code session")
    p.add_argument("--import", dest="import_", metavar="FILE", help="read packet results (JSONL)")
    p.add_argument("--packets", metavar="FILE", help="the packets file the results belong to")
    p.add_argument("--batch", action="store_true", help="submit an Anthropic Message Batch (api backend)")
    p.add_argument("--collect", action="store_true", help="collect finished Message Batches")
    p.set_defaults(fn=cmd_enrich)

    p = sub.add_parser("search", help="ranked sections for a question or error text")
    p.add_argument("query", nargs="+")
    p.add_argument("-k", type=int, help="results (default search.k)")
    p.add_argument("--expand", action="store_true", help="Haiku rewrites the query into extra keyword queries")
    p.add_argument("--rerank", action="store_true", help="Haiku reorders the top 20")
    p.add_argument("--backend", choices=["auto", "cli", "api"])
    _add_filters(p)
    _add_output(p)
    p.set_defaults(fn=cmd_search)

    p = sub.add_parser("lookup", help="exact lookup: message ID, check ID, AR/KB number, document ID")
    p.add_argument("id")
    p.add_argument("-k", type=int, default=8)
    _add_filters(p)
    _add_output(p)
    p.set_defaults(fn=cmd_lookup)

    p = sub.add_parser("explain", help="triage a Vivado/Vitis log: group by message ID and look each up")
    p.add_argument("logfile")
    p.add_argument("--warnings", action="store_true", help="include WARNING lines")
    p.add_argument("--info", action="store_true", help="include INFO lines")
    p.add_argument("--max", type=int, default=15, help="message IDs to report")
    p.add_argument("--per", type=int, default=3, help="documentation hits per message ID")
    _add_filters(p)
    _add_output(p)
    p.set_defaults(fn=cmd_explain)

    p = sub.add_parser("ask", help="cited answer written by Haiku (or --model strong) from retrieved sections")
    p.add_argument("question", nargs="+")
    p.add_argument("--model", default="cheap", help="cheap (Haiku), strong (Sonnet), or a model ID")
    p.add_argument("-k", type=int, default=8)
    p.add_argument("--backend", choices=["auto", "cli", "api"])
    _add_filters(p)
    _add_output(p)
    p.set_defaults(fn=cmd_ask)

    p = sub.add_parser("eval", help="retrieval quality (hit@k, MRR) against a golden question set")
    p.add_argument("golden", help="golden set (TOML, see geller/evaluate.py)")
    p.add_argument("--configs", default="bm25,ids,enrich",
                   help="comma-separated: bm25, ids, enrich, expand, rerank, or all (expand/rerank call Haiku)")
    p.add_argument("--check", action="store_true", help="only count each question's relevant sections")
    p.add_argument("--only-kind", action="append", help="evaluate one kind of question (repeatable)")
    p.add_argument("-k", type=int, default=10)
    p.add_argument("--weights", help="override search.weights: title,path,ids,keywords,body")
    p.add_argument("--min-coverage", type=float, help="override search.min_coverage")
    p.add_argument("--min-section-chars", type=int, help="override search.min_section_chars")
    p.add_argument("--json-out", help="also write the full report (per-question ranks) to this file")
    p.add_argument("--pool-out", help="write the pooled section IDs (relevant + retrieved) for `enrich --sections`")
    p.add_argument("--include-unanswerable", action="store_true",
                   help="also search questions with no known relevant section (for pooled judgment)")
    p.add_argument("--rescore", metavar="REPORT",
                   help="re-score a saved --json-out report against the current golden set (no searches)")
    p.add_argument("--expansions-from", metavar="REPORT",
                   help="reuse the query expansions saved in an earlier --json-out report")
    p.add_argument("--no-misses", action="store_true", help="omit the list of misses")
    p.add_argument("--backend", choices=["auto", "cli", "api"])
    _add_output(p)
    p.set_defaults(fn=cmd_eval)

    p = sub.add_parser("show", help="full text of a section (#id from search results)")
    p.add_argument("section_id", type=lambda s: int(s.lstrip("#")))
    p.add_argument("--neighbors", type=int, default=0, help="also show N sections before and after")
    _add_output(p)
    p.set_defaults(fn=cmd_show)

    p = sub.add_parser("doc", help="document metadata (and --toc)")
    p.add_argument("doc_id")
    p.add_argument("--toc", action="store_true")
    p.add_argument("--release")
    _add_output(p)
    p.set_defaults(fn=cmd_doc)

    p = sub.add_parser("login", help="sign in to the AMD support site and save the session")
    p.add_argument("--headless", action="store_true", help="fill the form from GELLER_AMD_USER/GELLER_AMD_PASSWORD")
    p.add_argument("--timeout", type=int, default=300)
    p.add_argument("--check", action="store_true", help="verify the saved session")
    p.add_argument("--import-state", metavar="FILE", help="use a storage-state file saved on another machine")
    p.set_defaults(fn=cmd_login)

    p = sub.add_parser("logout", help="delete the saved session")
    p.set_defaults(fn=cmd_logout)

    p = sub.add_parser("prune", help="delete superseded, gone or failed items")
    p.add_argument("--superseded", action="store_true")
    p.add_argument("--gone", action="store_true")
    p.add_argument("--errors", action="store_true")
    p.set_defaults(fn=cmd_prune)

    p = sub.add_parser("index", help="maintenance: optimize FTS, re-extract identifiers")
    p.add_argument("--reindex-ids", action="store_true")
    p.set_defaults(fn=cmd_index)

    p = sub.add_parser("export", help="write the index to a .tar.gz")
    p.add_argument("path")
    p.add_argument("--include-auth", action="store_true", help="also include the saved AMD session")
    p.set_defaults(fn=cmd_export)

    p = sub.add_parser("import", help="restore an index from a .tar.gz path or URL")
    p.add_argument("src")
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_import)

    p = sub.add_parser("skill", help="install the Claude Code skill")
    p.add_argument("action", choices=["install", "show"])
    p.add_argument("--project", metavar="DIR", help="install into DIR/.claude/skills instead of ~/.claude/skills")
    p.set_defaults(fn=cmd_skill)

    p = sub.add_parser("serve", help="MCP server over stdio: Vivado tools (Ross-compatible) and lookups")
    p.set_defaults(fn=cmd_serve)

    p = sub.add_parser("vivado", help="drive Vivado: start a session, run Tcl, messages, status, stop")
    vsub = p.add_subparsers(dest="action", required=True, metavar="ACTION")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--session", "-s", help="session ID (default: the only live session)")
    common.add_argument("--dir", help="working directory (default: current)")
    common.add_argument("--version", help="Vivado version, e.g. 2025.2")
    common.add_argument("--vivado", help="Vivado executable")
    common.add_argument("--timeout", type=float, help="seconds before returning 'still running'")
    common.add_argument("--verbosity", default="normal", choices=["minimal", "normal", "full"])
    common.add_argument("--type", default="general", choices=["general", "ipi"], help="session type")
    common.add_argument("--gui", action="store_true", help="open the GUI (experimental)")
    common.add_argument("--all", action="store_true", help="every session Geller started")
    common.add_argument("--keep-running", action="store_true", help="detach, leave Vivado running")
    for name, arg_help, h in (
        ("start", None, "start a Vivado session (Tcl mode) in --dir"),
        ("run", "Tcl to run (- reads stdin)", "run Tcl in a session"),
        ("source", "Tcl file", "source a Tcl file in a session"),
        ("status", "session | runs | health", "session state, or run progress"),
        ("messages", "errors | warnings | critical | info | all", "messages in the session log"),
        ("history", "search text", "commands run in a session"),
        ("list", None, "live sessions"),
        ("stop", None, "exit a session's Vivado (--all: every session; --keep-running: detach)"),
        ("cleanup", "stats | health | cleanup_stale | recover | kill_orphans | kill_all", "session housekeeping"),
        ("env", None, "print XILINX_VIVADO, VIVADO_PATH and PATH exports for scripts"),
        ("versions", None, "installed Vivado versions"),
        ("attach-script", None, "Tcl line that attaches an open Vivado GUI as a session"),
    ):
        vp = vsub.add_parser(name, parents=[common], help=h)
        if arg_help:
            vp.add_argument("arg", nargs="?" if name in ("status", "messages", "history", "cleanup") else None,
                            help=arg_help)
        else:
            vp.set_defaults(arg=None)
    p.set_defaults(fn=cmd_vivado)

    p = sub.add_parser("ross", help="AMD Ross skills: import a release (maintainers), install, status")
    p.add_argument("action", choices=["status", "install", "import"])
    p.add_argument("--tag", help="import: Ross release tag (default: latest)")
    p.add_argument("--from", dest="from_", metavar="DIR", help="import: an existing Ross checkout")
    p.add_argument("--families", help="comma list, e.g. vivado,hls (import: selection; install: subset)")
    p.add_argument("--skills", help="import: extra skills by name, comma list")
    p.add_argument("--exclude", help="import: skills to leave out, comma list")
    p.add_argument("--project", metavar="DIR", help="install into DIR/.claude/skills instead of ~/.claude/skills")
    p.add_argument("--force", action="store_true", help="install: replace skill folders Geller did not install")
    p.add_argument("--mcp", action="store_true",
                   help="install: also register `geller serve` with Claude Code (local scope with --project, "
                        "else user scope) and, in a git repository, add /.claude/skills/ to .git/info/exclude")
    p.add_argument("--offline", action="store_true", help="status: do not query GitHub for the latest tag")
    p.set_defaults(fn=cmd_ross)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.fn(args) or 0)
    except UserError as e:
        err.print(f"[red]geller: {escape(str(e))}[/]")
        return 2
    except KeyboardInterrupt:
        err.print("[yellow]interrupted; progress so far is saved[/]")
        return 130
    except Exception as e:  # noqa: BLE001
        from .auth import AuthError
        from .browser import BrowserUnavailable
        from .docnav import CatalogError
        from .llm import LLMError
        from .vivado.session import VivadoError

        known = (AuthError, BrowserUnavailable, CatalogError, LLMError, VivadoError, FileExistsError,
                 FileNotFoundError)
        if isinstance(e, known):
            err.print(f"[red]geller: {escape(str(e))}[/]")
            return 2
        if args.verbose:
            raise
        err.print(f"[red]geller: {type(e).__name__}: {escape(str(e))}[/] (run with -v for a traceback)")
        return 1


if __name__ == "__main__":
    sys.exit(main())
