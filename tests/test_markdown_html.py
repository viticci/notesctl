import pytest

from notesctl.markdown_html import markdown_to_html, strip_matching_leading_h1


@pytest.mark.parametrize(
    ("markdown", "expected"),
    [
        ("# Title\n\nBody\nNext", "Body\nNext"),
        ("# Title\r\n\r\nBody\r\nNext", "Body\r\nNext"),
        ("# Title\r\rBody\rNext", "Body\rNext"),
        ("# Title\nBody", "Body"),
        ("# Title", ""),
    ],
)
def test_strip_matching_leading_h1(markdown, expected):
    assert strip_matching_leading_h1(markdown, "Title") == expected


@pytest.mark.parametrize(
    "markdown",
    [
        "# Different\n\nBody",
        "# title\n\nBody",
        "# Title \n\nBody",
        "#  Title\n\nBody",
        " # Title\n\nBody",
        "\n# Title\n\nBody",
        "## Title\n\nBody",
    ],
)
def test_strip_matching_leading_h1_is_exact_and_preserves_other_headings(markdown):
    # Title matching is case-sensitive and whitespace-sensitive. Only an exact
    # H1 on the first line is the title that Notes will add separately.
    assert strip_matching_leading_h1(markdown, "Title") == markdown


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
        "<p>Setup:</p>"
        "<pre># install<br>- not a list<br>rm *.tmp *.bak &lt;b&gt;<br><br>  kept</pre>"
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
