"""Vivado / Vitis / Vitis HLS log triage: group messages by ID, then look each one up.

Handles the usual log line shapes:
  ERROR: [Synth 8-439] module 'foo' not found
  CRITICAL WARNING: [Constraints 18-619] A clock with name 'clk' already exists ...
  WARNING: [DRC NSTD-1] Unspecified I/O Standard: ...
  ERROR: [HLS 200-1715] Encountered problem during source synthesis
"""

from __future__ import annotations

import pathlib
import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from .search import Filters, Hit, Searcher

LINE = re.compile(
    r"^\s*(?P<sev>ERROR|CRITICAL WARNING|WARNING|INFO)\s*:\s*"
    r"\[(?P<tool>[A-Za-z][A-Za-z_+]*(?:\s[A-Za-z][A-Za-z_]*)?)\s+"
    r"(?P<num>\d{1,3}-\d{1,6}|[A-Z][A-Z0-9]{1,11}-\d{1,5})\]\s*(?P<msg>.*)$"
)
SEVERITY_ORDER = {"ERROR": 0, "CRITICAL WARNING": 1, "WARNING": 2, "INFO": 3}


@dataclass
class Group:
    severity: str
    message_id: str          # display form, e.g. "Synth 8-439" or "DRC NSTD-1"
    norm: str                # normalized identifier used for lookup
    count: int = 0
    first_line: int = 0
    example: str = ""
    hits: list[Hit] = field(default_factory=list)


def generic_text(msg: str) -> str:
    """Strip the instance-specific parts of a message so it searches like the documented text."""
    t = re.sub(r"'[^']*'|\"[^\"]*\"|`[^`]*`", " ", msg)
    t = re.sub(r"(/[\w.\-]+)+|[A-Za-z]:\\[^\s]+", " ", t)      # paths
    t = re.sub(r"\[[^\]]*:\d+\]", " ", t)                      # [file.v:12]
    t = re.sub(r"\b\d+(\.\d+)?\b", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def scan(path: pathlib.Path, severities: set[str]) -> list[Group]:
    with open(path, errors="replace") as fh:
        return scan_lines(fh, severities)


def scan_lines(lines: Iterable[str], severities: set[str]) -> list[Group]:
    """Group message lines by (severity, message ID), most severe and most frequent first."""
    groups: dict[tuple[str, str], Group] = {}
    for lineno, line in enumerate(lines, 1):
        m = LINE.match(line)
        if not m or m.group("sev") not in severities:
            continue
        tool, num = m.group("tool"), m.group("num")
        if num[0].isdigit():
            norm = f"msg:{tool.lower()} {num}"
        else:
            norm = f"check:{num.lower()}"
        key = (m.group("sev"), norm)
        g = groups.get(key)
        if g is None:
            g = groups[key] = Group(m.group("sev"), f"{tool} {num}", norm, 0, lineno,
                                    m.group("msg").strip()[:400])
        g.count += 1
    return sorted(groups.values(), key=lambda g: (SEVERITY_ORDER[g.severity], -g.count))


def explain(searcher: Searcher, path: pathlib.Path, severities: set[str], max_groups: int,
            per_group: int, f: Filters | None = None) -> list[Group]:
    groups = scan(path, severities)[:max_groups]
    for g in groups:
        ranked = [(sid, 1.0) for sid in searcher.id_hits([g.norm], f or Filters(), per_group)]
        hits = searcher.materialize(ranked, [], [g.norm])
        seen = {h.section_id for h in hits}
        if len(hits) < per_group:
            query = generic_text(g.example)
            for h in searcher.search(f"{g.message_id} {query}", f, k=per_group, min_coverage=0.5):
                if h.section_id not in seen and len(hits) < per_group:
                    hits.append(h)
                    seen.add(h.section_id)
        g.hits = hits
    return groups
