"""Boolean search-query language for NotesCTL.

A small, dependency-free query language over note metadata and decoded text.
It is *read only*: the parser produces an immutable AST and the evaluator runs
that AST against a per-note :class:`NoteView` (a mapping of normalized fields).

Grammar (recursive descent, precedence low→high)::

    query   := or_expr
    or_expr := and_expr ( "OR" and_expr )*
    and_expr:= not_expr ( ("AND")? not_expr )*      # adjacency ⇒ implicit AND
    not_expr:= ("NOT" | "-") not_expr | primary
    primary := "(" or_expr ")" | term
    term    := field ":" value | bareword | quoted

Supported fields (``field:value``)::

    title:      substring match on the note title
    body:       substring match on the decoded body text
    text:       substring match on title OR body (the default for barewords)
    folder:     folder-name or exact folder-identifier equality (case-insensitive)
    account:    account-name or exact account-identifier equality (case-insensitive)
    tag:        hashtag membership (``tag:todo`` or ``tag:#todo``)
    has:link    | has:attachment | has:checklist | has:drawing  (boolean facets)
    has:image   | has:video | has:audio | has:pdf | has:url |
    has:scan    | has:map | has:table   (one facet per attachment kind)
    checklist:done | checklist:open     (all items checked / any item open)
    pinned      | pinned:true/false     (boolean; bareword ⇒ true)
    locked      | locked:true/false     (boolean; bareword ⇒ true)
    shared      | shared:true/false     (boolean; bareword ⇒ true)
    quicknote   | quicknote:true/false  (boolean; bareword ⇒ true)
    words:      word-count comparison (``words:>250``, ``words:<100``)
    created:    | modified:   date comparison (``>``,``>=``,``<``,``<=``,``=``)
                              e.g. ``created:>2025-01-01``; a bare year or
                              month is a range (``created:2025-03`` is all of
                              March, ``created:>2025`` starts on 2026-01-01)

Operators: ``AND`` ``OR`` ``NOT`` (case-insensitive keywords), ``-`` prefix for
negation, parentheses for grouping, and ``"double quoted"`` phrases, where
``\"`` is a quote and ``\\`` a backslash. A bareword
or quoted phrase with no field is a ``text`` substring match. A quoted phrase
stays literal text even when it looks like a field or facet (``"has: 3"``);
a quoted value after a field (``folder:"Work Notes"``) is that field's value.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Callable

# ── Field vocabulary ─────────────────────────────────────────────────────────

TEXT_FIELDS = {"title", "body", "text"}
STRING_FIELDS = {"folder", "account"}
TAG_FIELD = "tag"
DATE_FIELDS = {"created", "modified"}
NUMBER_FIELDS = {"words"}
# ``shared`` and ``quicknote`` mirror Apple's own smart-folder vocabulary
# (``shared``, ``systemPaper``); see NotesStore._map_smart_filter.
BOOL_FIELDS = {"pinned", "locked", "shared", "quicknote"}
# One facet per addressable kind NotesCTL's classify_attachment_kind produces,
# so the query vocabulary tracks the attachment vocabulary instead of drifting.
# Two of the classifier's kinds are deliberately absent: `drawing` already has
# has:drawing, which also covers Paper drawings (not scans or PDFs) and nested
# children, and `other` is the classifier's fallback, so a facet for it would
# name "everything unrecognized" rather than anything a caller means.
ATTACHMENT_KIND_FACETS = frozenset({"image", "video", "audio", "pdf", "url", "scan", "map", "table"})
HAS_FACETS = {"link", "attachment", "checklist", "drawing"} | set(ATTACHMENT_KIND_FACETS)
CHECKLIST_FIELD = "checklist"
# checklist:done ⇒ every item checked; checklist:open ⇒ at least one unchecked.
CHECKLIST_STATES = {"done": "checklist_done", "open": "checklist_open"}

# All accepted field names (left of the colon).
KNOWN_FIELDS = (
    TEXT_FIELDS
    | STRING_FIELDS
    | DATE_FIELDS
    | NUMBER_FIELDS
    | BOOL_FIELDS
    | {TAG_FIELD, "has", CHECKLIST_FIELD}
)

_DATE_OP_RE = re.compile(r"^(>=|<=|>|<|=)?\s*(.+)$")
_NUMBER_OP_RE = re.compile(r"^(>=|<=|>|<|=)?\s*(-?\d+)$")


class QueryError(ValueError):
    """Raised for malformed queries (bad syntax, unknown field, bad value)."""


# ── Tokenizer ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Token:
    kind: str  # "LPAREN" | "RPAREN" | "AND" | "OR" | "NOT" | "MINUS" | "WORD"
    value: str
    quoted: bool = False  # the word opened with a quote: always literal text


_KEYWORDS = {"AND": "AND", "OR": "OR", "NOT": "NOT"}
MAX_QUERY_TOKENS = 256
MAX_QUERY_NESTING = 64


def tokenize(text: str) -> list[Token]:
    tokens: list[Token] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "(":
            tokens.append(Token("LPAREN", ch))
            i += 1
            continue
        if ch == ")":
            tokens.append(Token("RPAREN", ch))
            i += 1
            continue
        # Leading '-' is negation only when it abuts the next term (not a bare dash).
        if ch == "-" and (i + 1 < n and not text[i + 1].isspace() and text[i + 1] not in ")"):
            tokens.append(Token("MINUS", ch))
            i += 1
            continue
        # A word: run of non-space chars, but a double-quote starts a quoted phrase
        # that may include spaces. Words can embed quoted values (e.g. folder:"a b").
        start = i
        buf: list[str] = []
        while i < n and not text[i].isspace() and text[i] not in "()":
            if text[i] == '"':
                i += 1
                q: list[str] = []
                while i < n and text[i] != '"':
                    # \" and \\ stand for a quote and a backslash, as the workspace writes them.
                    if text[i] == "\\" and i + 1 < n and text[i + 1] in '"\\':
                        i += 1
                    q.append(text[i])
                    i += 1
                if i >= n:
                    raise QueryError("unterminated quoted string")
                i += 1  # consume closing quote
                buf.append("".join(q))
                # A closing quote ends the current word unless immediately followed
                # by more non-space text (rare); keep scanning to allow field:"..".
                continue
            buf.append(text[i])
            i += 1
        raw = text[start:i]
        word = "".join(buf)
        upper = raw.upper()
        if upper in _KEYWORDS:
            tokens.append(Token(_KEYWORDS[upper], word))
        else:
            tokens.append(Token("WORD", word, quoted=raw.startswith('"')))
    return tokens


# ── AST nodes ────────────────────────────────────────────────────────────────


class Node:
    def evaluate(self, view: "NoteView") -> bool:  # pragma: no cover - abstract
        raise NotImplementedError


@dataclass(frozen=True)
class And(Node):
    left: Node
    right: Node

    def evaluate(self, view: "NoteView") -> bool:
        return self.left.evaluate(view) and self.right.evaluate(view)


@dataclass(frozen=True)
class Or(Node):
    left: Node
    right: Node

    def evaluate(self, view: "NoteView") -> bool:
        return self.left.evaluate(view) or self.right.evaluate(view)


@dataclass(frozen=True)
class Not(Node):
    child: Node

    def evaluate(self, view: "NoteView") -> bool:
        return not self.child.evaluate(view)


@dataclass(frozen=True)
class Term(Node):
    """A leaf predicate: field + operator + value."""

    field: str  # normalized key, e.g. "title", "has_link", "created"
    op: str  # "contains" | "eq" | "bool" | ">" | "<" | ">=" | "<=" | "="
    value: object

    def evaluate(self, view: "NoteView") -> bool:
        return _eval_term(self, view)


# ── Parser ───────────────────────────────────────────────────────────────────


class _Parser:
    def __init__(self, tokens: list[Token]):
        self.tokens = tokens
        self.pos = 0

    def peek(self) -> Token | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def next(self) -> Token:
        tok = self.tokens[self.pos]
        self.pos += 1
        return tok

    def parse(self) -> Node:
        node = self.parse_or()
        if self.peek() is not None:
            raise QueryError(f"unexpected token: {self.peek().value!r}")
        return node

    def parse_or(self) -> Node:
        node = self.parse_and()
        while (tok := self.peek()) and tok.kind == "OR":
            self.next()
            right = self.parse_and()
            node = Or(node, right)
        return node

    def parse_and(self) -> Node:
        node = self.parse_not()
        while (tok := self.peek()) is not None and tok.kind not in ("OR", "RPAREN"):
            if tok.kind == "AND":
                self.next()
            # else: implicit AND for adjacency
            right = self.parse_not()
            node = And(node, right)
        return node

    def parse_not(self) -> Node:
        tok = self.peek()
        if tok is not None and tok.kind in ("NOT", "MINUS"):
            self.next()
            return Not(self.parse_not())
        return self.parse_primary()

    def parse_primary(self) -> Node:
        tok = self.peek()
        if tok is None:
            raise QueryError("unexpected end of query")
        if tok.kind == "LPAREN":
            self.next()
            node = self.parse_or()
            closing = self.peek()
            if closing is None or closing.kind != "RPAREN":
                raise QueryError("missing closing parenthesis")
            self.next()
            return node
        if tok.kind == "RPAREN":
            raise QueryError("unexpected ')'")
        if tok.kind in ("AND", "OR"):
            raise QueryError(f"unexpected operator {tok.value!r}")
        if tok.kind == "NOT" or tok.kind == "MINUS":
            return self.parse_not()
        # WORD → a term
        self.next()
        return _build_term(tok.value, quoted=tok.quoted)


def parse_query(text: str) -> Node:
    """Parse *text* into an AST. Raises :class:`QueryError` on bad syntax."""
    if text is None or not text.strip():
        raise QueryError("empty query")
    tokens = tokenize(text)
    if not tokens:
        raise QueryError("empty query")
    if len(tokens) > MAX_QUERY_TOKENS:
        raise QueryError(
            f"query exceeds the {MAX_QUERY_TOKENS}-token complexity limit"
        )
    nesting = 0
    for token in tokens:
        if token.kind == "LPAREN":
            nesting += 1
            if nesting > MAX_QUERY_NESTING:
                raise QueryError(
                    f"query exceeds the {MAX_QUERY_NESTING}-level nesting limit"
                )
        elif token.kind == "RPAREN":
            nesting = max(0, nesting - 1)
    try:
        return _Parser(tokens).parse()
    except RecursionError as exc:  # defense if the interpreter limit is unusually low
        raise QueryError("query exceeds the supported complexity limit") from exc


# ── Term construction ────────────────────────────────────────────────────────


def _build_term(word: str, *, quoted: bool = False) -> Node:
    if quoted:
        # A quoted phrase is literal text, never a field, facet, or boolean.
        return Term("text", "contains", word)
    field, sep, value = word.partition(":")
    if not sep:
        # A bareword equal to a boolean field name is a truthy facet
        # (``pinned`` ⇒ ``pinned:true``); anything else is a text substring.
        if word.lower() in BOOL_FIELDS:
            return Term(word.lower(), "bool", True)
        return Term("text", "contains", word)

    key = field.lower()
    if key == "has":
        facet = value.lower()
        if facet not in HAS_FACETS:
            raise QueryError(
                f"unknown facet has:{value!r}; choose from "
                + ", ".join(sorted(HAS_FACETS))
            )
        return Term(f"has_{facet}", "bool", True)

    if key == CHECKLIST_FIELD:
        state = value.lower()
        if state not in CHECKLIST_STATES:
            raise QueryError(
                f"unknown checklist state {value!r}; choose from "
                + ", ".join(sorted(CHECKLIST_STATES))
            )
        return Term(CHECKLIST_STATES[state], "bool", True)

    if key not in KNOWN_FIELDS:
        # Not a recognized field: treat the whole token as literal text so
        # colons in URLs etc. still match as substrings.
        return Term("text", "contains", word)

    if key in TEXT_FIELDS:
        return Term(key, "contains", value)
    if key in STRING_FIELDS:
        return Term(key, "eq", value)
    if key == TAG_FIELD:
        return Term("tag", "eq", value.lstrip("#"))
    if key in BOOL_FIELDS:
        return Term(key, "bool", _parse_bool(value))
    if key in DATE_FIELDS:
        return _date_term(key, value)
    if key in NUMBER_FIELDS:
        op, number = _parse_number_value(key, value)
        return Term(key, op, number)
    raise QueryError(f"unhandled field {key!r}")  # pragma: no cover


def _parse_bool(value: str) -> bool:
    v = value.strip().lower()
    if v in ("", "true", "yes", "1"):
        return True
    if v in ("false", "no", "0"):
        return False
    raise QueryError(f"invalid boolean value {value!r} (use true/false)")


def _date_term(field: str, value: str) -> Node:
    match = _DATE_OP_RE.match(value.strip())
    if not match:
        raise QueryError(f"invalid date filter {value!r}")
    op = match.group(1) or "="
    raw = match.group(2).strip()
    span = _parse_date_span(raw)
    if span is None:
        raise QueryError(f"invalid date {raw!r}; use YYYY-MM-DD")
    start, end = span
    if end is None:
        return Term(field, op, start)
    # A year or month is the range [start, end): created:2025 is any day of
    # 2025, created:>2025 starts on 2026-01-01, created:<=2025-03 ends in March.
    if op == "=":
        return And(Term(field, ">=", start), Term(field, "<", end))
    if op == ">":
        return Term(field, ">=", end)
    if op == "<=":
        return Term(field, "<", end)
    return Term(field, op, start)


def _parse_date_span(raw: str) -> tuple[date, date | None] | None:
    """A full date as ``(day, None)``; a month or year as ``(first day, next)``."""
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y-%m", "%Y"):
        try:
            start = datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
        try:
            if fmt == "%Y":
                return start, start.replace(year=start.year + 1)
            if fmt == "%Y-%m":
                month = start.month % 12 + 1
                return start, start.replace(year=start.year + (month == 1), month=month)
        except ValueError:
            raise QueryError(f"date {raw!r} is out of range") from None
        return start, None
    return None


def _parse_number_value(field: str, value: str) -> tuple[str, int]:
    match = _NUMBER_OP_RE.match(value.strip())
    if not match:
        raise QueryError(f"invalid number filter {value!r}; use e.g. {field}:>250")
    return match.group(1) or "=", int(match.group(2))


def _parse_date(raw: str) -> date | None:
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y-%m", "%Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


# ── NoteView + evaluation ────────────────────────────────────────────────────


class NoteView:
    """Lazy, cached view of a single note's queryable fields.

    ``providers`` maps a normalized field key to a zero-arg callable producing
    the value. Values are cached after first access so evaluating many terms
    against one note stays cheap. A plain ``dict`` also works (values used
    directly), which keeps unit tests simple.
    """

    def __init__(self, providers: dict[str, object] | dict[str, Callable[[], object]]):
        self._providers = providers
        self._cache: dict[str, object] = {}

    def get(self, key: str) -> object:
        if key in self._cache:
            return self._cache[key]
        value = self._providers.get(key)
        if callable(value):
            value = value()
        self._cache[key] = value
        return value


def _as_str(value: object) -> str:
    return value if isinstance(value, str) else ("" if value is None else str(value))


def _coerce_date(value: object) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        # Accept ISO 8601 with optional time/zone (store emits e.g.
        # "2025-01-02T03:04:05+01:00").
        text = value.strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text).date()
        except ValueError:
            return _parse_date(text[:10])
    return None


def _coerce_number(value: object) -> int | float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _compare(left: object, right: object, op: str) -> bool:
    if left is None:
        return False
    if op == "=":
        return left == right
    if op == ">":
        return left > right  # type: ignore[operator]
    if op == "<":
        return left < right  # type: ignore[operator]
    if op == ">=":
        return left >= right  # type: ignore[operator]
    return left <= right  # type: ignore[operator]


def _eval_term(term: Term, view: NoteView) -> bool:
    field = term.field
    op = term.op

    if op == "contains":
        needle = _as_str(term.value).casefold()
        if not needle:
            return True
        if field == "text":
            haystack = (
                _as_str(view.get("title")) + "\n" + _as_str(view.get("body"))
            )
        else:
            haystack = _as_str(view.get(field))
        return needle in haystack.casefold()

    if op == "eq":
        if field == "tag":
            target = _as_str(term.value).casefold()
            tags = view.get("tags") or []
            return any(_as_str(t).lstrip("#").casefold() == target for t in tags)
        target = _as_str(term.value).casefold()
        # folder: and account: also take the exact identifier read results carry.
        if field in STRING_FIELDS and target and _as_str(view.get(f"{field}_identifier")).casefold() == target:
            return True
        return _as_str(view.get(field)).casefold() == target

    if op == "bool":
        return bool(view.get(field)) is bool(term.value)

    if op in (">", "<", ">=", "<=", "="):
        target = term.value
        if isinstance(target, date):
            return _compare(_coerce_date(view.get(field)), target, op)
        if isinstance(target, int) and not isinstance(target, bool):
            return _compare(_coerce_number(view.get(field)), target, op)
        return False

    raise QueryError(f"unhandled operator {op!r}")  # pragma: no cover
