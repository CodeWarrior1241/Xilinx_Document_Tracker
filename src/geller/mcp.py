"""`geller serve`: an MCP server over stdio (newline-delimited JSON-RPC 2.0, no dependencies).

It exposes the Vivado tools in vivado/tools.py (Ross-compatible names) plus Geller's lookups.
Register it with Claude Code once:  claude mcp add --scope user geller -- geller serve
Each tools/call runs in its own thread, so read-only tools answer while vivado_execute runs.
"""

from __future__ import annotations

import json
import sys
import threading
import traceback

from . import __version__
from .config import Config
from .vivado import tools

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")


class Server:
    def __init__(self, cfg: Config, inp=None, out=None):
        self.cfg = cfg
        self.inp = inp or sys.stdin
        self.out = out or sys.stdout
        self.write_lock = threading.Lock()

    def send(self, msg: dict) -> None:
        data = json.dumps(msg, ensure_ascii=False)
        with self.write_lock:
            self.out.write(data + "\n")
            self.out.flush()

    def reply(self, rid, result=None, error=None) -> None:
        msg = {"jsonrpc": "2.0", "id": rid}
        if error is not None:
            msg["error"] = error
        else:
            msg["result"] = result
        self.send(msg)

    def tool_list(self) -> list[dict]:
        out = []
        for t in tools.TOOLS:
            entry = {"name": t.name, "description": t.description, "inputSchema": t.schema}
            if t.read_only:
                entry["annotations"] = {"readOnlyHint": True}
            out.append(entry)
        return out

    def call_tool(self, rid, params: dict) -> None:
        try:
            text, is_error = tools.call(self.cfg, params.get("name", ""), params.get("arguments") or {})
        except Exception as e:  # noqa: BLE001 - a tool failure must not take the server down
            text, is_error = f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=3)}", True
        self.reply(rid, {"content": [{"type": "text", "text": text}], "isError": bool(is_error)})

    def handle(self, msg: dict) -> None:
        method, rid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
        if method is None:          # a response to something we never send
            return
        if rid is None:             # notifications: initialized, cancelled, ...
            return
        if method == "initialize":
            want = params.get("protocolVersion")
            self.reply(rid, {
                "protocolVersion": want if want in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "geller", "version": __version__},
                "instructions": ("Vivado sessions (vivado_start/execute/status/stop, Ross-compatible) and "
                                 "AMD documentation lookups from Geller's local index (vivado_doc_search, "
                                 "geller_lookup, geller_explain_log)."),
            })
        elif method == "ping":
            self.reply(rid, {})
        elif method == "tools/list":
            self.reply(rid, {"tools": self.tool_list()})
        elif method == "tools/call":
            threading.Thread(target=self.call_tool, args=(rid, params), daemon=True).start()
        elif method in ("resources/list", "prompts/list"):
            self.reply(rid, {method.split("/")[0]: []})
        else:
            self.reply(rid, error={"code": -32601, "message": f"method not found: {method}"})

    def serve(self) -> None:
        for line in self.inp:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                self.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
                continue
            for m in msg if isinstance(msg, list) else [msg]:
                self.handle(m)
