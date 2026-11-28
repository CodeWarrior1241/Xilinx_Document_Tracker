"""Vivado sessions against the real bootstrap.tcl, run by tclsh through a fake `vivado` launcher."""

import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

import pytest

from geller.vivado import session as S
from geller.vivado import tools as T

pytestmark = pytest.mark.skipif(shutil.which("tclsh") is None, reason="needs tclsh")

# Accepts Vivado's arguments; runs the bootstrap under tclsh with stdout appended to -log, the way
# Vivado writes its console output into vivado.log.
FAKE = """#!/bin/bash
log=/dev/null; src=""; targs=()
while [ $# -gt 0 ]; do case "$1" in
  -log) log="$2"; shift 2;; -source) src="$2"; shift 2;;
  -tclargs) shift; targs=("$@"); break;; *) shift;; esac; done
exec tclsh "$(dirname "$0")/wrap.tcl" "$src" "${targs[@]}" >> "$log" 2>&1
"""
WRAP = """fconfigure stdout -buffering line
set src [lindex $argv 0]; set argv [lrange $argv 1 end]; set argc [llength $argv]
source $src
"""


def make_fake(d: pathlib.Path) -> pathlib.Path:
    d.mkdir(parents=True, exist_ok=True)
    (d / "wrap.tcl").write_text(WRAP)
    exe = d / "vivado"
    exe.write_text(FAKE)
    exe.chmod(0o755)
    return exe


@pytest.fixture
def vcfg(cfg, tmp_path):
    cfg.data["vivado"]["path"] = str(make_fake(tmp_path / "fakebin"))
    cfg.data["vivado"]["start_timeout"] = 20
    yield cfg
    for s in S.all_sessions(cfg):
        if s.alive():
            S.stop(cfg, s, wait=5)


@pytest.fixture
def wd(tmp_path):
    d = tmp_path / "work"
    d.mkdir()
    return d


def test_start_execute_messages_stop(vcfg, wd):
    s = S.start(vcfg, str(wd))
    assert s.alive() and s.port and s.version == "tclsh"
    r = S.execute(vcfg, s, "expr {6*7}")
    assert (r.state, r.rc, r.result) == ("done", 0, "42")
    r = S.execute(vcfg, s, 'puts "ERROR: \\[Synth 8-439\\] module \'foo\' not found"; '
                           'puts "ERROR: \\[Synth 8-439\\] module \'bar\' not found"; '
                           'puts "WARNING: \\[DRC NSTD-1\\] Unspecified I/O Standard"; set x 1')
    assert r.rc == 0 and "module 'foo' not found" in r.output
    assert [(g.severity, g.message_id, g.count) for g in r.messages] == [
        ("ERROR", "Synth 8-439", 2), ("WARNING", "DRC NSTD-1", 1)]
    assert "geller[" not in r.output            # the echo line is not returned as output
    r = S.execute(vcfg, s, "error boom")
    assert r.rc == 1 and r.result == "boom"
    hist = S.history(vcfg, s.id)
    assert [e["rc"] for e in hist] == [0, 0, 1] and hist[1]["errors"] == 2
    assert [g.message_id for g in S.messages(s, {"ERROR"})] == ["Synth 8-439"]
    assert "stopped" in S.stop(vcfg, s, wait=10)
    assert not s.alive() and S.load(vcfg, s.id).state == "stopped"


def test_state_persists_between_commands(vcfg, wd):
    s = S.start(vcfg, str(wd))
    S.execute(vcfg, s, "set ::counter 41")
    assert S.execute(vcfg, s, "incr ::counter").result == "42"


def test_long_command_returns_running_then_status_has_result(vcfg, wd):
    s = S.start(vcfg, str(wd))
    r = S.execute(vcfg, s, "after 4000; puts done-now; expr {1+1}", timeout=0.3)
    assert r.state == "running"
    with pytest.raises(S.VivadoError, match="still running"):
        S.execute(vcfg, s, "expr 1")
    assert S.poll_pending(vcfg, s, wait=0.3).state == "running"
    time.sleep(3)
    done = S.poll_pending(vcfg, s, wait=5)
    assert (done.state, done.result) == ("done", "2") and "done-now" in done.output
    assert S.poll_pending(vcfg, s) is None
    assert S.execute(vcfg, s, "expr 3").result == "3"
    states = [(e["id"], e["state"]) for e in S.history(vcfg, s.id)]
    assert states == [(1, "done"), (2, "done")]


def test_bad_token_refused(vcfg, wd):
    s = S.start(vcfg, str(wd))
    s.path("token").write_text("wrong\n")
    rep = S.request(s, "RUN", 5, "expr 1")
    assert rep.rc == 3 and "bad token" in rep.result


def test_resolve(vcfg, wd):
    with pytest.raises(S.VivadoError, match="no live"):
        S.resolve(vcfg, None)
    a = S.start(vcfg, str(wd))
    assert S.resolve(vcfg, None).id == a.id
    S.start(vcfg, str(wd))
    with pytest.raises(S.VivadoError, match="2 live sessions"):
        S.resolve(vcfg, None)


def test_cleanup_stale_and_stats(vcfg, wd):
    s = S.start(vcfg, str(wd))
    os.killpg(s.pgid, 9)
    deadline = time.time() + 5
    while s.alive() and time.time() < deadline:
        time.sleep(0.1)
    assert S.cleanup(vcfg, "cleanup_stale")["marked_stopped"] == [s.id]
    assert S.cleanup(vcfg, "stats")["live"] == 0
    with pytest.raises(S.VivadoError, match="not supported"):
        S.cleanup(vcfg, "kill_orphaned_lsf")


def test_attach_script_session(vcfg, wd):
    s, tcl = S.attach_script(vcfg, str(wd))
    assert S.load(vcfg, s.id).port == 0
    p = subprocess.Popen(["tclsh"], stdin=subprocess.PIPE, text=True, start_new_session=True)
    p.stdin.write(tcl + "\nvwait forever\n")
    p.stdin.flush()
    try:
        deadline = time.time() + 10
        while not s.path("ready").exists() and time.time() < deadline:
            time.sleep(0.1)
        att = S.load(vcfg, s.id)
        assert att.port and att.mode == "attached"
        assert S.execute(vcfg, att, "expr {2*21}").result == "42"
    finally:
        p.kill()


def test_find_vivado_layouts(cfg, tmp_path):
    root = tmp_path / "Xilinx"
    for exe in (root / "2025.2" / "Vivado" / "bin" / "vivado", root / "2026.1" / "Vivado" / "bin" / "vivado",
                root / "Vivado" / "2024.1" / "bin" / "vivado"):
        exe.parent.mkdir(parents=True)
        exe.write_text("#!/bin/sh\n")
    cfg.data["vivado"]["roots"] = [str(root)]
    assert list(S.installed(cfg)) == ["2024.1", "2025.2", "2026.1"]
    assert S.find_vivado(cfg, "2025.2") == root / "2025.2" / "Vivado" / "bin" / "vivado"
    with pytest.raises(S.VivadoError, match="2023.1 not found"):
        S.find_vivado(cfg, "2023.1")
    env = S.env_for(root / "2026.1" / "Vivado" / "bin" / "vivado")
    assert env["XILINX_VIVADO"].endswith("2026.1/Vivado")


def test_tools_layer(vcfg, wd):
    text, err = T.call(vcfg, "vivado_list_sessions", {})
    assert not err and "No Vivado sessions" in text
    text, err = T.call(vcfg, "vivado_start", {"working_dir": str(wd), "session_type": "general"})
    assert not err and "Started Vivado session" in text
    sid = S.live_sessions(vcfg)[0].id
    text, err = T.call(vcfg, "vivado_execute", {"command": 'puts "CRITICAL WARNING: \\[Constraints 18-619\\] '
                                                            'clock exists"; expr 7', "session_id": sid})
    assert not err and "Result: `7`" in text and "Constraints 18-619" in text
    text, err = T.call(vcfg, "vivado_execute", {"command": "error nope"})   # the only session is implied
    assert err and "Tcl error" in text
    text, _ = T.call(vcfg, "vivado_log_messages", {"session_id": sid, "filter": "critical"})
    assert "Constraints 18-619" in text
    text, _ = T.call(vcfg, "vivado_history", {"session_id": sid, "search_query": "nope"})
    assert "error nope" in text
    text, _ = T.call(vcfg, "vivado_status", {"session_id": sid, "action": "runs"})
    assert "No runs" in text
    text, err = T.call(vcfg, "vivado_connect", {"webserver_url": "http://localhost:8088"})
    assert err and "attach-script" in text
    text, err = T.call(vcfg, "vivado_execute", {"session_id": sid})
    assert err and "missing required" in text
    text, err = T.call(vcfg, "vivado_stop", {"session_id": sid})
    assert not err and "stopped" in text


def _rpc(proc, msg):
    proc.stdin.write(json.dumps(msg) + "\n")
    proc.stdin.flush()


def _wait(proc, rid, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        line = proc.stdout.readline()
        if not line:
            break
        msg = json.loads(line)
        if msg.get("id") == rid:
            return msg
    raise AssertionError(f"no reply for id {rid}")


def test_mcp_server_end_to_end(vcfg, wd):
    (vcfg.root / "config.toml").write_text(f'[vivado]\npath = "{vcfg["vivado"]["path"]}"\n')
    env = {**os.environ, "PYTHONPATH": str(pathlib.Path(__file__).parents[1] / "src")}
    proc = subprocess.Popen([sys.executable, "-m", "geller", "--home", str(vcfg.root), "serve"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
    try:
        _rpc(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}}})
        init = _wait(proc, 1)["result"]
        assert init["serverInfo"]["name"] == "geller" and init["protocolVersion"] == "2025-06-18"
        _rpc(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        _rpc(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = {t["name"] for t in _wait(proc, 2)["result"]["tools"]}
        assert {"vivado_start", "vivado_execute", "vivado_status", "vivado_stop", "vivado_doc_search"} <= names
        _rpc(proc, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "vivado_start", "arguments": {"working_dir": str(wd), "session_type": "general"}}})
        res = _wait(proc, 3)["result"]
        assert not res["isError"], res
        _rpc(proc, {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                    "params": {"name": "vivado_execute", "arguments": {"command": "expr {40+2}"}}})
        res = _wait(proc, 4)["result"]
        assert not res["isError"] and "`42`" in res["content"][0]["text"]
        _rpc(proc, {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                    "params": {"name": "vivado_doc_search", "arguments": {"query": "set_max_delay"}}})
        res = _wait(proc, 5)["result"]
        assert not res["isError"] and "No matches" in res["content"][0]["text"]
        _rpc(proc, {"jsonrpc": "2.0", "id": 6, "method": "nope"})
        assert _wait(proc, 6)["error"]["code"] == -32601
    finally:
        proc.stdin.close()
        proc.wait(timeout=10)
