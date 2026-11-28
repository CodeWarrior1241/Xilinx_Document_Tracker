"""Vivado tools with the names and parameters of AMD Ross's Vivado MCP server.

The Ross skills Geller ships (src/geller/ross/) call `vivado_start`, `vivado_execute`,
`vivado_status`, ... and `vivado_doc_search`. Geller provides the same tools, backed by its own
sessions (session.py) and its documentation index, so the skill text works unchanged. Parameters
Geller cannot honour (webserver ports, keys, LSF/SSH) are accepted and ignored, or refused with a
clear message. Each handler returns (markdown text, is_error).
"""

from __future__ import annotations

import os
import pathlib
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass

from ..config import Config
from ..logscan import Group
from . import session as S

Handler = Callable[[Config, dict], tuple[str, bool]]


@dataclass
class Tool:
    name: str
    description: str
    schema: dict
    handler: Handler
    read_only: bool = False


def _obj(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required or [], "additionalProperties": True}


STR = {"type": "string"}
BOOL = {"type": "boolean"}
INT = {"type": "integer"}
NUM = {"type": "number"}


def _d(t: dict, desc: str, **kw) -> dict:
    return {**t, "description": desc, **kw}


# ------------------------------------------------------------------ formatting
def _clip(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    head = limit // 4
    return text[:head].rstrip() + "\n… [middle omitted] …\n" + text[-(limit - head):].lstrip(), True


def _messages_md(groups: list[Group], per_severity: int | None = 15) -> list[str]:
    if not groups:
        return []
    counts: dict[str, int] = {}
    for g in groups:
        counts[g.severity] = counts.get(g.severity, 0) + g.count
    lines = ["Messages: " + ", ".join(f"{n} {sev}" for sev, n in counts.items())]
    shown: dict[str, int] = {}
    for g in groups:
        shown[g.severity] = shown.get(g.severity, 0) + 1
        if per_severity and shown[g.severity] > per_severity:
            continue
        times = f" ×{g.count}" if g.count > 1 else ""
        lines.append(f"- {g.severity} [{g.message_id}]{times} {g.example[:220]}")
    lines.append("(`geller lookup \"<ID>\"` or vivado_doc_search explains a message ID)")
    return lines


def format_exec(cfg: Config, r: S.ExecResult, verbosity: str = "normal", capture_log: bool = True) -> tuple[str, bool]:
    if r.state == "running":
        return f"**Session {r.session} · command #{r.id} · still running**\n{r.note}", False
    if r.state == "error":
        return f"**Session {r.session} · command #{r.id} · failed**\n{r.note}", True
    status = "ok" if r.rc == 0 else f"rc {r.rc} (Tcl error)"
    lines = [f"**Session {r.session} · command #{r.id} · {status} · {r.ms / 1000:.1f} s**"]
    if r.note:
        lines.append(r.note)
    if r.result.strip():
        res, _ = _clip(r.result.rstrip(), 4000)
        lines += ["Result:", "```", res, "```"] if "\n" in res else [f"Result: `{res}`"]
    lines += _messages_md(r.messages)
    v = (verbosity or "normal").lower()
    limit = {"minimal": 0, "quiet": 0, "brief": 0, "full": 5, "verbose": 5}.get(v, 1) * int(cfg["vivado"]["max_output_chars"])
    if capture_log and r.output.strip() and limit:
        out, clipped = _clip(r.output.strip(), limit)
        lines += ["Output:", "```text", out, "```"]
        if clipped or r.output_file:
            lines.append(f"Full output: {r.output_file or '(not saved)'}")
    return "\n".join(lines), r.rc != 0


def _session_md(s: S.Session) -> str:
    alive = s.alive()
    env = S.env_for(pathlib.Path(s.vivado)) if s.vivado else {}
    rows = [
        f"- session_id: `{s.id}` ({s.mode}, {s.state}{'' if alive else ', not running'})",
        f"- session_type: {s.session_type} · deployment_type: local · is_gui_mode: {s.mode == 'attached'}",
        f"- vivado_version: {s.version or '?'} · pid {s.pid} · uptime_seconds: {s.uptime()}",
        f"- working_dir: {s.working_dir}",
    ]
    if s.project_dir:
        rows.append(f"- project_dir: {s.project_dir}")
    if s.vivado:
        rows.append(f"- vivado_path: {s.vivado} (XILINX_VIVADO={env.get('XILINX_VIVADO', '')})")
    if s.log:
        rows.append(f"- log: {s.log}")
    rows.append(f"- hostname: {socket.gethostname()} · proxy_addr: 127.0.0.1:{s.port}")
    return "\n".join(rows)


# ------------------------------------------------------------------ handlers
def h_start(cfg: Config, a: dict) -> tuple[str, bool]:
    env = dict(a.get("env") or {})
    gui = bool(a.get("gui_mode"))
    if gui and a.get("display"):
        env["DISPLAY"] = a["display"]
    if gui and not (env.get("DISPLAY") or os.environ.get("DISPLAY")):
        return "gui_mode needs a display (DISPLAY is not set); start in Tcl mode instead", True
    s = S.start(cfg, a["working_dir"], a.get("session_type") or "general", a.get("version"),
                a.get("vivado_path"), env, gui=gui)
    note = ("\nGUI mode is experimental in Geller: if commands do not answer, stop it and use Tcl mode "
            "or `geller vivado attach-script` in a Vivado you started yourself.") if gui else ""
    return f"**Started Vivado session `{s.id}`**\n{_session_md(s)}{note}", False


def h_stop(cfg: Config, a: dict) -> tuple[str, bool]:
    s = S.load(cfg, a["session_id"])
    return S.stop(cfg, s, close_vivado=a.get("close_vivado", True) is not False), False


def h_connect(cfg: Config, a: dict) -> tuple[str, bool]:
    sid = a.get("session_id")
    if not sid:
        return ("Geller connects to its own sessions by session_id; it does not use Vivado's webserver. "
                "For a Vivado you opened yourself, run `geller vivado attach-script` and paste the printed "
                "line into that Vivado's Tcl console; the session then appears in vivado_list_sessions."), True
    s = S.load(cfg, sid)
    if not s.alive() and s.mode == "launched":
        return f"session {sid} is not running", True
    try:
        S.request(s, "PING", 0, timeout=5)
    except (OSError, S.VivadoError) as e:
        return f"session {sid} does not answer: {e}", True
    if s.state != "live":
        s.state = "live"
        s.save()
    return f"**Connected to `{s.id}`**\n{_session_md(s)}", False


def h_list(cfg: Config, a: dict) -> tuple[str, bool]:
    live = S.live_sessions(cfg)
    pending = [s for s in S.all_sessions(cfg) if s.mode == "attached" and s.state == "live" and not s.port]
    if not live and not pending:
        versions = S.installed(cfg)
        return ("No Vivado sessions. Start one with vivado_start (working_dir, session_type). "
                f"Installed Vivado versions: {', '.join(versions) or 'none found'}."), False
    parts = [f"**{len(live)} session(s)**"] + [_session_md(s) for s in live]
    for s in pending:
        parts.append(f"- `{s.id}`: attach script not run yet in Vivado (`geller vivado attach-script` output)")
    return "\n\n".join(parts), False


def h_cleanup(cfg: Config, a: dict) -> tuple[str, bool]:
    import json

    out = S.cleanup(cfg, a["operation"], a.get("session_id"))
    return "```json\n" + json.dumps(out, indent=1, default=str) + "\n```", False


def h_execute(cfg: Config, a: dict) -> tuple[str, bool]:
    s = S.resolve(cfg, a.get("session_id"))
    wait = a.get("timeout") or cfg["vivado"]["mcp_wait"]
    r = S.execute(cfg, s, a["command"], timeout=float(wait), echo=a.get("echo", True) is not False)
    return format_exec(cfg, r, a.get("verbosity") or "normal", a.get("capture_log", True) is not False)


def _runs_md(rows: list[dict]) -> str:
    if not rows:
        return "No runs (no project open, or a project-less flow)."
    lines = ["| run | status | progress | needs refresh | log |", "|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['name']} | {r['status']} | {r.get('progress', '')} | {r.get('needs_refresh', '')} | {r.get('log', '')} |")
    return "\n".join(lines)


def h_status(cfg: Config, a: dict) -> tuple[str, bool]:
    s = S.resolve(cfg, a.get("session_id"))
    action = a.get("action") or "session"
    pending = S.poll_pending(cfg, s)
    parts = []
    if pending is not None:
        if pending.state == "done":
            text, _ = format_exec(cfg, pending)
            parts.append("A command that was still running has finished:\n" + text)
        else:
            parts.append(f"Busy: {pending.note}")
    if action == "session":
        parts.insert(0, _session_md(s))
    elif action == "health":
        t0 = time.time()
        try:
            S.request(s, "PING", 0, timeout=2)
            parts.insert(0, f"healthy: alive, answered in {(time.time() - t0) * 1000:.0f} ms")
        except (OSError, S.VivadoError) as e:
            parts.insert(0, f"alive={s.alive()}, not answering ({e}); busy={pending is not None}")
    elif action == "runs":
        parts.append(_runs_md(S.runs(cfg, s)))
    elif action in ("reset_run", "cancel_and_relaunch"):
        run = a.get("run_name")
        if not run:
            return "run_name is required", True
        cmd = f"reset_runs {run}"
        if action == "cancel_and_relaunch":
            cmd += f"; launch_runs {run} -jobs {int(a.get('jobs') or 4)}"
        text, err = format_exec(cfg, S.execute(cfg, s, cmd, timeout=120))
        parts.append(text)
        return "\n\n".join(parts), err
    else:
        return f"unknown action {action!r} (session, runs, health, reset_run, cancel_and_relaunch)", True
    return "\n\n".join(parts), False


_FILTERS = {"errors": {"ERROR"}, "warnings": {"WARNING"}, "critical": {"CRITICAL WARNING"}, "info": {"INFO"},
            "all": set(S.SEVERITIES)}


def h_messages(cfg: Config, a: dict) -> tuple[str, bool]:
    s = S.resolve(cfg, a.get("session_id"))
    f = (a.get("filter") or "").lower()
    sev = _FILTERS.get(f, {"ERROR", "CRITICAL WARNING", "WARNING"})
    groups = S.messages(s, sev)
    if not groups:
        return f"No {'/'.join(sorted(sev))} messages in {s.log or 'the session log (unknown for this session)'}.", False
    per = a.get("max_messages")
    lines = [f"**{s.id}: {s.log}**"] + _messages_md(groups, int(per) if per else None)
    return "\n".join(lines), False


def h_history(cfg: Config, a: dict) -> tuple[str, bool]:
    sid = a.get("session_id") or S.resolve(cfg, None).id
    rows = S.history(cfg, sid, a.get("search_query"), int(a.get("limit") or 50), a.get("since_id"))
    if not rows:
        return "No matching commands.", False
    lines = []
    for e in rows:
        when = time.strftime("%H:%M:%S", time.localtime(e.get("ts", 0)))
        state = e.get("state")
        rc = f"rc {e.get('rc')}" if state == "done" else state
        lines.append(f"- `{e['session']}` #{e.get('id')} {when} {rc} {e.get('ms', 0) / 1000:.1f} s: "
                     f"`{e.get('command', '')[:200]}`")
    return "\n".join(lines), False


def h_doc_search(cfg: Config, a: dict) -> tuple[str, bool]:
    from ..output import hits_md
    from ..search import Searcher
    from ..store import Store

    store = Store(cfg.db_path)
    try:
        k = max(1, min(int(a.get("top_k") or 8), 25))
        hits = Searcher(cfg, store).search(a["query"], k=k)
        md = hits_md(hits, f"### Geller documentation search: {a['query']}")
    finally:
        store.close()
    text, _ = _clip(md, 14000)
    return text + "\n\n(Geller index: AMD documents, Answer Records, wiki. `#id` → `geller show <id>` for full text.)", False


def h_lookup(cfg: Config, a: dict) -> tuple[str, bool]:
    from ..output import hits_md
    from ..search import Searcher
    from ..store import Store

    store = Store(cfg.db_path)
    try:
        res = Searcher(cfg, store).lookup(a["id"], k=int(a.get("k") or 6))
    finally:
        store.close()
    if not res["normalized"]:
        return f"'{a['id']}' is not a message ID, check ID, AR/KB number or document ID", True
    docs = [f"- **{d['doc_id']}** {d['title']} ({d['release'] or ''}) {d['url'] or ''}" for d in res["documents"]]
    return "\n".join([f"### geller lookup: {a['id']}"] + docs + ["", hits_md(res["hits"])]), False


def h_explain_log(cfg: Config, a: dict) -> tuple[str, bool]:
    from ..logscan import explain
    from ..search import Searcher
    from ..store import Store

    p = pathlib.Path(a["path"]).expanduser()
    if not p.is_file():
        return f"no such file: {p}", True
    sev = {"ERROR", "CRITICAL WARNING"} | ({"WARNING"} if a.get("warnings") else set())
    store = Store(cfg.db_path)
    try:
        groups = explain(Searcher(cfg, store), p, sev, int(a.get("max_groups") or 12), 2)
    finally:
        store.close()
    lines = [f"### {p}"]
    for g in groups:
        lines.append(f"- **{g.severity} [{g.message_id}]** ×{g.count} (line {g.first_line}): {g.example[:200]}")
        for h in g.hits:
            lines.append(f"  - {h.title} — {h.doc_id or h.source} {h.url or ''}")
    return "\n".join(lines if groups else lines + ["No messages of those severities."]), False


# ------------------------------------------------------------------ registry
SID = _d(STR, "Session ID from vivado_start / vivado_list_sessions (optional when one session is live)")

TOOLS: list[Tool] = [
    Tool("vivado_start", "Launch a new Vivado session (Tcl mode) in working_dir. Returns the session_id used by the "
         "other vivado_* tools. Vivado stays open between commands until vivado_stop.",
         _obj({"working_dir": _d(STR, "Existing, writable directory Vivado runs in"),
               "session_type": _d(STR, "`general` or `ipi` (block design work)", enum=["general", "ipi"]),
               "gui_mode": _d(BOOL, "Open the Vivado GUI (experimental in Geller; needs a display)"),
               "display_mode": _d(STR, "Accepted for compatibility; Geller uses DISPLAY or `display`"),
               "display": _d(STR, "X11 display for gui_mode, e.g. :0"),
               "vivado_path": _d(STR, "Vivado executable; default: configured or newest installed"),
               "version": _d(STR, "Vivado version to use, e.g. 2025.2 (Geller extension)"),
               "env": {"type": "object", "description": "Extra environment variables for Vivado"},
               "port": _d(NUM, "Ignored (Geller picks a free localhost port)"),
               "external": _d(BOOL, "Ignored (Geller listens on localhost only)"),
               "key": _d(STR, "Ignored (Geller uses its own per-session token)"),
               "link_todos": _d(BOOL, "Ignored")}, ["working_dir"]), h_start),
    Tool("vivado_stop", "Stop a Vivado session (exits Vivado), or detach with close_vivado=false.",
         _obj({"session_id": _d(STR, "Session to stop"), "close_vivado": _d(BOOL, "Exit Vivado (default true)")},
              ["session_id"]), h_stop),
    Tool("vivado_connect", "Reconnect to a Geller session by session_id (for example after a detach, or one "
         "attached with `geller vivado attach-script`). Vivado's webserver URLs are not used by Geller.",
         _obj({"session_id": _d(STR, "Session to reconnect"), "webserver_url": _d(STR, "Not supported by Geller"),
               "proxy_addr": _d(STR, "Ignored"), "pid": _d(INT, "Ignored"), "working_dir": _d(STR, "Ignored")}),
         h_connect),
    Tool("vivado_list_sessions", "List active Vivado sessions: session_id, type, version, pid, uptime, working and "
         "project directories, Vivado path.", _obj({}), h_list, read_only=True),
    Tool("vivado_cleanup", "Session housekeeping: stats, health, cleanup_stale, recover, kill_orphans, kill_all "
         "(only Vivado processes Geller started).",
         _obj({"operation": _d(STR, "stats | health | cleanup_stale | recover | kill_orphans | kill_all"),
               "session_id": SID, "job_ids": {"type": "array", "description": "Not supported (LSF)"}},
              ["operation"]), h_cleanup),
    Tool("vivado_execute", "Execute Tcl command(s) in a Vivado session (batch with semicolons). Returns the Tcl "
         "result, the ERROR/CRITICAL WARNING/WARNING messages the command produced, and its log output. "
         "Commands longer than the wait limit keep running; poll vivado_status for the result.",
         _obj({"command": _d(STR, "Tcl command(s)"), "session_id": SID,
               "mode": _d(STR, "Ignored (one transport)"), "capture_log": _d(BOOL, "Return log output (default true)"),
               "echo": _d(BOOL, "Echo the command into the Vivado log/console (default true)"),
               "verbosity": _d(STR, "minimal | normal (default) | full: how much log output to return"),
               "timeout": _d(NUM, "Seconds to wait before returning 'still running' (Geller extension)")},
              ["command"]), h_execute),
    Tool("vivado_status", "Session health and run progress: action session (default), runs, health, reset_run, "
         "cancel_and_relaunch. Also returns the result of a command that was still running.",
         _obj({"session_id": SID, "action": _d(STR, "session | runs | health | reset_run | cancel_and_relaunch"),
               "run_name": _d(STR, "Run for reset_run / cancel_and_relaunch"),
               "jobs": _d(INT, "Parallel jobs for cancel_and_relaunch")}), h_status, read_only=True),
    Tool("vivado_log_messages", "Messages in the session's Vivado log, grouped by message ID and severity.",
         _obj({"session_id": SID, "filter": _d(STR, "errors | warnings | critical | info | all "
                                                    "(default errors+critical+warnings)"),
               "max_messages": _d(NUM, "Limit per severity")}), h_messages, read_only=True),
    Tool("vivado_history", "Command history of a session (or `all`), searchable.",
         _obj({"session_id": _d(STR, "Session, or `all`"), "search_query": _d(STR, "Case-insensitive filter"),
               "limit": _d(INT, "Max entries (default 50)"), "since_id": _d(INT, "Only entries after this ID")}),
         h_history, read_only=True),
    Tool("vivado_doc_search", "Search AMD/Xilinx documentation (user guides, product guides, Answer Records, wiki) "
         "in Geller's local index. Exact message/check IDs (e.g. 'Synth 8-439', 'TIMING-17') match directly.",
         _obj({"query": _d(STR, "Question, error text or identifier"),
               "top_k": _d(NUM, "Number of results (default 8, max 25)"),
               "alpha": _d(NUM, "Ignored (Geller is keyword + identifier search)")}, ["query"]), h_doc_search,
         read_only=True),
    Tool("geller_lookup", "Exact lookup of a message ID, check ID, Answer Record/KB number or document ID in "
         "Geller's index (e.g. 'Synth 8-6859', 'TIMING-17', '66780', 'UG903').",
         _obj({"id": _d(STR, "Identifier"), "k": _d(INT, "Sections to return (default 6)")}, ["id"]), h_lookup,
         read_only=True),
    Tool("geller_explain_log", "Triage a Vivado/Vitis log file (vivado.log, runme.log, vitis_hls.log): group "
         "ERROR and CRITICAL WARNING lines by message ID and cite the documentation for each.",
         _obj({"path": _d(STR, "Log file"), "warnings": _d(BOOL, "Include WARNING lines"),
               "max_groups": _d(INT, "Message groups to explain (default 12)")}, ["path"]), h_explain_log,
         read_only=True),
]

BY_NAME = {t.name: t for t in TOOLS}

# Ross Vivado MCP tools Geller does not provide (reported by `geller ross import`).
NOT_PROVIDED = {"vivado_display", "vivado_lsf", "vivado_ssh", "vivado_todos", "vivado_client_info"}


def call(cfg: Config, name: str, args: dict) -> tuple[str, bool]:
    tool = BY_NAME.get(name)
    if tool is None:
        return f"unknown tool {name}", True
    missing = [k for k in tool.schema.get("required", []) if args.get(k) in (None, "")]
    if missing:
        return f"{name}: missing required argument(s): {', '.join(missing)}", True
    try:
        return tool.handler(cfg, args)
    except S.VivadoError as e:
        return str(e), True
