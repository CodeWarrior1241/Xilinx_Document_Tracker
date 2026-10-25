from geller import llm


def test_find_claude_picks_newest_vscode_bundle(tmp_path, monkeypatch):
    monkeypatch.setattr(llm.shutil, "which", lambda name: None)
    monkeypatch.setattr(llm.pathlib.Path, "home", lambda: tmp_path)
    for ver in ("2.1.99", "2.1.100", "2.1.285"):
        b = tmp_path / f".vscode/extensions/anthropic.claude-code-{ver}-linux-x64/resources/native-binary/claude"
        b.parent.mkdir(parents=True)
        b.touch()
    assert "claude-code-2.1.285-" in llm.find_claude()
    (tmp_path / ".vscode/extensions/anthropic.claude-code-2.1.285-linux-x64/resources/native-binary/claude").unlink()
    assert "claude-code-2.1.100-" in llm.find_claude()  # a string sort would pick 2.1.99


def test_cli_backend_makes_workdir_only_when_used(cfg, tmp_path, monkeypatch):
    fake = tmp_path / "claude"
    fake.touch()
    cfg["models"]["cli_path"] = str(fake)
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr(llm.tempfile, "tempdir", str(scratch))
    backend = llm.CliBackend(cfg)
    assert list(scratch.iterdir()) == []  # e.g. `geller status` builds a backend and never calls it
    assert backend.workdir == backend.workdir and len(list(scratch.iterdir())) == 1
