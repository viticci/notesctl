import io
import json
import sys
import types

import pytest

from notesctl import cli
from notesctl.cli import build_parser, main


def template(description="CLI test"):
    return {
        "schemaVersion": 1,
        "extends": "standard-markdown",
        "description": description,
        "rules": {
            "inline.highlight.blue": {
                "mode": "wrap",
                "before": "[info_box]",
                "after": "[/info_box]",
            }
        },
    }


@pytest.mark.parametrize(
    "argv",
    [
        ["--json", "template", "list"],
        ["template", "--json", "list"],
        ["template", "list", "--json"],
    ],
)
def test_template_common_flags_work_at_every_level(argv):
    args = build_parser().parse_args(argv)
    assert args.command == "template"
    assert args.template_action == "list"
    assert args.json is True


def test_nested_template_help_has_all_actions(capsys):
    with pytest.raises(SystemExit) as caught:
        build_parser().parse_args(["template", "--help"])
    assert caught.value.code == 0
    output = capsys.readouterr().out
    for action in ("list", "show", "validate", "save", "delete", "editor"):
        assert action in output
    assert "apply" not in output


def test_save_show_validate_list_delete_roundtrip(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("NOTESCTL_TEMPLATE_DIR", str(tmp_path))
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(template())))
    assert main(["template", "save", "macstories", "--file", "-", "--json"]) == 0
    saved = json.loads(capsys.readouterr().out)
    assert saved["status"] == "created"
    assert saved["name"] == "macstories"

    assert main(["--json", "template", "list"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [item["name"] for item in listed] == ["macstories"]

    assert main(["template", "show", "macstories", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == template()

    assert main(["template", "validate", "macstories", "--json"]) == 0
    validated = json.loads(capsys.readouterr().out)
    assert validated == {"status": "ok", "valid": True, "schemaVersion": 1, "warnings": []}

    assert main(["template", "delete", "macstories", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "deleted"


def test_save_requires_force_for_existing_template(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("NOTESCTL_TEMPLATE_DIR", str(tmp_path))
    for expected in (0, 1):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(template())))
        assert main(["--json", "template", "save", "same", "--file", "-"]) == expected
        payload = json.loads(capsys.readouterr().out)
    assert payload["code"] == "template_exists"

    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(template("updated"))))
    assert main(["--json", "template", "save", "same", "--file", "-", "--force"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "updated"


def test_invalid_validation_has_deterministic_json(tmp_path, monkeypatch, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"schemaVersion": 1, "rules": {"wat": {"mode": "plain"}}}))
    assert main(["--json", "template", "validate", "--file", str(bad)]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    assert payload["code"] == "invalid_template"
    assert payload["errors"] == [{"path": "$.rules.wat", "message": "unknown rule id"}]


def test_template_validation_happens_before_notes_store_open(tmp_path, monkeypatch, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text("not json")

    def forbidden_store(*_args, **_kwargs):
        raise AssertionError("invalid template opened Notes store")

    monkeypatch.setattr(cli, "NotesStore", forbidden_store)
    assert main(["--json", "export", "--template-file", str(bad)]) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "invalid_template"


def test_export_template_argument_conflicts_are_pre_store(monkeypatch, capsys):
    def forbidden_store(*_args, **_kwargs):
        raise AssertionError("invalid arguments opened Notes store")

    monkeypatch.setattr(cli, "NotesStore", forbidden_store)
    assert main(["--json", "export", "--template", "one", "--export-format", "html"]) == 1
    assert "only be used with Markdown" in json.loads(capsys.readouterr().out)["message"]


def test_template_export_calls_renderer_for_one_note(basic_store, tmp_path, monkeypatch, capsys):
    template_dir = tmp_path / "templates"
    monkeypatch.setenv("NOTESCTL_TEMPLATE_DIR", str(template_dir))
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(template())))
    assert main(["--json", "template", "save", "macstories", "--file", "-"]) == 0
    capsys.readouterr()

    assert main(["--json", "notes", "--limit", "1"]) == 0
    note_id = json.loads(capsys.readouterr().out)[0]["id"]
    called = {}
    module = types.ModuleType("notesctl.template_render")

    def render(store, notes, normalized, *, output_path=None, assets_dir=None):
        called.update(store=store, notes=notes, template=normalized, output_path=output_path, assets_dir=assets_dir)
        return {
            "markdown": "[info_box]blue[/info_box]\n",
            "assets": [],
            "warnings": [],
            "count": len(notes),
            "template": normalized.get("name"),
        }

    module.render_template_export = render
    monkeypatch.setitem(sys.modules, "notesctl.template_render", module)
    assert main(["--json", "export", "--note", str(note_id), "--template", "macstories"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["format"] == "markdown"
    assert payload["count"] == 1
    assert payload["template"] == "macstories"
    assert len(called["notes"]) == 1
    assert called["template"]["name"] == "macstories"
    assert called["template"]["rules"]["inline.highlight.blue"]["before"] == "[info_box]"


def test_template_export_output_json_is_bounded_and_plain_mode_prints_warnings(
    basic_store, tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(template())))
    monkeypatch.setenv("NOTESCTL_TEMPLATE_DIR", str(tmp_path / "templates"))
    assert main(["--json", "template", "save", "warn", "--file", "-"]) == 0
    capsys.readouterr()
    assert main(["--json", "notes", "--limit", "1"]) == 0
    note_id = json.loads(capsys.readouterr().out)[0]["id"]

    module = types.ModuleType("notesctl.template_render")

    def render(_store, notes, normalized, *, output_path=None, assets_dir=None):
        return {
            "markdown": "x" * 10_000,
            "assets": [],
            "warnings": [{"code": "drawing_decode_failed", "message": "Could not decode", "noteId": note_id}],
            "count": len(notes),
            "template": normalized["name"],
            "output": str(output_path) if output_path else None,
        }

    module.render_template_export = render
    monkeypatch.setitem(sys.modules, "notesctl.template_render", module)
    output = tmp_path / "out.md"

    assert main(["--json", "export", "--note", str(note_id), "--template", "warn", "--output", str(output)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "markdown" not in payload
    assert payload["output"] == str(output)
    assert payload["warnings"][0]["code"] == "drawing_decode_failed"

    assert main(["export", "--note", str(note_id), "--template", "warn"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "x" * 10_000
    assert "warning[drawing_decode_failed]: Could not decode" in captured.err


def test_editor_routes_without_opening_notes_store(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTESCTL_TEMPLATE_DIR", str(tmp_path))
    calls = {}

    def fake_run_editor(**kwargs):
        calls.update(kwargs)
        return 0

    import notesctl.template_editor as editor

    monkeypatch.setattr(editor, "run_editor", fake_run_editor)
    assert main(["template", "editor", "--no-open", "--port", "0", "--idle-timeout", "5"]) == 0
    assert calls["open_browser"] is False
    assert calls["idle_timeout"] == 5
