"""Paths and configuration.

Built-in defaults are deep-merged with `$GELLER_HOME/config.toml`, so the file only needs the
keys a user wants to change. `geller config init` writes a commented template.
"""

from __future__ import annotations

import copy
import os
import pathlib
import tomllib
from typing import Any

from . import __version__

ADAPTIVE_ID_PREFIXES = [
    "UG", "PG", "DS", "XAPP", "WP", "AM", "XD", "PB", "XTP", "EN", "DAAR", "TB", "DH", "AN",
]

DEFAULTS: dict[str, Any] = {
    "general": {
        "user_agent": f"geller/{__version__} (+https://github.com/CodeWarrior1241/Xilinx_Document_Tracker)",
        # Appended to the User-Agent so site operators can reach the person running the sync.
        "contact": "",
    },
    "models": {
        "backend": "auto",            # auto | cli | api | packets | none
        "cheap": "claude-haiku-4-5",   # enrichment, query expansion, rerank, default `ask`
        "strong": "claude-sonnet-5-5", # `ask --model strong`
        "cli_path": "",                # explicit path to the `claude` binary (else PATH / VS Code bundle)
        "max_calls_per_run": 400,      # hard cap per command invocation
        "timeout_s": 300,
    },
    # The Documentation Navigator (DocNav) catalogue: the feed AMD's own desktop tool uses for
    # "Update Catalog". Host and path are DocNav's defaults (they redirect to download.amd.com).
    "docnav": {
        "catalog_host": "https://www.xilinx.com",
        "catalog_path": "/support/documents/navigator/",
        "files": ["xdocs.xml", "documentation.xml", "xhubs.xml"],
        "update_before_sync": True,    # like clicking "Update Catalog" before downloading
        "install_dir": "",             # local DocNav install for `catalog reset` (auto-detected)
        # Keep the DocNav application's own catalogue (its Application Data Directory) in step
        # with Geller's after every catalogue update: the newer side is copied to the other.
        "keep_app_in_step": True,
        "app_data_dir": "",            # auto: ~/.local/share/Xilinx/DocNav (Linux), %APPDATA%\Xilinx\DocNav
        "app_index": True,             # also refresh DocNav's search-index files, as its own update does
        "app_backups_keep": 5,         # backups of DocNav's files kept in $GELLER_HOME/docnav-app-backups
    },
    # Books and other PDFs listed in the DocNav catalogue, downloaded from download.amd.com.
    "docs": {
        "enabled": True,
        "releases": ["latest"],        # add e.g. "2025.2" to also mirror that release
        "id_prefixes": ADAPTIVE_ID_PREFIXES,
        "exclude_title_patterns": ["Register Reference", "Register Database"],
        # A document is skipped only if every catalogue folder it appears in is excluded.
        "exclude_folders": [
            "Virtex 5", "Virtex 6", "Spartan 6", "CoolRunner CPLD Devices", "ISE Design Suite",
            "EDK and SDK", "SDSoC", "SDAccel", "SDNet", "PlanAhead", "ChipScope",
        ],
        "include_types": [],           # empty = all document types
        "exclude_types": [],
        "rate_per_sec": 2.0,
        "download_workers": 2,
        "parse_workers": 0,            # 0 = min(4, CPU count)
        "max_bytes": 150_000_000,
        "max_section_chars": 12000,
        "pages_per_section": 3,        # only for PDFs without bookmarks
    },
    # docs.amd.com topic HTML through its portal API (opt-in). Best fidelity for tables and code;
    # by default only for books the DocNav catalogue lacks, plus any listed in `ids`.
    "portal": {
        "enabled": True,
        "base_url": "https://docs.amd.com",
        "locale": "en-US",
        "releases": ["latest"],
        "only_missing": True,          # skip books the DocNav catalogue already provides...
        "ids": [],                     # ...except these, fetched as HTML anyway (e.g. "UG835")
        "id_prefixes": ADAPTIVE_ID_PREFIXES,
        "exclude_products": [
            "uprof", "aocl", "pensando", "pollara", "epyc", "ryzen", "rocm", "instinct",
            "radeon", "zendnn",
        ],
        "exclude_title_patterns": ["Register Reference", "Register Database"],
        "include_types": [],
        "exclude_types": [],
        "rate_per_sec": 4.0,
        "workers": 4,
        "max_section_chars": 12000,
    },
    # docs.amd.com PDF-only documents found through the portal's search API (opt-in): mostly
    # ISE-era guides that are no longer in the DocNav catalogue.
    "pdfs": {
        "enabled": False,
        "only_missing": True,          # skip documents the DocNav catalogue already provides
        "base_url": "https://docs.amd.com",
        "locale": "en-US",
        "id_prefixes": ADAPTIVE_ID_PREFIXES,
        "exclude_types": ["Package Specification"],
        "exclude_title_patterns": ["Material Declaration"],
        "exclude_folders": ["Mature FPGAs, CPLDs, and PROMs (EOL)"],
        "rate_per_sec": 2.0,
        "max_bytes": 60_000_000,
        "pages_per_section": 3,
    },
    "answers": {
        "enabled": True,
        "base_url": "https://adaptivesupport.amd.com",
        "language": "en_US",           # sitemaps list each article once per translation
        "browser_workers": 2,
        "page_timeout_s": 60,
    },
    "wiki": {
        "enabled": True,
        "base_url": "https://xilinx-wiki.atlassian.net",
        "space": "A",
        "rate_per_sec": 3.0,
    },
    "search": {
        "k": 8,
        # bm25 column weights: title, path, ids, keywords, body
        "weights": [6.0, 3.0, 10.0, 0.25, 1.0],  # keywords low: best first-result accuracy in evaluation
        "snippet_chars": 320,
        # Drop hits containing fewer than this fraction of the query's distinct terms
        # (identifier matches always pass). Better "no match" than unrelated sections.
        "min_coverage": 0.34,
        # BM25 ignores sections shorter than this (heading-only stubs); 0 = off.
        "min_section_chars": 0,
    },
    "enrich": {
        "batch_size": 6,               # sections per model call
        "max_chars_per_section": 3500,
        "priority": ["answers", "docs", "portal", "wiki", "pdfs"],
        "per_run_limit": 300,          # sections per `geller enrich` / `geller update`
    },
    "vivado": {
        # Install roots searched for <root>/<version>/Vivado/bin/vivado (2025.2+ layout) and
        # <root>/Vivado/<version>/bin/vivado (older layout). $XILINX_VIVADO and PATH are tried too.
        "roots": ["/tools/Xilinx", "/opt/Xilinx"],
        "version": "",                 # default version when several are installed ("" = newest)
        "path": "",                    # explicit vivado executable; overrides the search
        "start_timeout": 180,          # seconds to wait for a new session to come up
        "command_timeout": 3600,       # `geller vivado run`: seconds before returning "still running"
        "mcp_wait": 600,               # MCP vivado_execute: seconds before "still running, poll vivado_status"
        "max_output_chars": 8000,      # command output returned inline; the rest is saved to a file
    },
}

CONFIG_TEMPLATE = """\
# Geller configuration. Every key is optional; omitted keys use the built-in defaults.
# Show the effective configuration with:  geller config show

[general]
# Added to the User-Agent of every request so site operators can reach you.
contact = ""

[models]
# auto picks: cli (claude binary found) -> api (ANTHROPIC_API_KEY set) -> none
backend = "auto"
cheap = "claude-haiku-4-5"
strong = "claude-sonnet-5-5"
max_calls_per_run = 400

[docnav]
# Refresh the DocNav catalogue before every sync (same as DocNav's "Update Catalog").
update_before_sync = true
# Keep the DocNav application's catalogue in step (DocNav must be closed; backups are kept).
# Preview with: geller catalog app --dry-run     Undo with: geller catalog app --restore
keep_app_in_step = true
# A local DocNav installation, used by `geller catalog reset` (auto-detected when empty).
# install_dir = "/tools/Xilinx/DocNav"

[docs]
# Mirror the latest version of each document; add releases to keep older ones too.
releases = ["latest"]
# include_types = ["User Guide", "Product Guide", "Methodology Guide", "Data Sheet"]
rate_per_sec = 2.0

[portal]
# docs.amd.com topic HTML: fills gaps in the DocNav catalogue; `ids` forces HTML for listed books.
enabled = true
# ids = ["UG835", "UG912"]

[pdfs]
# Legacy PDF-only documents that are no longer in the DocNav catalogue.
enabled = false

[answers]
enabled = true
browser_workers = 2

[wiki]
enabled = true

[enrich]
per_run_limit = 300
"""


def home() -> pathlib.Path:
    env = os.environ.get("GELLER_HOME")
    if env:
        return pathlib.Path(env).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME")
    base = pathlib.Path(xdg).expanduser() if xdg else pathlib.Path.home() / ".local" / "share"
    return base / "geller"


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


class Config:
    def __init__(self, data: dict, root: pathlib.Path):
        self.data = data
        self.root = root

    @classmethod
    def load(cls, root: pathlib.Path | None = None) -> "Config":
        root = root or home()
        data = DEFAULTS
        path = root / "config.toml"
        if path.exists():
            with open(path, "rb") as f:
                data = _merge(DEFAULTS, tomllib.load(f))
        return cls(copy.deepcopy(data), root)

    def __getitem__(self, section: str) -> dict:
        return self.data[section]

    @property
    def config_path(self) -> pathlib.Path:
        return self.root / "config.toml"

    @property
    def db_path(self) -> pathlib.Path:
        return self.root / "geller.db"

    @property
    def auth_path(self) -> pathlib.Path:
        return self.root / "auth" / "state.json"

    @property
    def packets_dir(self) -> pathlib.Path:
        return self.root / "packets"

    def user_agent(self) -> str:
        ua = self["general"]["user_agent"]
        contact = self["general"].get("contact")
        return f"{ua} contact:{contact}" if contact else ua

    def ensure_dirs(self) -> None:
        if self.root.is_symlink() and not self.root.exists():
            # An index kept on another disk behind a symlink: never start a new one in its place.
            raise FileNotFoundError(f"{self.root} is a symlink to {os.readlink(self.root)}, which does "
                                    "not exist (is that disk mounted?)")
        self.root.mkdir(parents=True, exist_ok=True)
