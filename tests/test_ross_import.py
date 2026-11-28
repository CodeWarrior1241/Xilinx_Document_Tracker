"""Vendoring Ross skills: selection, the two SKILL.md changes, the merge report, installation."""

import json
import shutil
import subprocess

import pytest

from geller import rossimport as R

PROVIDED = {"vivado_start", "vivado_execute", "vivado_stop", "vivado_doc_search"}

SKILL = """---
name: {name}
description: >-
  Does things.
license: MIT
allowed-tools: vivado_execute shellExecute
  read_file
metadata:
  version: "{version}"
  stage: beta
---

# {name}

Start with `vivado_start`, then run `vivado_execute`. {extra}
"""


def upstream(tmp_path, version="1.0.0", extra="", skills=("vivado-lint", "hls-run", "vai-quant"), tag="2026.11.1"):
    up = tmp_path / f"up-{tag}"
    (up / "docs" / "reference").mkdir(parents=True)
    (up / "docs" / "reference" / "vivado-mcp-tools.md").write_text(
        "| `vivado_start` | x |\n| `vivado_execute` | x |\n| `vivado_display` | x |\n| `vivado_stop` | x |\n"
        "| `vivado_path` | string | No | Path to Vivado |\n"
        "Returns for each session: `session_id`, `vivado_version`.\n")
    (up / "docs" / "reference" / "chipscope-tools.md").write_text("| `chipscope_ila_core` | x |\n")
    for n in skills:
        d = up / "skills" / n
        (d / "scripts").mkdir(parents=True)
        (d / "SKILL.md").write_text(SKILL.format(name=n, version=version, extra=extra if n.startswith("vivado") else "")
                                    + "Pass `vivado_path` to vivado_start; read `vivado_version`.\n"
                                    + ("Use vivadoExecute for everything.\n" if n == "hls-run" else ""))
        (d / "scripts" / "run.sh").write_text("echo $vivado_root\n")   # not a tool name
    (up / "skills" / "hls-scripts").mkdir()
    (up / "skills" / "hls-scripts" / "common.sh").write_text("true\n")
    (up / "LICENSE").write_text("MIT License\n\nCopyright (c) 2026 Advanced Micro Devices, Inc.\n")
    (up / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [2026.11.1] - 2026-11-24\n\n### Added\n- vivado-lint\n\n"
        "## [2026.10.1] - 2026-10-23\n\n### Added\n- hls-run\n")
    return up


def test_adapt_is_idempotent_and_strips_allowed_tools():
    text = SKILL.format(name="vivado-x", version="1", extra="")
    once = R.adapt(text, "2026.11.1", ["vivado_execute"], ["vivado_display"])
    assert "allowed-tools" not in once and "read_file" not in once.split("---", 2)[1]
    assert once.count(R.NOTE_BEGIN) == 1 and "`vivado_display`" in once
    assert R.adapt(once, "2026.11.1", ["vivado_execute"], ["vivado_display"]) == once
    front, body = R.split_front_matter(once)
    assert front.startswith("---\nname: vivado-x") and "metadata:" in front and body.lstrip().startswith(R.NOTE_BEGIN)


def test_import_selection_report_and_install(tmp_path):
    dest = tmp_path / "ross"
    up = upstream(tmp_path, extra="Screenshots need `vivado_display`.")
    rep = R.import_release(up, "2026.11.1", dest, R.DEFAULT_SELECTION, PROVIDED)
    m = json.loads((dest / "manifest.json").read_text())
    assert sorted(m["skills"]) == ["hls-run", "hls-scripts", "vivado-lint"]      # vai-* not selected
    assert rep["added"] == ["hls-run", "hls-scripts", "vivado-lint"] and rep["unselected"] == ["vai-quant"]
    assert rep["missing_tools"] == {"vivado-lint": ["vivado_display"]}
    assert rep["new_missing_tools"] == ["vivado_display"]
    lint = (dest / "skills" / "vivado-lint" / "SKILL.md").read_text()
    assert R.NOTE_BEGIN in lint and "allowed-tools" not in lint
    assert (dest / "skills" / "vivado-lint" / "scripts" / "run.sh").read_text() == "echo $vivado_root\n"
    assert m["skills"]["vivado-lint"]["version"] == "1.0.0"
    assert m["skills"]["hls-run"]["aliases"] == {"vivadoExecute": "vivado_execute"}
    assert "`vivadoExecute` means `vivado_execute`" in (dest / "skills" / "hls-run" / "SKILL.md").read_text()
    assert "Advanced Micro Devices" in (dest / "LICENSE").read_text()
    assert "allowed-tools" in (dest / "NOTICE.md").read_text()
    assert "2026.11.1" in rep["changelog"] and "2026.10.1" in rep["changelog"]

    # Install, then a user-owned folder with the same name as a Ross skill is left alone.
    target = tmp_path / "skills"
    (target / "hls-run").mkdir(parents=True)
    (target / "hls-run" / "SKILL.md").write_text("mine\n")
    out = R.install(target, dest=dest)
    assert out["installed"] == ["hls-scripts", "vivado-lint"] and out["skipped"] == ["hls-run"]
    assert (target / "hls-run" / "SKILL.md").read_text() == "mine\n"

    # Next release: vivado-lint updated, hls-run dropped upstream; the merge report says so and a
    # reinstall removes what Geller installed but no longer ships.
    up2 = upstream(tmp_path, version="1.1.0", skills=("vivado-lint", "vai-quant"), tag="2026.12.1")
    rep2 = R.import_release(up2, "2026.12.1", dest, provided=PROVIDED)
    assert rep2["previous_tag"] == "2026.11.1" and rep2["updated"] == ["vivado-lint"]
    assert rep2["removed"] == ["hls-run"] and rep2["versions"]["vivado-lint"] == ("1.0.0", "1.1.0")
    assert rep2["new_missing_tools"] == [] and rep2["missing_tools"] == {}
    assert json.loads((dest / "manifest.json").read_text())["selection"] == R.DEFAULT_SELECTION
    out2 = R.install(target, dest=dest)
    assert sorted(out2["installed"]) == ["hls-scripts", "vivado-lint"] and out2["removed"] == []
    R.install(target, families=["vivado"], dest=dest)
    assert not (target / "hls-scripts").exists() and (target / "vivado-lint").exists()
    assert (target / "hls-run" / "SKILL.md").read_text() == "mine\n"


def test_import_rejects_non_ross_tree(tmp_path):
    with pytest.raises(R.RossError, match="no skills"):
        R.import_release(tmp_path, "2026.11.1", tmp_path / "ross", provided=PROVIDED)


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_git_exclude(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    assert R.git_exclude(proj) is None                       # not a repository: nothing to do
    subprocess.run(["git", "init", "-q", str(proj)], check=True)
    assert "added /.claude/skills/" in R.git_exclude(proj)
    assert R.git_exclude(proj) == "already ignored by git"   # idempotent
    text = (proj / ".git" / "info" / "exclude").read_text()
    assert text.count(R.SKILLS_IGNORE) == 1
    assert not (proj / ".gitignore").exists()                # the tracked ignore file is never touched


def test_register_mcp(tmp_path, monkeypatch):
    calls, registered = [], set()

    def fake_run(args, cwd):
        calls.append((args[1:3], cwd))
        if args[1:3] == ["mcp", "get"]:
            return subprocess.CompletedProcess(args, 0 if cwd in registered else 1, "", "")
        registered.add(cwd)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(R, "_run", fake_run)
    monkeypatch.setattr(R.shutil, "which", lambda name: f"/usr/bin/{name}")
    assert R.register_mcp(tmp_path) == "registered Geller's MCP server (local scope)"
    assert R.register_mcp(tmp_path) == "Geller's MCP server is already registered here"
    assert [c[0] for c in calls] == [["mcp", "get"], ["mcp", "add"], ["mcp", "get"]]
    monkeypatch.setattr(R.shutil, "which", lambda name: None)
    with pytest.raises(R.RossError, match="not on PATH"):
        R.register_mcp(None)


def test_changelog_window():
    text = "## [2026.12.1] - x\nA\n\n## [2026.11.1] - y\nB\n\n## [2026.10.1] - z\nC\n"
    out = R._changelog_since(text, "2026.10.1", "2026.12.1")
    assert "A" in out and "B" in out and "C" not in out
    text = ("## [2026.12.1] - x\n\n### Added\n- **vai-q** (`skills/vai-q`) - 1\n\n"
            "### Modified\n- **hls-run** (`skills/hls-run`) - 2\n")
    out = R._changelog_since(text, "2026.11.1", "2026.12.1", {"hls-run"})
    assert "hls-run" in out and "vai-q" not in out and "### Added" not in out and "### Modified" in out
