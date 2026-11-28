"""Vendor AMD Ross skills into Geller, and install them for Claude Code.

Ross (https://github.com/Xilinx/ross-ai-assistant, MIT) ships agent skills that call a Vivado MCP
server. Geller serves the same tool names (vivado/tools.py), so the skills are copied nearly
verbatim into src/geller/ross/skills/. Two changes are made to each SKILL.md, nothing else:

1. `allowed-tools` is removed from the front matter, so Claude Code's normal permission prompts
   apply to Tcl execution instead of the skill pre-approving it.
2. A short note after the front matter says which tools Geller provides and which it does not.

`geller ross import --tag <tag>` repeats this for a new Ross release and reports what changed
upstream (skills added, removed or updated; tools Geller does not provide). That is the monthly
merge: import, read the report, run the tests, commit.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import pathlib
import re
import shutil
import subprocess
import tempfile

UPSTREAM = "https://github.com/Xilinx/ross-ai-assistant.git"
DATA = pathlib.Path(__file__).with_name("ross")
DEFAULT_SELECTION = {"families": ["vivado", "hls"], "skills": ["hw-ila-debug", "hw-vio-debug"], "exclude": []}
NOTE_BEGIN = "<!-- geller-adaptation: begin -->"
NOTE_END = "<!-- geller-adaptation: end -->"
LEDGER = ".geller-ross.json"
_TAG = re.compile(r"^\d{4}\.\d+\.\d+$")
# A tool in Ross's reference docs: a "### `name`" heading, or the first cell of a table row.
_TOOL_DOC = re.compile(r"^(?:#{2,4}\s+|\|\s*\[?)`((?:vivado|chipscope|sysdbg)_[a-z_]+)`", re.M)
_TOOL_REF = re.compile(r"\b((?:vivado|chipscope|sysdbg)_[a-z_]+)\b")
_CAMEL_REF = re.compile(r"\b((?:vivado|chipscope|sysdbg)[A-Z][A-Za-z]+)\b")
_PARAM_ROW = re.compile(r"^\|\s*`(\w+)`\s*\|\s*(?:string|boolean|number|integer|enum|object|array)\b", re.M)


class RossError(Exception):
    pass


# ------------------------------------------------------------------ upstream
def _git(*args: str, cwd: pathlib.Path | None = None) -> str:
    try:
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                              timeout=300).stdout
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        detail = getattr(e, "stderr", "") or str(e)
        raise RossError(f"git {' '.join(args[:2])} failed: {detail.strip()}") from e


def _tag_key(t: str) -> tuple[int, ...]:
    return tuple(int(x) for x in t.split("."))


def upstream_tags() -> list[str]:
    out = _git("ls-remote", "--tags", "--refs", UPSTREAM)
    tags = [line.rsplit("refs/tags/", 1)[-1] for line in out.splitlines() if "refs/tags/" in line]
    return sorted((t for t in tags if _TAG.match(t)), key=_tag_key)


def fetch(tag: str, into: pathlib.Path) -> pathlib.Path:
    _git("clone", "--quiet", "--depth", "1", "--branch", tag, UPSTREAM, str(into))
    return into


# ------------------------------------------------------------------ skill text
def split_front_matter(text: str) -> tuple[str, str]:
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            return text[: end + 5], text[end + 5:]
    return "", text


def front_field(front: str, key: str) -> str:
    m = re.search(rf"^\s*{re.escape(key)}:\s*\"?([^\"\n]*)\"?\s*$", front, re.M)
    return m.group(1).strip() if m else ""


def strip_allowed_tools(front: str) -> str:
    out, skipping = [], False
    for line in front.splitlines(keepends=True):
        if re.match(r"^allowed-tools\s*:", line):
            skipping = True
            continue
        if skipping and (line.startswith((" ", "\t", "-")) and line.strip() != "---"):
            continue
        skipping = False
        out.append(line)
    return "".join(out)


def note(tag: str, provided: list[str], missing: list[str], aliases: dict[str, str] | None = None) -> str:
    lines = [NOTE_BEGIN,
             f"> **Geller adaptation of AMD Ross {tag}** (MIT; see NOTICE.md in Geller's `src/geller/ross/`).",
             "> The Vivado tools this skill names are served by Geller's MCP server (`geller serve`, registered",
             "> in Claude Code as `geller`), and `vivado_doc_search` searches Geller's local AMD documentation",
             "> index. For scripts that need Vivado's environment, `geller vivado env` prints XILINX_VIVADO,",
             "> VIVADO_PATH and PATH."]
    if provided:
        lines.append("> Provided: " + ", ".join(f"`{t}`" for t in provided) + ".")
    if aliases:
        lines.append("> In this skill " + ", ".join(f"`{c}` means `{s}`" for c, s in sorted(aliases.items())) + ".")
    if missing:
        lines.append("> **Not available through Geller:** " + ", ".join(f"`{t}`" for t in missing)
                     + ". Skip the steps that need them, or tell the user what is missing.")
    lines.append(NOTE_END)
    return "\n".join(lines) + "\n\n"


def adapt(text: str, tag: str, provided: list[str], missing: list[str], aliases: dict[str, str] | None = None) -> str:
    """Strip allowed-tools and (re)insert the adaptation note. Idempotent."""
    front, body = split_front_matter(text)
    if NOTE_BEGIN in body:
        a, rest = body.split(NOTE_BEGIN, 1)
        body = a + rest.split(NOTE_END, 1)[-1].lstrip("\n")
    front = strip_allowed_tools(front)
    if provided or missing:
        lead = "\n" if body.startswith("\n") else ""
        body = lead + note(tag, provided, missing, aliases) + body.lstrip("\n")
    return front + body


def ross_tool_names(upstream: pathlib.Path) -> set[str]:
    """Tool names documented in Ross's MCP references (Vivado and ChipScope servers, doc search)."""
    names = {"vivado_doc_search"}
    for f in (upstream / "docs" / "reference").glob("*.md"):
        text = f.read_text(errors="replace")
        params = set(_PARAM_ROW.findall(text))      # `vivado_path` | string | ... is a parameter
        names |= set(_TOOL_DOC.findall(text)) - params
    return names


def _snake(camel: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", camel).lower()


def referenced_tools(skill_dir: pathlib.Path, known: set[str]) -> tuple[set[str], dict[str, str]]:
    """Ross tools a skill names, and camelCase spellings it uses for them (`vivadoExecute`)."""
    found: set[str] = set()
    aliases: dict[str, str] = {}
    for f in skill_dir.rglob("*"):
        if f.is_file() and f.suffix in (".md", ".py", ".tcl", ".sh", ".json", ".yaml", ".yml"):
            text = f.read_text(errors="replace")
            found |= set(_TOOL_REF.findall(text)) & known
            for camel in set(_CAMEL_REF.findall(text)):
                if _snake(camel) in known:
                    aliases[camel] = _snake(camel)
                    found.add(_snake(camel))
    return found, aliases


# ------------------------------------------------------------------ import
def _sha(p: pathlib.Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _manifest(dest: pathlib.Path) -> dict:
    p = dest / "manifest.json"
    return json.loads(p.read_text()) if p.exists() else {}


def select(names: list[str], sel: dict) -> list[str]:
    fam = set(sel.get("families") or [])
    extra = set(sel.get("skills") or [])
    excl = set(sel.get("exclude") or [])
    return sorted(n for n in names if (n.split("-", 1)[0] in fam or n in extra) and n not in excl)


def _changelog_since(text: str, old: str | None, new: str, only: set[str] | None = None) -> str:
    """Upstream CHANGELOG sections newer than `old`, up to and including `new`. With `only`,
    skill bullets are kept only for those skills (headings are kept)."""
    sections = re.split(r"(?m)^(?=## \[)", text)
    keep = []
    for sec in sections:
        m = re.match(r"## \[([^\]]+)\]", sec)
        if not m:
            continue
        t = m.group(1)
        if _TAG.match(t) and _tag_key(t) <= _tag_key(new) and (old is None or not _TAG.match(old)
                                                                 or _tag_key(t) > _tag_key(old)):
            if only is not None:
                lines = []
                for line in sec.splitlines():
                    b = re.match(r"^- \*\*([\w-]+)\*\*", line)
                    if b is None or b.group(1) in only:
                        lines.append(line)
                sec = re.sub(r"(?m)^### [^\n]+\n+(?=###|\Z)", "", "\n".join(lines) + "\n")
            keep.append(sec.strip())
    return "\n\n".join(keep)


def import_release(upstream: pathlib.Path, tag: str, dest: pathlib.Path = DATA, selection: dict | None = None,
                   provided: set[str] | None = None) -> dict:
    """Copy the selected skills from an upstream checkout into dest, adapted. Returns a report dict."""
    if provided is None:
        from .vivado.tools import BY_NAME
        provided = set(BY_NAME)
    old = _manifest(dest)
    sel = selection or old.get("selection") or DEFAULT_SELECTION
    skills_dir = upstream / "skills"
    if not skills_dir.is_dir():
        raise RossError(f"{upstream} has no skills/ directory; is it a Ross checkout?")
    names = select([d.name for d in skills_dir.iterdir() if d.is_dir()], sel)
    if not names:
        raise RossError(f"selection {sel} matches no skills in {skills_dir}")
    known = ross_tool_names(upstream)
    commit = ""
    if (upstream / ".git").exists():
        try:
            commit = _git("rev-parse", "HEAD", cwd=upstream).strip()
        except RossError:
            pass

    stage = dest.with_name(dest.name + ".new")
    shutil.rmtree(stage, ignore_errors=True)
    (stage / "skills").mkdir(parents=True)
    skills: dict[str, dict] = {}
    for name in names:
        src = skills_dir / name
        out = stage / "skills" / name
        shutil.copytree(src, out, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"))
        refs, aliases = referenced_tools(src, known)
        have, miss = sorted(refs & provided), sorted(refs - provided)
        info = {"version": "", "stage": "", "upstream_sha256": "", "tools": sorted(refs), "missing_tools": miss,
                "aliases": aliases}
        md = out / "SKILL.md"
        if md.exists():
            text = (src / "SKILL.md").read_text()
            front, _ = split_front_matter(text)
            info.update(version=front_field(front, "version"), stage=front_field(front, "stage"),
                        upstream_sha256=_sha(src / "SKILL.md"))
            md.write_text(adapt(text, tag, have, miss, aliases))
        skills[name] = info
    for f in ("LICENSE", "CHANGELOG.md"):
        if (upstream / f).exists():
            shutil.copy2(upstream / f, stage / ("UPSTREAM_CHANGELOG.md" if f == "CHANGELOG.md" else f))
    manifest = {"upstream": UPSTREAM, "tag": tag, "commit": commit,
                "imported": dt.date.today().isoformat(), "selection": sel, "skills": skills}
    (stage / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n")
    (stage / "NOTICE.md").write_text(_notice(manifest))
    if dest.exists():
        shutil.rmtree(dest)
    stage.rename(dest)

    changelog = (upstream / "CHANGELOG.md").read_text(errors="replace") if (upstream / "CHANGELOG.md").exists() else ""
    prev = old.get("skills", {})
    return {
        "tag": tag, "previous_tag": old.get("tag"), "commit": commit, "count": len(skills),
        "added": sorted(set(skills) - set(prev)), "removed": sorted(set(prev) - set(skills)),
        "updated": sorted(n for n in set(skills) & set(prev)
                          if skills[n]["upstream_sha256"] != prev[n].get("upstream_sha256")
                          or skills[n]["version"] != prev[n].get("version")),
        "versions": {n: (prev.get(n, {}).get("version"), skills[n]["version"]) for n in skills},
        "missing_tools": {n: i["missing_tools"] for n, i in skills.items() if i["missing_tools"]},
        "new_missing_tools": sorted({t for n, i in skills.items() for t in i["missing_tools"]}
                                    - {t for i in prev.values() for t in i.get("missing_tools", [])}),
        "unselected": sorted(d.name for d in skills_dir.iterdir() if d.is_dir() and d.name not in skills),
        "changelog": _changelog_since(changelog, old.get("tag"), tag, set(skills)),
    }


def _notice(m: dict) -> str:
    return f"""# AMD Ross skills in Geller

The skills in `skills/` come from AMD Ross, {m['upstream']}, tag {m['tag']}
(commit {m['commit'] or 'unknown'}), imported {m['imported']} with `geller ross import`.
They are Copyright (C) 2026 Advanced Micro Devices, Inc. and distributed under the MIT licence in
`LICENSE` (copied unchanged from that repository). `UPSTREAM_CHANGELOG.md` is Ross's changelog.

Selection: families {', '.join(m['selection'].get('families') or [])}; also
{', '.join(m['selection'].get('skills') or []) or 'nothing else'}.

Changes made by Geller, to `SKILL.md` files only:

1. The `allowed-tools` front-matter key is removed, so Claude Code's normal permission prompts
   apply to the tools a skill uses.
2. A note between `{NOTE_BEGIN}` and `{NOTE_END}` is inserted after the front matter of skills
   that name Ross MCP tools. It says which tools Geller's MCP server provides and which it does
   not.

Everything else is as published by AMD. Geller is not affiliated with or endorsed by AMD.
"""


def report_md(r: dict) -> str:
    lines = [f"### Ross {r['previous_tag'] or '(none)'} → {r['tag']}: {r['count']} skills vendored"]
    for key, label in (("added", "Added"), ("removed", "Removed"), ("updated", "Updated")):
        if r[key]:
            items = ", ".join(f"{n} {r['versions'].get(n, (None, ''))[1] or ''}".strip() for n in r[key]) \
                if key != "removed" else ", ".join(r[key])
            lines.append(f"- **{label} ({len(r[key])}):** {items}")
    if r["new_missing_tools"]:
        lines.append(f"- **New Ross tools Geller does not provide:** {', '.join(r['new_missing_tools'])}"
                     " — implement them in vivado/tools.py or accept the gap")
    if r["missing_tools"]:
        lines.append("- Skills naming tools Geller does not provide: "
                     + "; ".join(f"{n} ({', '.join(t)})" for n, t in r["missing_tools"].items()))
    lines.append(f"- Not selected upstream: {len(r['unselected'])} skills")
    if r["changelog"]:
        lines += ["", "#### Upstream changelog", "", r["changelog"]]
    return "\n".join(lines)


# ------------------------------------------------------------------ install / status
def vendored(dest: pathlib.Path = DATA) -> dict:
    m = _manifest(dest)
    if not m:
        raise RossError("no Ross skills are vendored (run `geller ross import`)")
    return m


def install(target: pathlib.Path, families: list[str] | None = None, force: bool = False,
            dest: pathlib.Path = DATA) -> dict:
    m = vendored(dest)
    names = sorted(m["skills"])
    if families:
        names = [n for n in names if n.split("-", 1)[0] in families or n in families]
    target.mkdir(parents=True, exist_ok=True)
    ledger_p = target / LEDGER
    ledger = json.loads(ledger_p.read_text()) if ledger_p.exists() else {"skills": []}
    ours = set(ledger.get("skills", []))
    installed, skipped = [], []
    for n in names:
        out = target / n
        if out.exists() and n not in ours and not force:
            skipped.append(n)
            continue
        shutil.rmtree(out, ignore_errors=True)
        shutil.copytree(dest / "skills" / n, out)
        installed.append(n)
    removed = []
    for n in sorted(ours - set(installed) - set(skipped)):
        if n not in m["skills"] or (families and n not in names):
            shutil.rmtree(target / n, ignore_errors=True)
            removed.append(n)
    keep = sorted((ours - set(removed)) | set(installed))
    ledger_p.write_text(json.dumps({"tag": m["tag"], "skills": keep}, indent=1) + "\n")
    return {"tag": m["tag"], "installed": installed, "skipped": skipped, "removed": removed, "target": str(target)}


SKILLS_IGNORE = "/.claude/skills/"


def _run(args: list[str], cwd: pathlib.Path) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=120)


def register_mcp(project: pathlib.Path | None) -> str:
    """Register `geller serve` with Claude Code: local scope for a project (private to the user,
    nothing written into the repository), user scope otherwise. Does nothing if already there."""
    claude = shutil.which("claude")
    scope = "local" if project else "user"
    exe = shutil.which("geller") or "geller"
    manual = f"claude mcp add --scope {scope} geller -- {exe} serve"
    if not claude:
        raise RossError(f"the `claude` CLI is not on PATH; register by hand with: {manual}")
    cwd = project or pathlib.Path.home()
    if _run([claude, "mcp", "get", "geller"], cwd).returncode == 0:
        return "Geller's MCP server is already registered here"
    r = _run([claude, "mcp", "add", "--scope", scope, "geller", "--", exe, "serve"], cwd)
    if r.returncode != 0:
        raise RossError(f"`{manual}` failed: {(r.stderr or r.stdout).strip()}")
    return f"registered Geller's MCP server ({scope} scope)"


def git_exclude(project: pathlib.Path) -> str | None:
    """Keep installed skills out of git: add /.claude/skills/ to the repository's private
    .git/info/exclude (never .gitignore). None when the project is not a git repository."""
    r = _run(["git", "rev-parse", "--git-path", "info/exclude"], project)
    if r.returncode != 0:
        return None
    if _run(["git", "check-ignore", "-q", ".claude/skills/x"], project).returncode == 0:
        return "already ignored by git"
    p = pathlib.Path(r.stdout.strip())
    p = p if p.is_absolute() else project / p
    p.parent.mkdir(parents=True, exist_ok=True)
    text = p.read_text() if p.exists() else ""
    sep = "" if not text or text.endswith("\n") else "\n"
    p.write_text(text + sep + "# Geller-installed AMD Ross skills (geller ross install --project .)\n"
                 + SKILLS_IGNORE + "\n")
    return f"added {SKILLS_IGNORE} to {p}"


def status(target: pathlib.Path | None = None, check_upstream: bool = True, dest: pathlib.Path = DATA) -> dict:
    m = _manifest(dest)
    out = {"vendored_tag": m.get("tag"), "imported": m.get("imported"), "skills": len(m.get("skills", {}))}
    if check_upstream:
        try:
            tags = upstream_tags()
            out["upstream_latest"] = tags[-1] if tags else None
            out["releases_behind"] = len([t for t in tags if m.get("tag") and _tag_key(t) > _tag_key(m["tag"])])
        except RossError as e:
            out["upstream_error"] = str(e)
    if target is not None and (target / LEDGER).exists():
        led = json.loads((target / LEDGER).read_text())
        out["installed_tag"] = led.get("tag")
        out["installed"] = len(led.get("skills", []))
    return out


def fetch_and_import(tag: str | None, src: str | None, dest: pathlib.Path = DATA,
                     selection: dict | None = None, tmp_root: pathlib.Path | None = None) -> dict:
    if src:
        up = pathlib.Path(src).expanduser()
        if not tag:
            raise RossError("--from needs --tag (the Ross release that checkout is)")
        return import_release(up, tag, dest, selection)
    tag = tag or (upstream_tags() or [None])[-1]
    if not tag:
        raise RossError("no Ross release tags found upstream")
    if tmp_root is not None:
        tmp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="geller-ross-", dir=tmp_root) as tmp:
        up = fetch(tag, pathlib.Path(tmp) / "ross")
        return import_release(up, tag, dest, selection)
