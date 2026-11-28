"""Vivado sessions driven over a localhost socket.

A session is a Vivado started in Tcl mode with `bootstrap.tcl` (or an open Vivado that sourced it,
"attached"). Each session has a directory under $GELLER_HOME/sessions/<id>/:

  token          shared secret, 0600, read by the bootstrap
  ready          written by the bootstrap: "<port> <pid> <version> <pwd>"
  session.json   what Geller knows about the session
  vivado.log     Vivado's log (launched sessions); command output is read from it
  stdout.txt     Vivado's console output (launched sessions)
  history.jsonl  one entry per command
  busy.json      present while a command runs (id, command, log offset, start time)
  out/<id>.txt   full output of commands too long to return inline
"""

from __future__ import annotations

import fcntl
import json
import os
import pathlib
import re
import secrets
import shutil
import signal
import socket
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field

from ..config import Config
from ..logscan import Group, scan_lines

BOOTSTRAP = pathlib.Path(__file__).with_name("bootstrap.tcl")
SEVERITIES = ("ERROR", "CRITICAL WARNING", "WARNING", "INFO")
_VERSION = re.compile(r"^\d{4}\.\d+$")


class VivadoError(Exception):
    """A user-facing problem: no Vivado found, no such session, session not responding."""


# ------------------------------------------------------------------ installs
def _version_key(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.split("."))


def installed(cfg: Config) -> dict[str, pathlib.Path]:
    """Vivado versions found under the configured roots, version -> executable."""
    found: dict[str, pathlib.Path] = {}
    for root in cfg["vivado"].get("roots") or []:
        r = pathlib.Path(root).expanduser()
        if not r.is_dir():
            continue
        for d in r.iterdir():                      # <root>/<version>/Vivado/bin/vivado
            exe = d / "Vivado" / "bin" / "vivado"
            if _VERSION.match(d.name) and exe.is_file():
                found.setdefault(d.name, exe)
        old = r / "Vivado"                         # <root>/Vivado/<version>/bin/vivado
        if old.is_dir():
            for d in old.iterdir():
                exe = d / "bin" / "vivado"
                if _VERSION.match(d.name) and exe.is_file():
                    found.setdefault(d.name, exe)
    return dict(sorted(found.items(), key=lambda kv: _version_key(kv[0])))


def find_vivado(cfg: Config, version: str | None = None, path: str | None = None) -> pathlib.Path:
    """Explicit path, then config path, then the requested version under the roots, then
    $XILINX_VIVADO, PATH, and finally the newest installed version."""
    for p in (path, cfg["vivado"].get("path")):
        if p:
            exe = pathlib.Path(p).expanduser()
            if not exe.is_file():
                raise VivadoError(f"Vivado executable not found: {exe}")
            return exe
    versions = installed(cfg)
    version = version or cfg["vivado"].get("version") or None
    if version:
        if version in versions:
            return versions[version]
        raise VivadoError(f"Vivado {version} not found under {cfg['vivado'].get('roots')}; "
                          f"installed: {', '.join(versions) or 'none'}")
    env = os.environ.get("XILINX_VIVADO")
    if env and (pathlib.Path(env) / "bin" / "vivado").is_file():
        return pathlib.Path(env) / "bin" / "vivado"
    on_path = shutil.which("vivado")
    if on_path:
        return pathlib.Path(on_path)
    if versions:
        return list(versions.values())[-1]
    raise VivadoError("no Vivado found: set [vivado] roots or path in config.toml, or put vivado on PATH")


def env_for(exe: pathlib.Path) -> dict[str, str]:
    """Environment variables for scripts that need this Vivado (XILINX_VIVADO, VIVADO_PATH, PATH)."""
    root = exe.resolve().parent.parent
    return {"XILINX_VIVADO": str(root), "VIVADO_PATH": str(exe),
            "PATH": f"{exe.parent}{os.pathsep}{os.environ.get('PATH', '')}"}


# ------------------------------------------------------------------ session records
@dataclass
class Session:
    id: str
    dir: str
    working_dir: str
    session_type: str = "general"
    mode: str = "launched"            # launched | attached
    vivado: str = ""
    version: str = ""
    pid: int = 0
    pgid: int = 0
    port: int = 0
    started: float = 0.0
    state: str = "live"               # live | detached | stopped
    project_dir: str = ""
    log: str = ""

    def path(self, name: str) -> pathlib.Path:
        return pathlib.Path(self.dir) / name

    def save(self) -> None:
        tmp = self.path("session.json.tmp")
        tmp.write_text(json.dumps(asdict(self), indent=1))
        tmp.replace(self.path("session.json"))

    @property
    def token(self) -> str:
        return self.path("token").read_text().strip()

    def alive(self) -> bool:
        if not self.pid:
            return False
        stat = pathlib.Path(f"/proc/{self.pid}/stat")
        if stat.exists():
            try:
                return stat.read_text().rsplit(")", 1)[1].split()[0] != "Z"
            except (OSError, IndexError):
                return False
        try:
            os.kill(self.pid, 0)
            return True
        except OSError:
            return False

    def uptime(self) -> int:
        return int(time.time() - self.started) if self.started else 0


def sessions_root(cfg: Config) -> pathlib.Path:
    root = cfg.root / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    return root


def _new_dir(cfg: Config) -> tuple[str, pathlib.Path]:
    root = sessions_root(cfg)
    while True:
        sid = "s" + secrets.token_hex(3)
        d = root / sid
        if not d.exists():
            d.mkdir(mode=0o700)
            (d / "out").mkdir()
            tok = d / "token"
            tok.write_text(secrets.token_hex(16) + "\n")
            os.chmod(tok, 0o600)
            return sid, d


def _read_ready(s: Session) -> bool:
    """Fill port/pid/version from the bootstrap's ready file. True once it exists."""
    ready = s.path("ready")
    if not ready.exists():
        return False
    port, pid, version, *pwd = ready.read_text().split(" ", 3)
    s.port, s.pid, s.version = int(port), int(pid), version.strip()
    if s.mode == "attached" and not s.log and pwd:
        guess = pathlib.Path(pwd[0].strip()) / "vivado.log"
        s.log = str(guess) if guess.exists() else ""
    return True


def load(cfg: Config, sid: str) -> Session:
    p = sessions_root(cfg) / sid / "session.json"
    if not p.exists():
        raise VivadoError(f"no session {sid!r} (see vivado_list_sessions)")
    data = json.loads(p.read_text())
    s = Session(**{k: v for k, v in data.items() if k in Session.__dataclass_fields__})
    if s.mode == "attached" and not s.port and _read_ready(s):
        s.save()
    return s


def all_sessions(cfg: Config) -> list[Session]:
    out = []
    for d in sorted(sessions_root(cfg).iterdir()):
        if (d / "session.json").exists():
            try:
                out.append(load(cfg, d.name))
            except (ValueError, TypeError, VivadoError):
                continue
    return out


def live_sessions(cfg: Config) -> list[Session]:
    return [s for s in all_sessions(cfg) if s.state in ("live", "detached") and s.alive()]


def resolve(cfg: Config, sid: str | None) -> Session:
    """The named session, or the only live one when none is named."""
    if sid:
        return load(cfg, sid)
    live = [s for s in live_sessions(cfg) if s.state == "live"]
    if len(live) == 1:
        return live[0]
    if not live:
        raise VivadoError("no live Vivado session; start one with vivado_start (or `geller vivado start`)")
    raise VivadoError(f"{len(live)} live sessions ({', '.join(s.id for s in live)}); name one with session_id")


# ------------------------------------------------------------------ start / attach
def start(cfg: Config, working_dir: str, session_type: str = "general", version: str | None = None,
          vivado_path: str | None = None, env: dict | None = None, gui: bool = False,
          timeout: float | None = None) -> Session:
    wd = pathlib.Path(working_dir).expanduser().resolve()
    if not wd.is_dir() or not os.access(wd, os.W_OK):
        raise VivadoError(f"working_dir must be an existing, writable directory: {wd}")
    exe = find_vivado(cfg, version, vivado_path)
    sid, d = _new_dir(cfg)
    s = Session(id=sid, dir=str(d), working_dir=str(wd), session_type=session_type, mode="launched",
                vivado=str(exe), started=time.time(), log=str(d / "vivado.log"))
    s.save()
    # In GUI mode the GUI's own event loop serves the socket, so the bootstrap must not vwait.
    args = [str(exe), "-mode", "gui" if gui else "tcl", "-log", s.log, "-journal", str(d / "vivado.jou"),
            "-notrace", "-source", str(BOOTSTRAP), "-tclargs", str(d)] + (["attach"] if gui else [])
    penv = {**os.environ, **{k: str(v) for k, v in (env or {}).items()}}
    with open(d / "stdout.txt", "ab") as out:
        proc = subprocess.Popen(args, cwd=wd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                env=penv, start_new_session=True)
    s.pgid = proc.pid
    s.save()
    deadline = time.time() + float(timeout or cfg["vivado"]["start_timeout"])
    while time.time() < deadline:
        if _read_ready(s):
            s.save()
            return s
        if proc.poll() is not None:
            s.state = "stopped"
            s.save()
            raise VivadoError(f"Vivado exited during start (code {proc.returncode}):\n{_tail(d / 'stdout.txt')}")
        time.sleep(0.25)
    _kill_group(s)
    s.state = "stopped"
    s.save()
    raise VivadoError(f"Vivado did not come up within {deadline - s.started:.0f} s:\n{_tail(d / 'stdout.txt')}")


def attach_script(cfg: Config, working_dir: str = ".") -> tuple[Session, str]:
    """Create an attached session record and the Tcl to paste into an open Vivado's Tcl console."""
    sid, d = _new_dir(cfg)
    s = Session(id=sid, dir=str(d), working_dir=str(pathlib.Path(working_dir).expanduser().resolve()),
                mode="attached", started=time.time())
    s.save()
    tcl = f"set ::geller_attach_dir {{{d}}}; source {{{BOOTSTRAP}}}"
    return s, tcl


def _tail(p: pathlib.Path, n: int = 25) -> str:
    try:
        return "\n".join(p.read_text(errors="replace").splitlines()[-n:])
    except OSError:
        return ""


# ------------------------------------------------------------------ wire protocol
@dataclass
class Reply:
    id: int
    rc: int
    ms: int
    result: str
    project_dir: str


def _unhex(h: str) -> str:
    return bytes.fromhex(h).decode("utf-8", errors="replace") if h else ""


def request(s: Session, kind: str, rid: int, payload: str = "", echo: bool = False,
            timeout: float | None = 10.0) -> Reply:
    if not s.port and not _read_ready(s):
        raise VivadoError(f"session {s.id} is not ready (attached session: source the attach script in Vivado)")
    try:
        conn = socket.create_connection(("127.0.0.1", s.port), timeout=5)
    except OSError as e:
        raise VivadoError(f"session {s.id} does not answer on port {s.port}: {e}") from e
    try:
        conn.settimeout(timeout)
        line = f"{s.token} {kind} {rid} {'e' if echo else '-'} {payload.encode('utf-8').hex()}\n"
        conn.sendall(line.encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = conn.recv(1 << 16)
            if not chunk:
                break
            buf += chunk
    finally:
        conn.close()
    if not buf:
        raise ConnectionResetError("session closed the connection")
    parts = buf.decode().rstrip("\n").split(" ")
    parts += [""] * (5 - len(parts))
    return Reply(int(parts[0]), int(parts[1]), int(parts[2]), _unhex(parts[3]), _unhex(parts[4]))


# ------------------------------------------------------------------ history
@contextmanager
def _locked(s: Session) -> Iterator[None]:
    with open(s.path("history.lock"), "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _history(s: Session) -> list[dict]:
    p = s.path("history.jsonl")
    if not p.exists():
        return []
    out = []
    for line in p.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _append_history(s: Session, entry: dict) -> None:
    with open(s.path("history.jsonl"), "a") as fh:
        fh.write(json.dumps(entry) + "\n")


def _next_id(s: Session) -> int:
    ids = [e.get("id", 0) for e in _history(s)]
    busy = _busy(s)
    return max(ids + [busy.get("id", 0) if busy else 0, 0]) + 1


def _busy(s: Session) -> dict | None:
    p = s.path("busy.json")
    try:
        return json.loads(p.read_text()) if p.exists() else None
    except ValueError:
        return None


# ------------------------------------------------------------------ execute
@dataclass
class ExecResult:
    session: str
    id: int
    state: str                      # done | running | error (transport)
    rc: int = 0
    ms: int = 0
    result: str = ""
    output: str = ""
    output_file: str = ""
    messages: list[Group] = field(default_factory=list)
    note: str = ""


def _log_size(s: Session) -> int:
    try:
        return os.path.getsize(s.log) if s.log else 0
    except OSError:
        return 0


def _log_since(s: Session, offset: int, rid: int) -> str:
    if not s.log:
        return ""
    try:
        with open(s.log, "rb") as fh:
            fh.seek(offset)
            text = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    echo = f"geller[{rid}]> "
    return "\n".join(line for line in text.splitlines() if not line.startswith(echo))


def _finish(cfg: Config, s: Session, rid: int, command: str, offset: int, rep: Reply) -> ExecResult:
    output = _log_since(s, offset, rid)
    msgs = scan_lines(output.splitlines(), set(SEVERITIES[:3]))
    res = ExecResult(s.id, rid, "done", rep.rc, rep.ms, rep.result, output, messages=msgs)
    limit = int(cfg["vivado"]["max_output_chars"])
    if len(output) > limit:
        f = s.path("out") / f"{rid}.txt"
        f.write_text(output)
        res.output_file = str(f)
    if rep.project_dir != s.project_dir:
        s.project_dir = rep.project_dir
        s.save()
    _append_history(s, {"id": rid, "ts": time.time(), "command": command, "state": "done", "rc": rep.rc,
                        "ms": rep.ms, "result": rep.result[:2000], "output_file": res.output_file,
                        "errors": sum(g.count for g in msgs if g.severity == "ERROR")})
    try:
        s.path("busy.json").unlink()
    except FileNotFoundError:
        pass
    return res


def execute(cfg: Config, s: Session, command: str, timeout: float | None = None, echo: bool = True) -> ExecResult:
    if s.state == "stopped" or (s.mode == "launched" and not s.alive()):
        raise VivadoError(f"session {s.id} is not running")
    pending = poll_pending(cfg, s)
    if pending is not None and pending.state == "running":
        b = _busy(s) or {}
        raise VivadoError(f"session {s.id} is still running command #{b.get('id')} "
                          f"({b.get('command', '')[:80]!r}); poll vivado_status")
    with _locked(s):
        rid = _next_id(s)
        offset = _log_size(s)
        s.path("busy.json").write_text(json.dumps({"id": rid, "command": command[:2000], "offset": offset,
                                                    "since": time.time()}))
    wait = float(timeout if timeout is not None else cfg["vivado"]["command_timeout"])
    try:
        rep = request(s, "RUN", rid, command, echo=echo, timeout=wait)
    except (socket.timeout, TimeoutError):
        _append_history(s, {"id": rid, "ts": time.time(), "command": command, "state": "running"})
        return ExecResult(s.id, rid, "running", note=f"still running after {wait:.0f} s; poll vivado_status "
                          "(the result is kept and returned there)")
    except (VivadoError, OSError) as e:
        s.path("busy.json").unlink(missing_ok=True)
        if command.strip() == "exit":
            return ExecResult(s.id, rid, "done", note="Vivado exited")
        raise VivadoError(f"session {s.id}: {e}") from e
    return _finish(cfg, s, rid, command, offset, rep)


def poll_pending(cfg: Config, s: Session, wait: float = 1.0) -> ExecResult | None:
    """If a command was left running, return its result once done (state done) or state running.
    A busy Vivado does not answer until the command ends, so this waits at most `wait` seconds."""
    b = _busy(s)
    if not b:
        return None
    if not s.alive():
        s.path("busy.json").unlink(missing_ok=True)
        return ExecResult(s.id, b["id"], "error", note="Vivado exited while the command was running")
    try:
        rep = request(s, "RESULT", int(b["id"]), timeout=wait)
    except (socket.timeout, TimeoutError):
        return ExecResult(s.id, b["id"], "running",
                          note=f"command #{b['id']} running for {time.time() - b['since']:.0f} s")
    except (VivadoError, OSError) as e:
        return ExecResult(s.id, b["id"], "error", note=str(e))
    if rep.rc == -1:   # never received (client died before sending): nothing is running
        s.path("busy.json").unlink(missing_ok=True)
        return None
    return _finish(cfg, s, int(b["id"]), b.get("command", ""), int(b.get("offset", 0)), rep)


# ------------------------------------------------------------------ status, runs, messages
RUNS_TCL = r"""
set out {}
foreach r [get_runs -quiet] {
    lappend out [join [list [get_property NAME $r] [get_property STATUS $r] [get_property PROGRESS $r] \
        [get_property NEEDS_REFRESH $r] [get_property IS_IMPLEMENTATION $r] [get_property DIRECTORY $r]] "\t"]
}
join $out "\n"
"""


def runs(cfg: Config, s: Session) -> list[dict]:
    """Run status: through Tcl when the session is free, from the run directories when it is busy."""
    if _busy(s) is None:
        rep = request(s, "RUN", 0, RUNS_TCL, timeout=30)
        if rep.rc == 0:
            out = []
            for line in rep.result.splitlines():
                name, status, progress, refresh, impl, d = (line.split("\t") + [""] * 6)[:6]
                out.append({"name": name, "status": status, "progress": progress, "needs_refresh": refresh,
                            "implementation": impl == "1", "dir": d, "log": str(pathlib.Path(d) / "runme.log")})
            return out
    return _runs_from_disk(s)


def _runs_from_disk(s: Session) -> list[dict]:
    if not s.project_dir:
        return []
    out = []
    for d in sorted(pathlib.Path(s.project_dir).glob("*.runs/*")):
        if not d.is_dir() or d.name.startswith("."):
            continue
        if any(d.glob(".*error.rst")):
            status = "failed"
        elif any(d.glob(".vivado.end.rst")):
            status = "complete"
        elif any(d.glob(".vivado.begin.rst")):
            status = "running"
        else:
            status = "not started"
        log = d / "runme.log"
        out.append({"name": d.name, "status": status, "progress": "", "needs_refresh": "",
                    "implementation": d.name.startswith("impl"), "dir": str(d),
                    "log": str(log) if log.exists() else "", "tail": _tail(log, 3) if log.exists() else ""})
    return out


def messages(s: Session, severities: set[str]) -> list[Group]:
    if not s.log or not os.path.exists(s.log):
        return []
    with open(s.log, errors="replace") as fh:
        return scan_lines(fh, severities)


def history(cfg: Config, sid: str, query: str | None = None, limit: int = 50, since_id: int | None = None) -> list[dict]:
    sessions = all_sessions(cfg) if sid == "all" else [load(cfg, sid)]
    out = []
    for s in sessions:
        latest: dict[int, dict] = {}
        for e in _history(s):          # a command left running has a later "done" entry
            latest.pop(e.get("id", 0), None)
            latest[e.get("id", 0)] = e
        for e in latest.values():
            if since_id is not None and e.get("id", 0) <= since_id:
                continue
            if query:
                hay = f"{e.get('command', '')}\n{e.get('result', '')}".lower()
                if query.lower() not in hay:
                    continue
            out.append({"session": s.id, **e})
    return out[-limit:] if limit else out


# ------------------------------------------------------------------ stop / cleanup
def _kill_group(s: Session, sig: int = signal.SIGTERM) -> None:
    for target in (s.pgid, s.pid):
        if not target:
            continue
        try:
            (os.killpg if target == s.pgid else os.kill)(target, sig)
        except OSError:
            pass


def stop(cfg: Config, s: Session, close_vivado: bool = True, wait: float = 30.0) -> str:
    if not close_vivado:
        s.state = "detached"
        s.save()
        return f"detached from {s.id}; Vivado (pid {s.pid}) keeps running. Reattach with vivado_connect session_id={s.id}"
    if s.alive():
        try:
            request(s, "RUN", 0, "exit", timeout=5)
        except (OSError, VivadoError, ValueError):
            pass   # Vivado exits without replying
        deadline = time.time() + wait
        while s.alive() and time.time() < deadline:
            time.sleep(0.25)
        if s.alive() and s.mode == "launched":
            _kill_group(s, signal.SIGTERM)
            time.sleep(2)
            if s.alive():
                _kill_group(s, signal.SIGKILL)
    s.state = "stopped"
    s.save()
    s.path("busy.json").unlink(missing_ok=True)
    return f"stopped {s.id}" + ("" if not s.alive() else " (process still alive!)")


def _orphans(cfg: Config) -> list[int]:
    """Vivado processes running Geller's bootstrap that no live session record tracks."""
    tracked = {s.pid for s in all_sessions(cfg) if s.state != "stopped"}
    root = str(sessions_root(cfg))
    out = []
    for p in pathlib.Path("/proc").glob("[0-9]*"):
        try:
            cmd = (p / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            continue
        if str(BOOTSTRAP) in cmd and root in cmd and int(p.name) not in tracked and "-tclargs" in cmd:
            out.append(int(p.name))
    return out


def cleanup(cfg: Config, operation: str, sid: str | None = None) -> dict:
    sessions = [load(cfg, sid)] if sid else all_sessions(cfg)
    if operation in ("stats", "health"):
        rows = []
        for s in sessions:
            row = {"session_id": s.id, "state": s.state, "alive": s.alive(), "pid": s.pid}
            if operation == "health" and row["alive"] and s.state != "stopped":
                t0 = time.time()
                try:
                    request(s, "PING", 0, timeout=2)
                    row["ping_ms"] = int((time.time() - t0) * 1000)
                except (OSError, VivadoError):
                    row["ping_ms"] = None
                    row["busy"] = _busy(s)
            rows.append(row)
        return {"sessions": rows, "live": sum(1 for r in rows if r["alive"] and r["state"] != "stopped")}
    if operation in ("cleanup_stale", "recover"):
        stale = [s for s in sessions if s.state != "stopped" and not s.alive()]
        for s in stale:
            s.state = "stopped"
            s.save()
        return {"marked_stopped": [s.id for s in stale], "live": [s.id for s in live_sessions(cfg)]}
    if operation == "kill_orphans":
        pids = _orphans(cfg)
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        return {"killed": pids}
    if operation == "kill_all":
        stopped = [stop(cfg, s) for s in sessions if s.state != "stopped" and s.alive() and s.mode == "launched"]
        return {"stopped": stopped, **cleanup(cfg, "kill_orphans")}
    raise VivadoError(f"operation {operation!r} is not supported by Geller "
                      "(supported: stats, health, cleanup_stale, recover, kill_orphans, kill_all)")
