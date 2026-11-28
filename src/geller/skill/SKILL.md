---
name: geller
description: Look up AMD/Xilinx documentation, Answer Records and wiki pages from a local index with the `geller` CLI. Use whenever you meet a Vivado, Vitis, Vitis HLS, PetaLinux or AMD FPGA/SoC error or warning (for example "[Synth 8-10021]", "[Place 30-574]", "[DRC NSTD-1]", "TIMING-17", "[HLS 200-1470]"), an Answer Record or KB number (AR# 66780, 000035326), a document ID (UG901, PG313, DS923), a Vivado/Vitis log file to triage, or a question about AMD tool behaviour, Tcl commands, constraints, IP configuration or device features. Prefer it over web searches and over reading PDFs.
---

# Geller: AMD/Xilinx documentation lookups

`geller` searches a local SQLite index of AMD's documentation (every PDF in the Documentation
Navigator catalogue, plus docs.amd.com pages for books it lacks), Answer Records and the AMD
Adaptive Computing wiki. Lookups cost no model tokens on the Geller side; you only read the
compact results. Always pass `--format md` and keep `--max-chars` modest.

## Which command to run

| You have | Run |
|---|---|
| A message ID, check ID, AR/KB number or document ID | `geller lookup "Synth 8-10021" --format md` |
| A log file (vivado.log, runme.log, vitis_hls.log, a .rpt with messages) | `geller explain path/to/vivado.log --format md --max-chars 8000` |
| Error text without an ID, or a how-to question | `geller search "clock domain crossing set_max_delay -datapath_only" --format md` |
| A result whose snippet is not enough | `geller show 12345 --format md --max-chars 6000` (the `#id` from a result) |
| A broad question where a short cited summary is enough | `geller ask "how do I fix hold violations on a CDC path?" --format md` (costs one cheap model call) |
| Which document versions are indexed | `geller doc UG949 --format md` |

Useful filters on `search`, `lookup` and `explain`: `--release 2025.2` (match the user's Vivado
version when it is not the latest), `--doc UG903`, `--source answers` (Answer Records only),
`--type "Product Guide"`, `-k 5`.

When Geller's MCP server is connected (`geller serve`, tools prefixed `mcp__geller__`), the same
lookups are tools: `vivado_doc_search`, `geller_lookup`, `geller_explain_log`. Its `vivado_*` tools
run Vivado itself (start a session, execute Tcl, read messages); the Ross skills Geller installs
use them. To turn those skills (Vivado and Vitis HLS workflows) on in a project when the user asks,
run `geller ross install --project <dir> --mcp`; it is safe to re-run, and the user has to reload
the window or start a new session before the skills and tools appear.

## Working rules

1. Start with `lookup` or `explain` when an identifier exists; exact IDs beat free-text search.
2. Read snippets first. Open full text with `show` only for the one or two sections you will
   actually use.
3. Cite what you use: every result carries a URL (an AMD PDF link with the page number, e.g.
   `UG901_2026.1_English.pdf#page=47`, an Answer Record, or a wiki page). Give the document ID
   and page, and mention the release when it matters (a 2026.1 user guide may differ from the
   user's 2025.2).
4. If nothing useful comes back, say so, then try `geller search` with the message text stripped
   of instance names, or `--all-versions`. Do not invent documentation content.
5. Check freshness with `geller status --format md` if the answer depends on recent releases; it
   shows the last sync and the DocNav catalogue release the documents come from. Ask the user
   before running `geller sync` or `geller update`: a full sync takes hours, and enrichment spends
   their Claude usage. Cheap checks: `geller catalog update` then `geller catalog diff` (what AMD
   changed), and a targeted refresh, `geller sync --source docs --ids UG901,UG903`.
6. `ask` and `search --expand/--rerank` call a model (Haiku by default). Use them only when
   plain `search` is not enough.

## If Geller is not installed or the index is empty

- `geller: command not found` → tell the user; it installs with
  `pip install 'geller[browser]'` (or `uv tool install`) from
  https://github.com/CodeWarrior1241/Xilinx_Document_Tracker.
- `geller status` shows zero sections → the index has not been built; suggest
  `geller sync --plan`, then `geller sync`, or `geller import <bundle>` if they keep a prepared
  index.

## Enrichment packets (only when the user asks you to enrich the index)

When Geller cannot call a model itself (for example in Claude Code on the web), it can hand the
work to you:

1. `geller enrich --export /tmp/geller-packets.jsonl --limit 60`
2. For each line of that file, use a Haiku subagent: give it the packet's `system` text as its
   instructions and the packet's `prompt` as the task, and collect its JSON reply.
3. Write one line per packet to `/tmp/geller-results.jsonl`:
   `{"packet_id": "<id>", "output": <the JSON reply>, "model": "claude-haiku-4-5"}`
4. `geller enrich --import /tmp/geller-results.jsonl --packets /tmp/geller-packets.jsonl`
