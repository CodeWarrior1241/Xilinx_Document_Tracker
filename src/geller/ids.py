"""Identifier extraction: the exact-match half of retrieval.

Most questions an FPGA engineer brings start from an identifier: a tool message ID
(`[Synth 8-10021]`), a DRC or methodology check (`TIMING-17`), an Answer Record number, or a
document ID (`UG901`). Pulling these out at sync time and at query time lets an exact ID outrank
prose that merely shares words with it.

Normalized forms are lower-case and prefixed with their kind: `msg:synth 8-10021`,
`check:timing-17`, `ar:66780`, `kb:000035326`, `doc:ug901`.
"""

from __future__ import annotations

import re

# Bracketed tool messages, the form every Vivado/Vitis log uses: [Synth 8-10021], [HLS 200-1470],
# [IP_Flow 19-3664], [Shape Builder 18-119]. One or two words before the numeric pair.
_MSG_BRACKETED = re.compile(
    r"\[\s*([A-Za-z][A-Za-z_+]*(?:\s[A-Za-z][A-Za-z_]*)?)\s+(\d{1,3}-\d{1,6})\s*\]"
)

# Unbracketed mentions in prose ("see Synth 8-10021"), limited to known tool prefixes so that
# ordinary text such as "Figure 3-12" is not mistaken for a message ID.
_KNOWN_TOOLS = (
    "Synth|Vivado|Place|Route|Opt|Timing|Common|DRC|IP_Flow|Labtools|HDL|XSIM|VRFC|Netlist|"
    "Constraints|Project|Device|Power|Physopt|Pwropt|Designutils|Filemgmt|BD|Coretcl|Chipscope|"
    "Memdata|Runs|Mig|Board|Bitstream|Xicom|HLS|SYNCHK|XFORM|SCHED|BIND|RTGEN|IMPL|v\\+\\+|"
    "Vitis|AIE|Simulator|Hsi|Updatemem|Webtalk|Sim"
)
_MSG_PROSE = re.compile(rf"\b({_KNOWN_TOOLS})\s+(\d{{1,3}}-\d{{1,6}})\b", re.I)
_CANONICAL_TOOL = {t.replace("\\", "").lower(): t.replace("\\", "") for t in _KNOWN_TOOLS.split("|")}

# DRC / methodology / lint check IDs: TIMING-17, NSTD-1, UCIO-1, REQP-1839, LUTAR-1, CKLD-2.
_CHECK = re.compile(r"\b([A-Z]{3,10})-(\d{1,5})\b")
_CHECK_STOP = {
    "DDR", "LPDDR", "UTF", "ISO", "RFC", "SHA", "AES", "CRC", "USB", "PCI", "IEEE", "JESD", "AXI",
    "ARM", "GTY", "GTH", "GTX", "GTM", "GTP", "QSFP", "SFP", "SATA", "HDMI", "MIPI", "LVDS", "SSTL",
    "HSTL", "LVCMOS", "POD", "TCP", "UDP", "IPV", "HBM", "SOM", "FMC", "XPE", "PDM", "VCU", "RFSOC",
    "ACAP", "MPSOC", "PS", "PL", "TSN", "CAN", "SPI", "QSPI", "EMMC", "SD", "MAC", "PHY", "CPRI",
    "ORAN", "DOCSIS", "CHAPTER", "FIGURE", "TABLE", "EXAMPLE", "STEP", "PAGE", "REV", "VER",
}

# Answer Records: "AR# 66780", "AR 66780", "AR66780", and the "66780 - Title" form AR pages use.
_AR = re.compile(r"\bAR\s?#?\s?(\d{4,6})\b", re.I)
_AR_TITLE = re.compile(r"^\s*(\d{4,6})\s+-\s+\S")
# Salesforce knowledge article numbers: 000035326.
_KB = re.compile(r"\b(0000\d{5})\b")

# Document IDs: UG901, PG313, DS923, XAPP1234, WP123, AM011, XTP412, PB053, XD099.
_DOC = re.compile(r"\b(UG|PG|DS|XAPP|WP|AM|XTP|PB|XD|TB|DH)(\d{2,5})\b", re.I)


def extract(text: str) -> list[tuple[str, str]]:
    """Return de-duplicated (kind, normalized) identifiers found in `text`, in order."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(kind: str, norm: str) -> None:
        if norm not in seen:
            seen.add(norm)
            out.append((kind, norm))

    if not text:
        return out
    for m in _MSG_BRACKETED.finditer(text):
        add("msg", f"msg:{m.group(1).lower()} {m.group(2)}")
    for m in _MSG_PROSE.finditer(text):
        add("msg", f"msg:{m.group(1).lower()} {m.group(2)}")
    for m in _CHECK.finditer(text):
        prefix = m.group(1)
        if prefix in _CHECK_STOP:
            continue
        add("check", f"check:{prefix.lower()}-{m.group(2)}")
    for m in _AR.finditer(text):
        add("ar", f"ar:{int(m.group(1))}")
    m = _AR_TITLE.match(text)
    if m:
        add("ar", f"ar:{int(m.group(1))}")
    for m in _KB.finditer(text):
        add("kb", f"kb:{m.group(1)}")
    for m in _DOC.finditer(text):
        add("doc", f"doc:{m.group(1).lower()}{m.group(2)}")
    return out


def normalize_query_id(raw: str) -> list[str]:
    """Normalize a user-supplied identifier for `geller lookup`.

    Accepts "[Synth 8-10021]", "Synth 8-10021", "TIMING-17", "AR# 66780", "66780",
    "000035326", "UG901". A bare 4-6 digit number is treated as an AR number.
    """
    raw = raw.strip()
    found = [norm for _, norm in extract(raw)]
    if not found:
        bare = re.fullmatch(r"#?\s*(\d{4,6})", raw)
        if bare:
            found.append(f"ar:{int(bare.group(1))}")
    if not found:
        # Unknown tool word but message-shaped: "Foo 12-345".
        m = re.fullmatch(r"\[?\s*([A-Za-z][A-Za-z_+]*(?:\s[A-Za-z][A-Za-z_]*)?)\s+(\d{1,3}-\d{1,6})\s*\]?", raw)
        if m:
            found.append(f"msg:{m.group(1).lower()} {m.group(2)}")
    return found


def display(norm: str) -> str:
    """Human form of a normalized ID: msg:synth 8-10021 -> [Synth 8-10021]."""
    kind, _, val = norm.partition(":")
    if kind == "msg":
        tool, _, num = val.rpartition(" ")
        return f"[{_CANONICAL_TOOL.get(tool, tool.title())} {num}]"
    if kind == "check":
        return val.upper()
    if kind == "ar":
        return f"AR# {val}"
    if kind == "doc":
        return val.upper()
    return val
