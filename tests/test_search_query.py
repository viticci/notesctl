"""Unit tests for the boolean search query language (notesctl.search_query)."""

from __future__ import annotations

import pytest

from notesctl.search_query import (
    And,
    Not,
    Or,
    QueryError,
    Term,
    NoteView,
    parse_query,
    tokenize,
)


# ── Fixtures: a small corpus of note views ───────────────────────────────────


def make_view(**kwargs) -> NoteView:
    base = {
        "title": "",
        "body": "",
        "folder": "",
        "account": "iCloud",
        "tags": [],
        "pinned": False,
        "locked": False,
        "has_link": False,
        "has_attachment": False,
        "has_checklist": False,
        "has_drawing": False,
        "created": None,
        "modified": None,
    }
    base.update(kwargs)
    return NoteView(base)


@pytest.fixture
def corpus() -> list[NoteView]:
    return [
        make_view(
            title="Test Plan",
            body="quarterly roadmap and milestones",
            folder="Work",
            tags=["todo", "planning"],
            pinned=True,
            has_link=True,
            created="2025-03-01T10:00:00+00:00",
            modified="2025-04-01T10:00:00+00:00",
        ),
        make_view(
            title="Grocery list",
            body="milk eggs bread",
            folder="Personal",
            tags=["shopping"],
            has_checklist=True,
            created="2024-06-01",
            modified="2024-06-02",
        ),
        make_view(
            title="Sketch ideas",
            body="drawing of a bird",
            folder="Work",
            has_drawing=True,
            has_attachment=True,
            created="2025-01-15",
            modified="2025-01-16",
        ),
        make_view(
            title="Secret",
            body="",
            folder="Personal",
            locked=True,
            account="On My Mac",
        ),
    ]


# ── Tokenizer ────────────────────────────────────────────────────────────────


def test_tokenize_basic():
    toks = tokenize('title:Test AND NOT folder:"Work"')
    kinds = [t.kind for t in toks]
    assert kinds == ["WORD", "AND", "NOT", "WORD"]
    assert toks[0].value == "title:Test"
    assert toks[3].value == "folder:Work"


def test_tokenize_parens_and_minus():
    toks = tokenize("(a OR b) -c")
    assert [t.kind for t in toks] == ["LPAREN", "WORD", "OR", "WORD", "RPAREN", "MINUS", "WORD"]


def test_tokenize_quoted_phrase_with_spaces():
    toks = tokenize('"hello world"')
    assert len(toks) == 1
    assert toks[0].kind == "WORD"
    assert toks[0].value == "hello world"


def test_a_quoted_value_reads_the_escapes_the_workspace_writes():
    # ui/src/query.ts quote() writes a quote as \" and a backslash as \\.
    query = 'folder:"Writer\u2019s \\"Drafts\\" \\\\ 2026"'
    folder = 'Writer\u2019s "Drafts" \\ 2026'
    assert parse_query(query) == Term("folder", "eq", folder)
    assert parse_query(query).evaluate(NoteView({"folder": folder}))


def test_tokenize_unterminated_quote():
    with pytest.raises(QueryError):
        tokenize('title:"unterminated')


@pytest.mark.parametrize("operator", ["and", "AnD", "OR", "nOt"])
def test_boolean_keywords_are_case_insensitive(operator):
    toks = tokenize(f"cats {operator} dogs")
    assert [t.kind for t in toks] == ["WORD", operator.upper(), "WORD"]


def test_quoted_boolean_keyword_remains_literal_text():
    toks = tokenize('"and"')
    assert [(token.kind, token.value) for token in toks] == [("WORD", "and")]


def test_quoted_phrase_is_literal_text_never_a_field_or_facet():
    assert parse_query('"shared"') == Term("text", "contains", "shared")
    assert parse_query('"Title: Q3"') == Term("text", "contains", "Title: Q3")
    assert parse_query('"has: 3 items"') == Term("text", "contains", "has: 3 items")
    # A quoted value after a field is still that field's value.
    assert parse_query('folder:"Work Notes"') == Term("folder", "eq", "Work Notes")


# ── Parser structure ─────────────────────────────────────────────────────────


def test_parse_implicit_and():
    node = parse_query("alpha beta")
    assert isinstance(node, And)


def test_parse_or_precedence():
    # a AND b OR c  ==  (a AND b) OR c
    node = parse_query("a b OR c")
    assert isinstance(node, Or)
    assert isinstance(node.left, And)
    assert isinstance(node.right, Term)


def test_parse_not_and_minus_equivalent():
    a = parse_query("NOT x")
    b = parse_query("-x")
    assert isinstance(a, Not) and isinstance(b, Not)


def test_parse_parentheses_group():
    node = parse_query("a AND (b OR c)")
    assert isinstance(node, And)
    assert isinstance(node.right, Or)


def test_parse_errors():
    for bad in ["", "   ", "(a", "a)", "AND b", "a OR"]:
        with pytest.raises(QueryError):
            parse_query(bad)


def test_field_term_parsing():
    node = parse_query("title:Hello")
    assert isinstance(node, Term)
    assert node.field == "title" and node.op == "contains" and node.value == "Hello"


def test_has_facets():
    for facet in ("link", "attachment", "checklist", "drawing"):
        node = parse_query(f"has:{facet}")
        assert isinstance(node, Term)
        assert node.field == f"has_{facet}" and node.op == "bool"


def test_tag_strips_hash():
    node = parse_query("tag:#todo")
    assert node.value == "todo"


def test_date_operators():
    node = parse_query("created:>2025-01-01")
    assert node.field == "created" and node.op == ">"
    node2 = parse_query("modified:<=2024-12-31")
    assert node2.op == "<="


def test_bad_date_raises():
    with pytest.raises(QueryError):
        parse_query("created:>notadate")


def test_unknown_field_is_text():
    # colons in arbitrary tokens fall back to text search
    node = parse_query("https://example.com")
    assert isinstance(node, Term) and node.field == "text"


# ── Evaluation over the corpus ───────────────────────────────────────────────


def run(query: str, corpus: list[NoteView]) -> list[str]:
    node = parse_query(query)
    return [v.get("title") for v in corpus if node.evaluate(v)]


def test_eval_title_substring(corpus):
    assert run("title:test", corpus) == ["Test Plan"]


def test_eval_text_searches_title_and_body(corpus):
    assert set(run("bird", corpus)) == {"Sketch ideas"}
    assert set(run("milk", corpus)) == {"Grocery list"}


def test_eval_and_not_folder(corpus):
    # brief example #1
    assert run('title:Test AND NOT folder:"Work"', corpus) == []
    assert run('roadmap AND NOT folder:"Personal"', corpus) == ["Test Plan"]


def test_eval_boolean_operators_are_case_insensitive(corpus):
    assert run("pinned aNd nOt locked", corpus) == ["Test Plan"]


def test_eval_has_link_and_tag(corpus):
    # brief example #2
    assert run("has:link AND tag:#todo", corpus) == ["Test Plan"]


def test_eval_has_attachment_and_created(corpus):
    # brief example #3
    assert run("has:attachment AND created:>2025-01-01", corpus) == ["Sketch ideas"]


def test_eval_folder_equality_case_insensitive(corpus):
    assert set(run("folder:personal", corpus)) == {"Grocery list", "Secret"}


def test_eval_pinned_bareword_true(corpus):
    assert run("pinned", corpus) == ["Test Plan"]
    assert run("pinned:false", corpus) == ["Grocery list", "Sketch ideas", "Secret"]


def test_eval_locked(corpus):
    assert run("locked", corpus) == ["Secret"]


def test_eval_account(corpus):
    assert run('account:"On My Mac"', corpus) == ["Secret"]


def test_eval_or(corpus):
    assert set(run("tag:shopping OR has:drawing", corpus)) == {"Grocery list", "Sketch ideas"}


def test_eval_negation_minus(corpus):
    assert set(run("-folder:Work", corpus)) == {"Grocery list", "Secret"}


def test_eval_date_range(corpus):
    got = run("created:>=2024-01-01 AND created:<2025-01-01", corpus)
    assert got == ["Grocery list"]


@pytest.mark.parametrize(
    ("query", "created", "matches"),
    [
        ("created:2025-03", "2025-03-14", True),
        ("created:2025-03", "2025-04-01", False),
        ("created:2025", "2025-06-01", True),
        ("created:2025", "2026-01-01", False),
        ("created:>2025", "2025-06-01", False),
        ("created:>2025", "2026-01-01", True),
        ("created:>=2025-12", "2025-12-01", True),
        ("created:<2025", "2024-12-31", True),
        ("created:<2025", "2025-01-01", False),
        ("created:<=2024-12", "2024-12-31", True),
        ("created:<=2024-12", "2025-01-01", False),
    ],
)
def test_partial_dates_cover_the_whole_year_or_month(query, created, matches):
    view = make_view(title="Dated", created=f"{created}T12:00:00+00:00")
    assert parse_query(query).evaluate(view) is matches


def test_eval_grouping_changes_result(corpus):
    # AND binds tighter than OR, so grouping changes the result set.
    flat = run("folder:Personal OR folder:Work AND pinned", corpus)
    grouped = run("(folder:Personal OR folder:Work) AND pinned", corpus)
    assert set(flat) == {"Grocery list", "Secret", "Test Plan"}
    assert grouped == ["Test Plan"]


def test_eval_quoted_phrase_body(corpus):
    assert run('"milk eggs"', corpus) == ["Grocery list"]


def test_lazy_view_caches_and_calls_once():
    calls = {"n": 0}

    def body():
        calls["n"] += 1
        return "cached body"

    view = NoteView({"body": body, "title": "t"})
    node = parse_query("cached AND body")
    assert node.evaluate(view) is True
    assert calls["n"] == 1  # provider invoked once, then cached


# ── Attachment-kind facets, note states, and word counts ─────────────────────


@pytest.fixture
def rich_corpus() -> list[NoteView]:
    return [
        NoteView(
            {
                "title": "Photo essay",
                "body": "one two three four five six",
                "words": 6,
                "has_image": True,
                "has_pdf": False,
                "has_audio": False,
                "has_url": False,
                "shared": False,
                "quicknote": False,
                "checklist_done": False,
                "checklist_open": False,
            }
        ),
        NoteView(
            {
                "title": "Shared reading",
                "body": "short",
                "words": 1,
                "has_image": False,
                "has_pdf": True,
                "has_audio": False,
                "has_url": True,
                "shared": True,
                "quicknote": False,
                "checklist_done": False,
                "checklist_open": True,
            }
        ),
        NoteView(
            {
                "title": "Scratch",
                "body": "quick capture",
                "words": 2,
                "has_image": False,
                "has_pdf": False,
                "has_audio": True,
                "has_url": False,
                "shared": False,
                "quicknote": True,
                "checklist_done": True,
                "checklist_open": False,
            }
        ),
    ]


@pytest.mark.parametrize("facet", ["image", "video", "audio", "pdf", "url", "scan", "map", "table"])
def test_attachment_kind_facets_parse_to_has_fields(facet):
    node = parse_query(f"has:{facet}")
    assert isinstance(node, Term)
    assert node.field == f"has_{facet}"
    assert node.op == "bool"
    assert node.value is True


def test_unknown_facet_lists_the_supported_ones():
    with pytest.raises(QueryError) as error:
        parse_query("has:banana")
    assert "has:'banana'" in str(error.value)
    assert "image" in str(error.value)


def test_checklist_states_parse_to_distinct_fields():
    assert parse_query("checklist:done").field == "checklist_done"
    assert parse_query("checklist:open").field == "checklist_open"
    with pytest.raises(QueryError):
        parse_query("checklist:maybe")


def test_word_count_terms_parse_operators_and_reject_words():
    node = parse_query("words:>250")
    assert (node.field, node.op, node.value) == ("words", ">", 250)
    assert parse_query("words:100").op == "="
    with pytest.raises(QueryError):
        parse_query("words:many")


def test_shared_and_quicknote_are_boolean_barewords():
    assert parse_query("shared") == Term("shared", "bool", True)
    assert parse_query("quicknote:false") == Term("quicknote", "bool", False)


def test_eval_attachment_kind_facets(rich_corpus):
    assert run("has:image", rich_corpus) == ["Photo essay"]
    assert run("has:pdf", rich_corpus) == ["Shared reading"]
    assert set(run("has:audio OR has:url", rich_corpus)) == {"Shared reading", "Scratch"}


def test_eval_shared_and_quicknote(rich_corpus):
    assert run("shared", rich_corpus) == ["Shared reading"]
    assert run("quicknote", rich_corpus) == ["Scratch"]
    assert run("NOT quicknote", rich_corpus) == ["Photo essay", "Shared reading"]


def test_eval_checklist_states(rich_corpus):
    assert run("checklist:open", rich_corpus) == ["Shared reading"]
    assert run("checklist:done", rich_corpus) == ["Scratch"]


def test_eval_word_counts(rich_corpus):
    assert run("words:>3", rich_corpus) == ["Photo essay"]
    assert set(run("words:<3", rich_corpus)) == {"Shared reading", "Scratch"}
    assert run("words:6", rich_corpus) == ["Photo essay"]
    assert run("words:>=6 AND has:image", rich_corpus) == ["Photo essay"]


def test_missing_numeric_value_never_matches():
    view = NoteView({"title": "No body", "words": None})
    assert parse_query("words:>0").evaluate(view) is False
    assert parse_query("words:=0").evaluate(view) is False
