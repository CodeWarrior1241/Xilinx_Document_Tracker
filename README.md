# Geller

Geller keeps a local, searchable copy of AMD/Xilinx adaptive-computing documentation and lets
Claude Code look things up in it. It mirrors every document in the catalogue of AMD's
Documentation Navigator (DocNav): user guides, product guides, data sheets, application notes
and white papers, every release. It also mirrors the Answer Records on adaptivesupport.amd.com and
the AMD Adaptive Computing wiki. Like DocNav, it updates its catalogue first and then downloads
only what changed. It answers questions like "what does `[Synth 8-6859]` mean" or "triage this
`vivado.log`" in about a second, with links back to the source page.

It needs no GPU, no Docker and no vector database: one SQLite file with full-text search, plus
optional cheap Claude models (Haiku 4.5, optionally Sonnet) to rerank results and answer questions.

**Use Geller if** you want AMD documentation lookups in Claude Code without an API key. It runs on
a Claude Pro or Max subscription through Claude Code, and search, lookup and log triage need no
model at all. It can also drive Vivado: `geller serve` is an MCP server with the same Vivado tools
as AMD Ross's (`vivado_start`, `vivado_execute`, ...), and Geller ships Ross's Vivado and HLS skills
adapted to it (see [Driving Vivado](#driving-vivado)).

> **Status: alpha (0.1.0).** Every source and command has run against the live sites, and a full
> first sync (about 200,000 sections) has been evaluated against a 106-question golden set. How-to
> questions do well (the right section is in the top 5 for about 92% of them); pasted error
> messages are harder, because many of them are not mentioned anywhere in AMD's documentation.
> See [Status and limits](#status-and-limits) for what is verified and what is not.

## Geller and AMD Ross

Geller is meant as a counterpart to **AMD Ross**, AMD's agentic AI assistant for embedded and
FPGA development. If you want AMD's own, supported tooling, use Ross instead:
<https://www.amd.com/en/support/downloads/ross-agentic-ai.html> (skills, docs and examples:
<https://github.com/Xilinx/ross-ai-assistant>).

Ross is a set of add-ons for an AI coding client: a Vivado MCP server that drives a live Vivado
session, a ChipScope MCP server for hardware debug, about 80 agent skills (Vivado, Vitis HLS,
Vitis and AI Engine, Vitis AI, embedded Linux, hardware debug) and a documentation search tool. The
search uses either AMD's hosted index or a downloadable local knowledge base: a multi-gigabyte
snapshot that runs in Docker with a vector database and an embedding model.

Geller started as a different take on the documentation part. It now also provides Ross's Vivado
tools through its own MCP server and ships Ross's Vivado and HLS skills (MIT-licensed by AMD),
adapted to that server and kept in step with Ross releases. Its documentation half was written for
people who want it to be:

- **Local and inspectable.** The index is one SQLite file built on your own machine. `geller
  status`, `geller doc UG901` and `geller catalog diff` show exactly which documents and versions
  are in it, and what changed after each AMD catalogue release.
- **Current on demand, not by snapshot.** `geller sync` updates its catalogue the way AMD's
  Documentation Navigator does ("Update Catalog"), then downloads only new or changed documents.
  It can keep older releases searchable too (for example 2025.2 alongside 2026.1).
- **Free of infrastructure.** No Docker, GPU, vector database or embedding server. It runs anywhere
  Python runs, including short-lived cloud sessions (`geller export` / `geller import`).
- **Built around error messages.** Message IDs (`[Synth 8-439]`), DRC and methodology checks
  (`TIMING-17`), Answer Record numbers and document IDs are indexed exactly. `geller explain
  vivado.log` turns a log into a short report keyed by message ID.
- **Made for Claude Code.** A bundled skill tells Claude when to look something up. Results are
  compact and cite their source down to the PDF page. Cheap Claude models (Haiku, optionally Sonnet)
  can rerank results and write cited answers on your own Claude subscription or API key.

| | AMD Ross | Geller |
|---|---|---|
| Scope | Assistant add-ons: live Vivado control, hardware debug, agent skills, documentation search | Documentation mirror and search; Vivado sessions; Ross's Vivado and HLS skills |
| Documentation index | AMD-hosted service, or a local snapshot package (Docker, vector database, embedding model) | One SQLite full-text index you build and update yourself |
| Staying current | Hosted index maintained by AMD; local package replaced with a newer snapshot | `geller sync`: DocNav catalogue update, then only changed documents |
| Drives Vivado | Yes (Vivado MCP server: local, SSH, LSF, GUI with VNC) | Yes (`geller serve`: local Tcl-mode sessions; GUI attach experimental) |
| Hardware debug | ChipScope MCP server (ILA, VIO, IBERT, DDRMC, NoC, PCIe) | Hardware Manager Tcl through `vivado_execute` only; no ChipScope tools |
| Runs on | An MCP-capable client; Docker for the local knowledge base | Python 3.11+; headless Chromium for Answer Records |
| Account | AMD account to download | None needed for anything indexed so far (`geller login` exists for gated material) |

The two can also be used together: Ross's MCP servers to drive the tools, and Geller for
documentation lookups.

Geller is an independent project. It is not affiliated with, endorsed by or supported by AMD.
AMD, Ross, Vivado, Vitis and Documentation Navigator are trademarks of Advanced Micro Devices, Inc.

## What it indexes

| Source | Content | Indexed in the first full sync (2026-10-12) | Default |
|---|---|---|---|
| `docs` | Every PDF in the DocNav catalogue (UG, PG, DS, XAPP, WP, ...), from download.amd.com | 1,715 of 1,727 documents, latest versions (12 PDFs missing from the CDN); 128,842 sections | on |
| `answers` | Answer Records and knowledge articles on adaptivesupport.amd.com | 17,587 English articles; 35,514 sections | on |
| `wiki` | The AMD Adaptive Computing wiki (xilinx-wiki.atlassian.net) | 1,417 pages; 18,479 sections | on |
| `portal` | docs.amd.com topic HTML for books the DocNav catalogue lacks or whose PDF is missing from download.amd.com, or that you want as HTML | 168 books; 16,580 sections | on |
| `pdfs` | Legacy docs.amd.com PDFs no longer in the DocNav catalogue | 287 documents in scope (not synced) | off |

The whole index is one SQLite file of about 650 MB. The first sync took about 7 hours, almost all
of it Answer Records (each page is rendered in a headless browser); later syncs fetch only what
changed.

## Install

Python 3.11 or newer.

```bash
git clone https://github.com/CodeWarrior1241/Xilinx_Document_Tracker.git geller && cd geller
uv tool install '.[browser]'        # or: pip install '.[browser]'
python -m playwright install chromium   # headless browser for Answer Records and login
```

Add `api` to the extras (`'.[browser,api]'`) to use an Anthropic API key instead of the Claude
Code CLI.

## Quick start

```bash
geller init                      # data directory + config template
geller catalog update            # DocNav's "Update Catalog" (sync also does this first)
geller sync --plan               # what would be fetched (fetches no documents)
geller sync --source wiki        # small source first (~10 min)
geller sync --source docs --ids UG901,UG903,UG949,UG906    # just the books you use most
geller sync                      # everything; ~10 h the first time, resumable, incremental after
geller catalog diff              # after a catalogue update: what AMD added, revised or removed

geller lookup "Synth 8-6859"
geller search "set_max_delay -datapath_only clock domain crossing"
geller explain path/to/vivado.log --warnings
geller show 1234                 # full text of a result (#1234)
geller status
```

Ctrl-C is safe at any point: every document is committed as soon as it is fetched, and the next
`sync` continues from there.

## Commands

| Command | What it does |
|---|---|
| `catalog update\|status\|diff\|revert\|reset` | Manage the DocNav catalogue the way DocNav's catalogue manager does: update (conditional download, previous copy kept), what changed, revert, or reset to the catalogue installed with DocNav |
| `catalog app [--dry-run\|--restore\|--backups]` | Keep the DocNav application's own catalogue in step with Geller's (also automatic after each catalogue update); backs up DocNav's files first, and `--restore` undoes it |
| `sync [--source S] [--plan] [--ids A,B] [--limit N] [--revalidate]` | Update the DocNav catalogue, then fetch new or changed documents and retire superseded ones; `--revalidate` re-checks unchanged PDFs with cheap conditional requests |
| `update` | `sync`, then `enrich` new sections within the per-run budget |
| `lookup ID` | Exact lookup: tool message (`Synth 8-439`), check (`TIMING-17`), AR (`66780`), KB (`000035326`), document (`UG901`) |
| `search QUERY [--expand] [--rerank]` | Ranked sections with document, path, release, URL and snippet |
| `explain LOGFILE [--warnings]` | Groups a Vivado/Vitis log's ERROR and CRITICAL WARNING lines by message ID and looks each one up |
| `ask QUESTION [--model strong]` | A short answer with citations, written by Haiku (or Sonnet) from retrieved sections |
| `show ID [--neighbors N]` | Full text of a section |
| `doc ID [--toc]` | Indexed versions and table of contents of a document |
| `enrich [--limit N] [--sections FILE]` | Haiku writes keywords, questions and symptom phrases for new sections (or only the listed ones) |
| `eval GOLDEN [--configs all] [--pool-out FILE]` | Retrieval quality (hit@k, MRR) against a golden question set, per retrieval leg ([eval/golden.toml](eval/golden.toml)) |
| `login` / `logout` | Sign in to the AMD support site in a browser window and save the session |
| `export PATH` / `import SRC` | Move the whole index as one `.tar.gz` |
| `skill install [--project DIR]` | Install the Claude Code skill |
| `serve` | MCP server over stdio: Vivado tools with Ross's names, plus `vivado_doc_search`, `geller_lookup`, `geller_explain_log` |
| `vivado start\|run\|source\|status\|messages\|history\|list\|stop\|cleanup\|env\|versions\|attach-script` | The same Vivado sessions from the shell ([Driving Vivado](#driving-vivado)) |
| `ross install --project . --mcp` | Turn the AMD Ross skills shipped with Geller on in a project: skills, MCP registration, git exclude ([Driving Vivado](#driving-vivado)) |
| `ross status\|import` | Which Ross release is shipped and whether a newer one exists; maintainers import a new Ross release |
| `status`, `prune`, `index`, `config` | Housekeeping |

Every query command takes `--format text|md|json` and `--max-chars N`. Filters: `--release 2025.2`,
`--doc UG903`, `--source answers`, `--type "Product Guide"`, `--all-versions`.

## Models and cost

Claude has no embeddings API, so Geller does not use vectors. Exact message IDs and full-text
search do the matching, and cheap Claude models help in three optional ways: Haiku can write the
keywords, questions and error symptoms each section answers (`enrich`), rewrite a query into
keyword queries (`--expand`), or reorder the top 20 results (`--rerank`).

The first evaluation ([Retrieval quality](#retrieval-quality)) found reranking the most useful
of the three, especially for pasted error messages. Enrichment, as its prompt stands, lowered the
quality of the first result while slightly improving the top 10, so it is not worth running over
the whole corpus yet. Search, lookup and log triage need no model at all.

| Backend | How | Billing |
|---|---|---|
| `cli` (default if Claude Code is installed) | `claude -p` with tools and extended thinking off | Your Claude Max/Pro subscription usage |
| `api` | Anthropic Python SDK; `enrich --batch` uses Message Batches at half price | API key or `ant auth` profile |
| `packets` | `enrich --export` / `--import`: a Claude Code session does the work with a Haiku subagent | The calling session |
| `none` | Search, lookup and explain only | Free |

Measured on 2026-10-08: about 195 output tokens per enriched section, about 12 s per 6-section
call. Enriching all 199,415 sections of the first full sync would cost at most about $305 at API
list prices ($150 batched); Answer Records alone about $55. Enrichment is capped per run
(`enrich.per_run_limit`). The `cli` backend turns Claude Code's extended thinking off: with it
on, the same enrichment call produced about 50 times the output tokens.

## Using it from Claude Code

```bash
geller skill install             # ~/.claude/skills/geller/SKILL.md
```

Reload the VS Code window (or start a new Claude Code session). The skill tells Claude to run
`geller lookup` or `geller explain` when it meets a Vivado/Vitis message ID, an AR number or a log
file, to keep output compact with `--format md`, and to cite the returned URLs. Lookups cost no
model tokens on Geller's side.

### In Claude Code on the web

Install Geller in the session (a `SessionStart` hook works), allow network access to
`www.xilinx.com`, `download.amd.com`, `adaptivesupport.amd.com` and `xilinx-wiki.atlassian.net`,
and either sync there
or restore a prepared index with `geller import <url-or-path>`. Point `GELLER_HOME` inside the
workspace if the index should persist with the checkout. Use the `packets` backend for enrichment
there.

## Driving Vivado

`geller serve` is an MCP server whose Vivado tools have the names and parameters of AMD Ross's
Vivado MCP server, so Ross's skills work with it unchanged:

| Tool | Does |
|---|---|
| `vivado_start` / `vivado_stop` | Launch Vivado in Tcl mode in a working directory, kept open between commands; exit it (or detach) |
| `vivado_execute` | Run Tcl; returns the result, the messages the command produced (grouped by ID) and its log output. Long commands return "still running" and their result arrives through `vivado_status` |
| `vivado_status` | Session state, run progress (`launch_runs`), reset or relaunch a run |
| `vivado_log_messages`, `vivado_history`, `vivado_list_sessions`, `vivado_connect`, `vivado_cleanup` | Messages in the session log, command history, sessions, reattach, housekeeping |
| `vivado_doc_search`, `geller_lookup`, `geller_explain_log` | Geller's documentation index |

Not provided: Ross's `vivado_display`, `vivado_lsf`, `vivado_ssh`, `vivado_todos` and the ChipScope
server's tools. Hardware Manager work goes through `vivado_execute` Tcl.

Turn them on in any project, whenever you want, with one command run in that project's directory:

```bash
geller ross install --project . --mcp
```

It does three things, each skipped if already done, so it is safe to re-run (for example after
Geller picks up a new Ross release):

1. copies Ross's Vivado and HLS skills into `./.claude/skills/`;
2. registers `geller serve` with Claude Code at local scope (this project only, private to you;
   nothing is written into the repository);
3. in a git repository, adds `/.claude/skills/` to `.git/info/exclude` so the skills stay out of
   `git status` (the tracked `.gitignore` is not touched).

Reload the VS Code window or start a new session afterwards. To turn them off again, delete
`.claude/skills/` and run `claude mcp remove --scope local geller` in that project. Without `--mcp`,
only step 1 runs. `geller ross install --mcp` without `--project` installs into `~/.claude/skills`
and registers the server at user scope, for every project. `--families vivado` limits the
skills to one family.

Set `[vivado] roots` in `config.toml` to where Vivado is installed (`<root>/<version>/Vivado/bin/vivado`
or `<root>/Vivado/<version>/bin/vivado`); `geller vivado versions` lists what it finds. The same
sessions work from the shell:

```bash
geller vivado start --version 2025.2 --dir ~/proj   # prints the session ID
geller vivado run 'open_project top.xpr; launch_runs synth_1 -jobs 8'
geller vivado run 'wait_on_run synth_1' --timeout 60
geller vivado status runs
geller vivado messages errors
geller vivado stop
```

How it works: Vivado sources a small Tcl script ([bootstrap.tcl](src/geller/vivado/bootstrap.tcl))
that listens on 127.0.0.1 with a per-session token; Geller sends each command over that socket and
reads its output from the session's `vivado.log`. Session files live in `$GELLER_HOME/sessions/`.
`geller vivado attach-script` prints a line to paste into an open Vivado's Tcl console so a session
you started yourself can be used (experimental).

### Ross skills in Geller

[src/geller/ross/](src/geller/ross/) holds Ross's Vivado and HLS skills plus `hw-ila-debug` and
`hw-vio-debug`, from the Ross release named in its `manifest.json`. They are AMD's, under the MIT
licence in that folder; [NOTICE.md](src/geller/ross/NOTICE.md) lists the two changes Geller makes to
each `SKILL.md` (front-matter `allowed-tools` removed so Claude Code asks before running Tcl; a note
on which tools Geller provides). Maintainers follow Ross releases with:

```bash
geller ross status                    # vendored tag vs the latest upstream tag
geller ross import --tag 2026.12.1    # fetch, adapt, and print what changed upstream
.venv/bin/python -m pytest
geller ross install --project . --mcp # then, in each project that uses the skills
```

The import report lists skills added, removed and updated, and any new Ross tool the skills name
that Geller does not provide. A project has Geller's Ross skills if its `.claude/skills/` contains
`.geller-ross.json`; re-running the install there replaces them with the new release and removes
skills Ross dropped.

## Signing in

Everything Geller indexes was reachable without an account when it was built. `geller login`
exists for account-gated material. It opens a browser window at AMD's sign-in page (SAML single
sign-on, often with MFA) and saves the resulting session cookies to
`$GELLER_HOME/auth/state.json` (mode 0600). Your password is never stored. Without a display, sign
in on another machine and use `geller login --import-state FILE`.

## Configuration

`geller config init` writes `$GELLER_HOME/config.toml` (default `~/.local/share/geller`). The most
useful keys:

```toml
[general]
contact = "you@example.com"      # added to the User-Agent; please set it

[docnav]
update_before_sync = true        # "Update Catalog" before every sync
install_dir = "/tools/Xilinx/DocNav"   # for `geller catalog reset` (auto-detected if omitted)

[docs]
releases = ["latest", "2025.2"]  # also mirror the 2025.2 versions
include_types = ["User Guide", "Product Guide", "Methodology Guide", "Data Sheet"]

[portal]
enabled = true                   # books the DocNav catalogue lacks or has no PDF for, as HTML (default)
ids = ["UG835"]                  # and these too, for their tables and code

[answers]
language = "en_US"               # or "ja", "zh_CN"

[enrich]
per_run_limit = 300
```

### Keeping the index on another disk

Everything Geller stores lives in one directory, `$GELLER_HOME`. To keep it off the system disk,
either set the variable in your shell profile:

```bash
export GELLER_HOME=/data/geller
```

or move the directory and leave a symlink. The symlink also works for programs that do not read
your shell profile, such as Claude Code running the Geller skill:

```bash
mv ~/.local/share/geller /data/geller        # while no geller command is running
ln -s /data/geller ~/.local/share/geller
```

If that disk is not mounted, Geller stops with an error instead of starting a new, empty index on
the system disk.

A long sync also writes temporary files (the headless browser's profile, model working
directories) to `$TMPDIR`. To move those as well, set `TMPDIR` for the sync and update the
catalogue separately:

```bash
geller catalog update
mkdir -p /data/geller/tmp                    # Python ignores a TMPDIR that does not exist
TMPDIR=/data/geller/tmp geller sync --no-catalog-update
```

Run `catalog update` without the override. Before it writes to DocNav's files, Geller checks for
DocNav's lock file in the temporary directory, and DocNav started from your desktop keeps that file
in the default one.

## Responsible use

- AMD's documentation is copyrighted, and AMD's site terms allow personal use. Geller builds a
  private mirror for your own use, like DocNav's local library. Do not publish or share the
  database. This repository contains no AMD documentation; the only AMD material in it is Ross's
  MIT-licensed skills in `src/geller/ross/`, with AMD's licence and notice.
- Documents come through the channel DocNav itself uses: the catalogue files DocNav downloads for
  "Update Catalog" and the PDFs on `download.amd.com/docnav/`. Geller downloads each version
  once, rate-limits itself, and identifies itself with a User-Agent carrying your contact address.
- The `portal` source and the opt-in `pdfs` source call docs.amd.com's API, which its
  `robots.txt` does not list as allowed. `portal` is on by default, but only for books the DocNav
  catalogue lacks and for catalogue books whose PDF download.amd.com no longer serves (a dozen on
  2026-10-12). Set `[portal] enabled = false` to avoid it.
- adaptivesupport.amd.com's `robots.txt` allows all paths; the wiki is a public Confluence space
  read through its REST API.

## How it works

**Sync.** `geller sync` first updates the DocNav catalogue (`xdocs.xml`, `documentation.xml` and
`xhubs.xml` from www.xilinx.com, which redirects to download.amd.com), then for each source lists
what exists, compares it with the index by a change key (catalogue revision, page `lastmod`,
wiki version) and fetches only new or changed items:

| Source | Discovered from | Fetched from |
|---|---|---|
| `docs` | the DocNav catalogue | `download.amd.com/docnav/documents/*.pdf`, split along the PDF bookmarks, with page numbers |
| `answers` | `adaptivesupport.amd.com/s/sitemap.xml` | each article, rendered in headless Chromium, read field by field (Description, Solution, ...) |
| `wiki` | Confluence REST search on xilinx-wiki.atlassian.net | each page's HTML, split at headings |
| `portal`, `pdfs` | `docs.amd.com/api/khub/maps` and search | topic HTML or PDF content from the same API |

Every item is committed as soon as it is parsed, so a sync can stop and resume at any point.
Superseded document versions are kept but hidden unless asked for (`--all-versions`, `--release`).

**Index.** One SQLite file. An FTS5 table holds each section's title, breadcrumb path,
identifiers, model keywords and body; a separate identifier index maps every message ID
(`[Synth 8-6859]`), check (`TIMING-17`), Answer Record and KB number and document ID to the
sections that mention it. Sources run as separate processes against the same file (SQLite WAL
mode), one per host.

**Search.** The identifier index and a BM25 query (column weights: title 6, path 3,
identifiers 10, keywords 0.25, body 1) each produce a ranked list; reciprocal-rank fusion merges
them, and a coverage floor drops hits that contain too few of the query's words (identifier
matches always pass). `--expand` adds Haiku-written keyword queries to the fusion; `--rerank` has
Haiku reorder the top 20. Claude has no embeddings API, so there is no vector leg.

## Retrieval quality

`geller eval GOLDEN` measures retrieval against a golden question set: hit@1, hit@5, hit@10 and
MRR, overall and per kind of question, for cumulative configurations (`bm25`, then `ids`,
`enrich`, `expand` and `rerank`). Relevant sections are given as anchors (document ID plus a
section-title pattern, an Answer Record URL, or a message ID the section must contain) and
resolved against the index, so every configuration is scored against the same sections.
`--pool-out` with `geller enrich --sections` enriches exactly the evaluated sections, and
`--rescore` re-scores saved results after the answer lists change.

The first evaluation (October 2026, about 200,000 sections, 106 questions; answer lists completed
by blind pooled judging of every configuration's top 10):

| Question kind | Default search (no model) | With `--rerank` |
|---|---|---|
| How-to and wiki questions (45) | right section in the top 5 for 91%, first for 67% | first for 71 to 82% |
| Pasted error messages (40; only sections that explain the message count) | in the top 5 for 50%, first for 18% | in the top 5 for 73%, first for 55% |

Default-search figures are for the current settings. The rerank figures come from the October
runs, made before the keyword weight was lowered, and use one Haiku call (about 10 s) per query.

- Only 13 of 39 message IDs taken from real Vivado and Vitis HLS runs appear anywhere in AMD's
  documents, Answer Records or wiki, so exact-ID lookup often has nothing to find; the message
  text and the guides have to carry those.
- Haiku keyword enrichment trades first-result precision for top-10 recall, so the keyword column
  is weighted low (0.25) and enrichment is not recommended over the whole corpus yet.
- In Claude Code, Claude reads the top results itself, which acts as a reranker at no extra cost.

## Status and limits

Every source and command has run against the live sites, and a full first sync has been indexed
and evaluated. Not yet verified:

- a real AMD sign-in (`geller login`): everything indexed so far is public, so no credentials
  were used; the interactive path only waits for you to finish signing in
- the `api` backend and `enrich --batch` against a live API key (unit-tested for request shape only)
- the `packets` workflow driven by a real Claude Code Haiku subagent
- Vivado sessions: verified with Vivado 2025.2 and 2026.1 in Tcl mode (start, Tcl results and
  errors, message capture, `launch_runs`/`wait_on_run` with "still running" and the result
  through `vivado_status`, run status from disk while Vivado is busy, stop). GUI mode
  (`gui_mode`, `attach-script` in a GUI) is not verified. Of the Ross skills, only
  `vivado-rtl-lint` has been run end to end in Claude Code through `geller serve` (Ross's
  multi-violation example: Vivado reported 10 lint messages over 8 rules, and its re-lint of the
  proposed fix reported none); the other 34 have not been run
- hardware: no Ross hardware-debug skill has been run against a board

Known gaps: a dozen catalogue PDFs are missing from download.amd.com (the `portal` source fills
most of them); Answer Records quote many messages in logs about unrelated problems, so an exact
match is not always an answer; and the community forums, where many undocumented message IDs are
discussed, are not indexed.

## Development

```bash
uv venv && uv pip install -e '.[all,dev]'
.venv/bin/python -m pytest
```

## Licence

MIT. See [LICENSE](LICENSE).
