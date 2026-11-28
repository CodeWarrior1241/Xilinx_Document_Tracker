# AMD Ross skills in Geller

The skills in `skills/` come from AMD Ross, https://github.com/Xilinx/ross-ai-assistant.git, tag 2026.11.1
(commit ec5d8a8c96d09745639c2b4ce9917022b990a9a2), imported 2026-11-28 with `geller ross import`.
They are Copyright (C) 2026 Advanced Micro Devices, Inc. and distributed under the MIT licence in
`LICENSE` (copied unchanged from that repository). `UPSTREAM_CHANGELOG.md` is Ross's changelog.

Selection: families vivado, hls; also
hw-ila-debug, hw-vio-debug.

Changes made by Geller, to `SKILL.md` files only:

1. The `allowed-tools` front-matter key is removed, so Claude Code's normal permission prompts
   apply to the tools a skill uses.
2. A note between `<!-- geller-adaptation: begin -->` and `<!-- geller-adaptation: end -->` is inserted after the front matter of skills
   that name Ross MCP tools. It says which tools Geller's MCP server provides and which it does
   not.

Everything else is as published by AMD. Geller is not affiliated with or endorsed by AMD.
