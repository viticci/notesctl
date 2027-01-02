import pytest

from notesctl.markdown_html import FORMAT_WARNING, START_WARNING, markdown_below_title, markdown_to_html


@pytest.mark.parametrize(
    ("markdown", "expected"),
    [
        ("# Title\n\nBody\nNext", "\nBody\nNext"),
        ("# Title\r\n\r\nBody\r\nNext", "\nBody\r\nNext"),
        ("# Title\r\rBody\rNext", "\nBody\rNext"),
        ("# Title\n   \nBody", "\nBody"),
        ("# Title\nBody", "\nBody"),
        ("# Title\n\n  \nBody", "\n\nBody"),
        ("# Title", ""),
        ("# Title\n\n", ""),
        ("", ""),
        ("Body", "\nBody"),
        ("\n\n    code", "\n    code"),
    ],
)
def test_one_blank_line_separates_the_title_from_the_body(markdown, expected):
    assert markdown_below_title(markdown, "Title") == expected


@pytest.mark.parametrize("heading", ["# Different", "# title", "# Title ", "#  Title", " # Title", "## Title"])
def test_only_the_exact_title_heading_is_dropped(heading):
    # Title matching is case-sensitive and whitespace-sensitive. Only an exact
    # H1 on the first line is the title that Notes will add separately.
    assert markdown_below_title(f"{heading}\n\nBody", "Title") == f"\n{heading}\n\nBody"


def test_heading_and_paragraph():
    html = markdown_to_html("# Title\n\nBody text")
    assert "<h1>Title</h1>" in html
    assert "<p>Body text</p>" in html


def test_bold_italic_code_link():
    html = markdown_to_html("**bold** *italic* `code` [t](https://x.com)")
    assert "<b>bold</b>" in html
    assert "<i>italic</i>" in html
    assert "<code>code</code>" in html
    assert '<a href="https://x.com">t</a>' in html


def test_bulleted_and_numbered_lists():
    html = markdown_to_html("- a\n- b\n\n1. one\n2. two")
    assert html.count("<ul>") == 1
    assert html.count("<ol>") == 1
    assert "<li>a</li>" in html
    assert "<li>one</li>" in html


def test_checklist_boxes():
    html = markdown_to_html("- [ ] todo\n- [x] done")
    assert "\u2610 todo" in html
    assert "\u2611 done" in html


def test_blockquote_and_escape():
    html = markdown_to_html("> quote <script>\n\nplain & <b>")
    assert "<blockquote>quote &lt;script&gt;</blockquote>" in html
    assert "plain &amp; &lt;b&gt;" in html


def test_headings_close_open_lists():
    html = markdown_to_html("- a\n# H\n- b")
    # list closed before heading, reopened after
    assert html.index("</ul>") < html.index("<h1>H</h1>")
    assert html.count("<ul>") == 2


def test_link_url_is_escaped_exactly_once():
    html = markdown_to_html("[q](https://e.com/?a=1&b=2) and [s](https://e.com/a\"b)")
    assert '<a href="https://e.com/?a=1&amp;b=2">q</a>' in html
    assert '<a href="https://e.com/a&quot;b">s</a>' in html
    assert "&amp;amp;" not in html


def test_link_url_keeps_one_level_of_balanced_parentheses():
    html = markdown_to_html("[Mercury](https://en.wikipedia.org/wiki/Mercury_(planet)) orbits")
    assert '<a href="https://en.wikipedia.org/wiki/Mercury_(planet)">Mercury</a> orbits' in html
    assert "</a>)" not in html


def test_emphasis_never_reaches_inside_link_urls_or_code_spans():
    html = markdown_to_html(
        "[x](https://e.com/a*b*c) and [y](https://e.com/~~z~~/**w**) "
        "`rm *.tmp *.bak` `a*b*c`"
    )
    assert '<a href="https://e.com/a*b*c">x</a>' in html
    assert '<a href="https://e.com/~~z~~/**w**">y</a>' in html
    assert "<code>rm *.tmp *.bak</code>" in html
    assert "<code>a*b*c</code>" in html
    for tag in ("<i>", "<b>", "<s>"):
        assert tag not in html


def test_image_becomes_a_link_without_a_stray_bang():
    # Template exports write attachments as ![alt](path); importing one back
    # must not leave a literal "!" in the note.
    html = markdown_to_html("See ![Diagram](assets/d.png). Wow! [x](https://e.com)")
    assert html == (
        '<p>See Diagram (assets/d.png). '
        'Wow! <a href="https://e.com">x</a></p>'
    )


def test_fenced_code_stays_literal():
    # NotesCTL's own Markdown export fences code; importing it back must not
    # turn a shell comment into a heading or a glob into italics.
    html = markdown_to_html(
        "Setup:\n\n```sh\n# install\n- not a list\nrm *.tmp *.bak <b>\n\n  kept\n```\n\n**after**\n"
    )
    assert html == (
        "<p>Setup:</p><div><br></div>"
        "<pre># install<br>- not a list<br>rm *.tmp *.bak &lt;b&gt;<br><br>  kept</pre><div><br></div>"
        "<p><b>after</b></p>"
    )


def test_fence_closes_only_on_its_own_marker_and_an_open_fence_runs_to_the_end():
    assert markdown_to_html("~~~\n```\ncode\n~~~~\nafter") == (
        "<pre>```<br>code</pre><p>after</p>"
    )
    assert markdown_to_html("- item\n```\n# open") == (
        "<ul><li>item</li></ul><pre># open</pre>"
    )
    # A backtick run with more backticks after it is an inline span, not a fence.
    assert markdown_to_html("```x``` y") == "<p>``<code>x</code>`` y</p>"
    # NUL never reaches Notes, inside a fence or out.
    assert markdown_to_html("```\na\x00b\n```") == "<pre>a\ufffdb</pre>"


def test_link_label_and_surrounding_emphasis_still_render():
    html = markdown_to_html("**see [the `docs` *now*](https://e.com/?a&b)** & `<b>`")
    assert (
        '<b>see <a href="https://e.com/?a&amp;b">the <code>docs</code> <i>now</i></a></b>'
        in html
    )
    assert "&amp; <code>&lt;b&gt;</code>" in html


def test_long_run_of_open_brackets_converts_in_linear_time():
    import time

    # 100,000 brackets took about 19 s with the old label pattern.
    started = time.perf_counter()
    html = markdown_to_html("[" * 100_000 + "[link](https://example.com)")
    assert time.perf_counter() - started < 2
    assert html.endswith('<a href="https://example.com">link</a></p>')


def test_links_to_schemes_notes_may_not_use_stay_plain_text():
    out = markdown_to_html("[Run](shortcuts://run-shortcut?name=x) [Mount](smb://h/s) [Site](https://example.com)")
    assert 'href="shortcuts:' not in out and 'href="smb:' not in out
    assert "Run (shortcuts://run-shortcut?name=x)" in out
    assert '<a href="https://example.com">Site</a>' in out


def test_nested_lists_keep_their_levels_and_mixed_styles():
    html = markdown_to_html("- one\n  - two\n    1. three\n- four\n\n1. first\n\n   - inside\n2. second")
    assert html == (
        "<ul><li>one<ul><li>two<ol><li>three</li></ol></li></ul></li><li>four</li></ul><div><br></div>"
        "<ol><li>first<ul><li>inside</li></ul></li><li>second</li></ol>"
    )


def test_wrapped_list_items_stay_in_their_item():
    html = markdown_to_html("- Parent  \n  description\n  - Child\n    wraps\n- Other")
    assert html == "<ul><li>Parent<br>description<ul><li>Child wraps</li></ul></li><li>Other</li></ul>"


def test_tables_keep_their_cells():
    html = markdown_to_html("| Item | **Price** |\n|---|---|\n| Tea \\| milk | 3 |\n| short |\n\nafter")
    rows = html.split("<tr>")[1:]
    assert [row.count("<td>") for row in rows] == [2, 2, 2]
    assert "Tea | milk" in rows[1] and "<b>Price</b>" in rows[0]
    assert html.endswith("<p>after</p>")


def test_text_with_a_pipe_over_a_rule_is_not_a_table():
    assert "<table>" not in markdown_to_html("this | that\n---\nmore")


@pytest.mark.parametrize(
    ("markdown", "html"),
    [
        ("a <u>b</u> `<u>c</u>`", "<p>a <u>b</u> <code>&lt;u&gt;c&lt;/u&gt;</code></p>"),
        ("==hi== x<sup>2</sup>", "<p>hi x2</p>"),
        ("a == b == c, and x==1 or y==2", "<p>a == b == c, and x==1 or y==2</p>"),
        ("a==1&&b==2, f(a==1,b=='x')", "<p>a==1&amp;&amp;b==2, f(a==1,b==&#x27;x&#x27;)</p>"),
        ("un==believ==able a<mark>b & c</mark>d \\==b==", "<p>unbelievable ab &amp; cd \\==b==</p>"),
        ("- a\n\n* b", "<ul><li>a</li></ul><div><br></div><ul><li>b</li></ul>"),
        ("1. a\n1) b", "<ol><li>a</li></ol><ol><li>b</li></ol>"),
    ],
)
def test_marks_from_markdown_export(markdown, html):
    assert markdown_to_html(markdown) == html


def test_lost_highlights_and_list_starts_are_reported():
    warnings = []
    markdown_to_html("==hi== and `==code==`\n\n4. four\n5. five", warnings)
    assert warnings == [FORMAT_WARNING, START_WARNING]


def test_what_notes_cannot_hold_is_reported():
    warnings = []
    markdown_to_html("- [x] done\n\n![cat](https://e.com/c.png)\n\n| a |\n|--:|\n| 1 |", warnings)
    assert len(warnings) == 3
    warnings = []
    markdown_to_html("- a\n  - b\n\n| a |\n|---|\n| 1 |", warnings)
    assert warnings == []


BLANK = "<div><br></div>"


def test_every_blank_line_stays_except_inside_a_list():
    # Notes puts no space around headings or paragraphs, so a note without
    # blank lines reads as one packed block.
    html = markdown_to_html(
        "\nIntro\n\n## First\n\nOne\n\n\nTwo\nstill two\n## Tight\n- a\n\n- b\n\n1. c\n\nEnd\n\n"
    )
    assert html == (
        f"{BLANK}<p>Intro</p>{BLANK}<h2>First</h2>{BLANK}<p>One</p>{BLANK}{BLANK}<p>Two</p><p>still two</p>"
        f"<h2>Tight</h2><ul><li>a</li><li>b</li></ul>{BLANK}<ol><li>c</li></ol>{BLANK}<p>End</p>"
    )


BREAK = "\u2028"
APART = "<p>one</p><p>two</p>"


@pytest.mark.parametrize(
    ("mode", "html"),
    [
        (None, APART),
        ("paragraph", APART),
        ("space", "<p>one two</p>"),
        ("soft", f"<p>one{BREAK}two</p>"),
    ],
)
def test_line_breaks_chooses_what_a_plain_newline_becomes(mode, html):
    assert markdown_to_html("one\ntwo", line_breaks=mode) == html
    assert markdown_to_html("> one\n> two", line_breaks=mode) == html.replace("<p>", "<blockquote>").replace(
        "</p>", "</blockquote>"
    )
    # A hard break is a soft line break in every mode, and formatting spans it.
    assert markdown_to_html("a  \n  **b\\\nc**", line_breaks=mode) == f"<p>a{BREAK}<b>b{BREAK}c</b></p>"
    # An escaped backslash is text, and a paragraph cannot end with a break.
    assert markdown_to_html("a\\\\\nb\\", line_breaks=mode) == html.replace("one", "a\\\\").replace("two", "b\\")
    assert markdown_to_html("a  \n\n\nb\\\n# H", line_breaks=mode) == f"<p>a</p>{BLANK}{BLANK}<p>b\\</p><h1>H</h1>"


@pytest.mark.parametrize("mode", ["space", "soft", "paragraph"])
def test_line_breaks_leaves_code_tables_and_lists_alone(mode):
    markdown = "```\na  \nb\\\n```\n| c | d |\n| - | - |\n| e | f\\ |\n- g\n  h  \n  i\n> \n---\n***"
    assert markdown_to_html(markdown, line_breaks=mode) == markdown_to_html(markdown)
