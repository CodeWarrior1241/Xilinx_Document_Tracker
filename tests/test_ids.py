from geller import ids


def norms(text):
    return [n for _, n in ids.extract(text)]


def test_bracketed_messages():
    got = norms("ERROR: [Synth 8-10021] x ; CRITICAL WARNING: [IP_Flow 19-3664] y ; [HLS 200-1470] z")
    assert "msg:synth 8-10021" in got
    assert "msg:ip_flow 19-3664" in got
    assert "msg:hls 200-1470" in got


def test_two_word_tool():
    assert "msg:shape builder 18-119" in norms("WARNING: [Shape Builder 18-119] Failed")


def test_prose_message_needs_known_tool():
    assert "msg:place 30-574" in norms("See Place 30-574 for details")
    assert not [n for n in norms("Figure 3-12 shows") if n.startswith("msg:")]


def test_checks_and_stoplist():
    got = norms("TIMING-17 and NSTD-1 but not DDR4-2400 or AXI-4 or PCIE-3")
    assert "check:timing-17" in got
    assert "check:nstd-1" in got
    assert not any("ddr" in n or "axi" in n for n in got)


def test_answer_records_and_kb():
    got = norms("Refer to AR# 66780 and AR66781; article 000035326")
    assert "ar:66780" in got and "ar:66781" in got and "kb:000035326" in got
    assert "ar:66780" in norms("66780 - AXI SmartConnect - Release Notes")


def test_doc_ids():
    got = norms("as described in UG901 and pg313, also XAPP1234")
    assert {"doc:ug901", "doc:pg313", "doc:xapp1234"} <= set(got)


def test_normalize_query_id():
    assert ids.normalize_query_id("[Synth 8-10021]") == ["msg:synth 8-10021"]
    assert ids.normalize_query_id("66780") == ["ar:66780"]
    assert ids.normalize_query_id("UG949") == ["doc:ug949"]
    assert ids.normalize_query_id("Foo 12-345") == ["msg:foo 12-345"]


def test_display_roundtrip():
    assert ids.display("msg:synth 8-10021") == "[Synth 8-10021]"
    assert ids.display("msg:drc 23-20") == "[DRC 23-20]"
    assert ids.display("msg:ip_flow 19-3664") == "[IP_Flow 19-3664]"
    assert ids.display("check:timing-17") == "TIMING-17"
    assert ids.display("doc:ug901") == "UG901"
