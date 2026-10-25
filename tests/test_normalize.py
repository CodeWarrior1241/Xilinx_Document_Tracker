from geller.normalize import html_to_text, split_by_headings, split_long

DITA = """
<div class="body conbody">
  <p class="p">The <span class="keyword">AMD Vivado™ </span> IDE includes synthesis.</p>
  <ul class="ul"><li class="li">Configure runs</li><li class="li">Launch <code>synth_1</code>
    <ul><li>nested item</li></ul></li></ul>
  <table><tr><th>Option</th><th>Default</th></tr><tr><td>-flatten_hierarchy</td><td>rebuilt</td></tr></table>
  <pre class="pre codeblock">set_property STEPS.SYNTH_DESIGN.ARGS.FLATTEN_HIERARCHY none [get_runs synth_1]
  report_timing_summary</pre>
  <script>alert(1)</script>
</div>
"""


def test_dita_to_text():
    t = html_to_text(DITA)
    assert "The AMD Vivado™ IDE includes synthesis." in t
    assert "- Configure runs" in t
    assert "- Launch synth_1" in t
    assert "  - nested item" in t
    assert "| Option | Default |" in t and "|---|---|" in t and "| -flatten_hierarchy | rebuilt |" in t
    assert "```\nset_property STEPS.SYNTH_DESIGN.ARGS.FLATTEN_HIERARCHY none [get_runs synth_1]" in t
    assert "  report_timing_summary" in t  # code indentation preserved
    assert "alert" not in t


def test_headings_split():
    t = html_to_text("<h1>Top</h1><p>intro</p><h2>Part A</h2><p>alpha</p><h3>Sub</h3><p>beta</p>")
    secs = split_by_headings(t, "Page")
    assert secs == [("Top", "intro"), ("Part A", "alpha"), ("Sub", "beta")]


def test_split_long():
    text = "\n\n".join(f"para {i} " + "x" * 90 for i in range(20))
    chunks = split_long(text, 500)
    assert all(len(c) <= 500 for c in chunks)
    assert "".join(chunks).replace("\n", "") == text.replace("\n", "")
