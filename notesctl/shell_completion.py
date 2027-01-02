"""Tab completion for zsh, bash, and fish.

``notesctl completion SHELL`` prints a short script to load in that shell. On
each Tab the script runs ``notesctl __complete SHELL WORD...``, and this module
answers from the real parser, so commands and flags never need a second list.
Folder names, note IDs, and the other values come from the installed copy too.
"""

from __future__ import annotations

import argparse
import os
import re
import unicodedata
from collections.abc import Callable
from pathlib import Path

from .colors import safe_table_cell
from .output import clip_to_width

SHELLS = ("zsh", "bash", "fish")
ALIASES = ("nctl", "notes", "notectl", "applenotes")
# Sent instead of candidates when the shell should complete a file name itself.
FILES = "\tfiles"
HELP_COLUMNS = 80
RECENT_NOTES = 50

# Deep writes that take a note UUID as their first argument.
_NOTE_UUID_COMMANDS = frozenset(
    {
        "add-table", "add-tag", "check", "checklist", "edit", "highlight", "link-section",
        "pin", "remove-tag", "unpin", "uncheck",
    }
)

Rows = Callable[[list[str]], list[dict]]
Candidate = tuple[str, str]


def script(shell: str) -> str:
    """The code to load in ``shell``, for notesctl and the short names installed with it."""

    return {"zsh": _ZSH, "bash": _BASH, "fish": _FISH}[shell].replace("@NAMES@", " ".join(_installed_names()))


def _installed_names() -> list[str]:
    """``notes`` and ``nctl`` can belong to another program, so name only our own links."""

    folder = Path(os.environ.get("NOTESCTL_BIN_DIR") or Path.home() / ".local/bin")
    ours = [name for name in ALIASES if os.path.realpath(folder / name) == os.path.realpath(folder / "notesctl")]
    return ["notesctl", *ours]


def answer(shell: str, words: list[str], parser: argparse.ArgumentParser, rows: Rows) -> str:
    """What fits the last of ``words``, as one ``value<TAB>help`` line each.

    ``words`` are the words after ``notesctl``; the last is the one being typed
    and can be empty. zsh and fish pick the matches and quote them. bash does
    neither, so its lines are the matching values, ready to insert.
    """

    typed = words[-1] if words else ""
    if shell == "bash":
        # bash replaces only what follows the "=" in --format=json, and some
        # versions pass that as three words. Read it as "--format json".
        words = [part for word in words for part in _split_option(word)] + ([""] if typed == "=" else [])
        typed = words[-1] if words else ""
        words = [_unquote(word) for word in words]
    words = words or [""]
    found = _candidates(words, parser, rows)
    if found is None:
        return FILES
    # A control character can't be typed back, and a line break would forge a candidate.
    found = [item for item in found if not any(unicodedata.category(c) in {"Cc", "Zl", "Zp"} for c in item[0])]
    if shell == "bash":
        prefix = words[-1]
        return "\n".join(_bash_quote(value, typed) for value, _help in found if value.startswith(prefix))
    return "\n".join(f"{value}\t{clip_to_width(safe_table_cell(text), HELP_COLUMNS)}" for value, text in found)


def _candidates(words: list[str], parser: argparse.ArgumentParser, rows: Rows) -> list[Candidate] | None:
    """The values that can stand in the last word, or None for a file name."""

    *before, current = words
    path: list[str] = []
    used: set[str] = set()
    arguments = 0
    first_argument = ""
    pending: argparse.Action | None = None
    only_arguments = topics = False
    for word in before:
        flags = parser._option_string_actions
        if pending is not None:
            pending = None
        elif word == "--" and not only_arguments:
            only_arguments = True
        elif word.startswith("-") and not only_arguments:
            name, equals, _value = word.partition("=")
            if name in flags:
                used.add(flags[name].dest)
                pending = flags[name] if flags[name].nargs is None and not equals else None
        elif (nested := _subcommands(parser)) is None:
            first_argument = first_argument or word
            arguments += 1
        elif word == "help" and not path:
            topics = True  # The words after it name a command.
        elif word in nested.choices:
            parser = nested.choices[word]
            path.append(word)
        else:
            return []

    if pending is not None:
        return _values(pending, path, used, rows)
    if current.startswith("-") and not only_arguments:
        name, equals, _value = current.partition("=")
        if equals:
            action = parser._option_string_actions.get(name)
            values = _values(action, path, used, rows) if action is not None and action.nargs is None else []
            return [(f"{name}={value}", text) for value, text in values or []]
        return [] if topics else _flags(parser, used)
    nested = _subcommands(parser)
    if nested is not None:
        return [(item.dest, item.help or "") for item in nested._choices_actions]
    positionals = [action for action in parser._actions if not action.option_strings]
    if topics or not positionals:
        return []
    action = positionals[min(arguments, len(positionals) - 1)]
    if arguments >= len(positionals) and action.nargs not in ("*", "+"):
        return []
    if path == ["config", "set"] and action.dest == "value":
        return _preference_choices(first_argument)
    return _values(action, path, used, rows)


def _subcommands(parser: argparse.ArgumentParser) -> argparse._SubParsersAction | None:
    return next((item for item in parser._actions if isinstance(item, argparse._SubParsersAction)), None)


def _flags(parser: argparse.ArgumentParser, used: set[str]) -> list[Candidate]:
    return [
        (next((name for name in action.option_strings if name.startswith("--")), action.option_strings[0]), (action.help or "").replace("%%", "%"))
        for action in parser._actions
        if action.option_strings
        and action.help != argparse.SUPPRESS
        and (action.dest not in used or isinstance(action, argparse._AppendAction))
    ]


def _values(action: argparse.Action, path: list[str], used: set[str], rows: Rows) -> list[Candidate] | None:
    """Values for one argument. A free-form one, such as --title, has none."""

    if action.choices:
        return [(str(choice), "") for choice in action.choices]
    command, dest = path[0] if path else "", action.dest
    if action.metavar in {"PATH", "DIR"} or (command == "mcp" and dest == "path"):
        return None
    if command == "mcp":
        return _apps() if action.metavar == "CLIENT" else []
    if command == "config":
        return _preferences() if dest == "name" else []
    if command == "template" or dest == "template":
        # `template save` can name a new template, and still offers the ones it would replace.
        return _templates() if dest in {"name", "template", "editor_template"} else []
    if (command, dest) in {("batch", "folder"), ("sync-push", "verify_folders"), ("rename", "identifier"), ("rmfolder", "identifier")}:
        return _folders(rows, "folder", "identifier")
    if (command, dest) == ("smart-folder", "identifier"):
        return _folders(rows, "smartFolder", "identifier")
    if dest in {"folder", "parent"}:
        return _folders(rows, "folder", "name")
    if dest == "note_id" or (command, dest) in {("reveal", "identifier"), ("paragraph-link", "note_ref")}:
        return _notes(rows, "id")
    # append and prepend, and move and delete without --private, take a Notes
    # Automation ID, which no list has.
    if (
        (dest == "identifier" and command in _NOTE_UUID_COMMANDS)
        or (dest == "note_ref" and (command in {"attach", "compose", "link"} or (command in {"delete", "move"} and "private" in used)))
        or (command, dest) in {("link", "link_target"), ("link-section", "target"), ("delete", "guard_note")}
    ):
        return _notes(rows, "identifier")
    return []


def _folders(rows: Rows, kind: str, key: str) -> list[Candidate]:
    return [
        (str(row[key]), str(row.get("path") or row.get("name") or ""))
        for row in rows(["folders"])
        if row.get("kind") == kind and row.get(key)
    ]


def _notes(rows: Rows, key: str) -> list[Candidate]:
    return [
        (str(row[key]), str(row.get("title") or "(Untitled)"))
        for row in rows(["recent", "--limit", str(RECENT_NOTES)])
        if row.get(key)
    ]


def _apps() -> list[Candidate]:
    from .mcp.clients import KNOWN_CLIENTS

    return [(client, "") for client in dict.fromkeys(KNOWN_CLIENTS)]


def _preferences() -> list[Candidate]:
    from .preferences import KEYS

    return [(key.name, key.summary) for key in KEYS]


def _preference_choices(name: str) -> list[Candidate]:
    from .preferences import KEYS

    return [(choice, "") for key in KEYS if key.name == name for choice in key.choices]


def _templates() -> list[Candidate]:
    from .template_store import TemplateStore

    return [(str(row["name"]), "") for row in TemplateStore().list()]


def _split_option(word: str) -> list[str]:
    if word == "=":
        return []
    name, equals, value = word.partition("=")
    return [name, value] if equals and name.startswith("--") else [word]


def _unquote(word: str) -> str:
    """A bash word as typed so far, without its quotes and backslashes."""

    if word[:1] == "'":
        return word[1:].removesuffix("'")
    if word[:1] == '"':
        return re.sub(r'\\([$`"\\])', r"\1", word[1:].removesuffix('"'))
    return re.sub(r"\\(.)", r"\1", word)


def _bash_quote(value: str, typed: str) -> str:
    """Escape a value for the quote the user opened, if any. Names come from notes, so nothing in them may run."""

    if typed[:1] == "'":
        return value.replace("'", "'\\''")
    if typed[:1] == '"':
        return re.sub(r'([$`"\\])', r"\\\1", value)
    return re.sub(r"[^\w@%+./,\u0080-\U0010ffff-]", r"\\\g<0>", value)


_ZSH = r"""#compdef @NAMES@
_notesctl() {
  local line
  local -a lines items
  lines=("${(@f)$(command notesctl __complete zsh "${(@Q)words[2,CURRENT]}" 2>/dev/null)}")
  if [[ "$lines[1]" == $'\tfiles' ]]; then
    _files
    return
  fi
  for line in $lines; do
    items+=("${${${line%%$'\t'*}//\\/\\\\}//:/\\:}:${line#*$'\t'}")
  done
  _describe -t values 'notesctl' items
}
if [[ "$funcstack[1]" == _notesctl ]]; then
  _notesctl "$@"
else
  compdef _notesctl @NAMES@
fi
"""

_BASH = r"""_notesctl() {
  local line
  COMPREPLY=()
  while IFS= read -r line; do
    [ "$line" = $'\tfiles' ] || COMPREPLY+=("$line")
  done < <(command notesctl __complete bash "${COMP_WORDS[@]:1:COMP_CWORD}" 2>/dev/null)
}
complete -o default -F _notesctl @NAMES@
"""

_FISH = r"""function __notesctl_complete
    set -l typed (commandline -opc)
    set -e typed[1]
    set -l current (commandline -ct)
    set -l lines (command notesctl __complete fish $typed "$current" 2>/dev/null)
    if test "$lines[1]" = \tfiles
        __fish_complete_path "$current"
    else
        printf '%s\n' $lines
    end
end
for name in @NAMES@
    complete -c $name -f -a '(__notesctl_complete)'
end
"""
