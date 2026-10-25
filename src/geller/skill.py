"""Install the bundled Claude Code skill (SKILL.md) for a user or a project."""

from __future__ import annotations

import pathlib
from importlib import resources


def skill_text() -> str:
    return resources.files("geller").joinpath("skill/SKILL.md").read_text()


def install(target: pathlib.Path) -> pathlib.Path:
    dest = target / "geller"
    dest.mkdir(parents=True, exist_ok=True)
    out = dest / "SKILL.md"
    out.write_text(skill_text())
    return out
