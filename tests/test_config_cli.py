import json

import pytest

from notesctl import preferences, services, template_editor
from notesctl.cli import build_parser, main


@pytest.fixture
def applied(monkeypatch):
    """Record what `config set` would do to the running services."""

    calls = []
    monkeypatch.setattr(
        services,
        "apply_preferences",
        lambda: calls.append("apply") or {"status": "ok", "autoServe": preferences.get(preferences.TAILNET_AUTO_SERVE)},
    )
    monkeypatch.setattr(
        services,
        "disable_editor",
        lambda **kwargs: calls.append(("disable", kwargs.get("https_port"))) or {"status": "disabled"},
    )
    return calls


def test_config_list_reports_defaults_as_json(capsys):
    assert main(["config", "list", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    names = {entry["name"]: entry for entry in payload["preferences"]}
    assert names["tailnet.auto-serve"]["value"] is False
    assert names["tailnet.editor-port"]["value"] == 9392


def test_config_get_prints_a_shell_friendly_boolean(capsys):
    assert main(["config", "get", "tailnet.auto-serve"]) == 0
    assert capsys.readouterr().out.strip() == "false"


def test_config_set_writes_and_applies(applied, capsys):
    assert main(["config", "set", "tailnet.auto-serve", "true", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["value"] is True
    assert payload["changed"] is True
    assert preferences.get(preferences.TAILNET_AUTO_SERVE) is True
    assert applied == ["apply"]


def test_config_unset_restores_the_default_and_applies(applied, capsys):
    main(["config", "set", "tailnet.auto-serve", "true", "--json"])
    capsys.readouterr()

    assert main(["config", "unset", "tailnet.auto-serve", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["value"] is False
    assert preferences.get(preferences.TAILNET_AUTO_SERVE) is False
    assert applied == ["apply", "apply"]


def test_changing_the_editor_port_withdraws_the_previous_route(applied, capsys):
    main(["config", "set", "tailnet.editor-port", "9500", "--json"])

    assert ("disable", 9392) in applied
    assert applied[-1] == "apply"
    capsys.readouterr()

    applied.clear()
    main(["config", "set", "tailnet.editor-port", "9500", "--json"])
    assert applied == ["apply"]


@pytest.mark.parametrize(
    "argv",
    [
        ["config", "set", "mcp.run-writes", "true"],
        ["config", "set", "mcp.run-writes", "false"],
        ["config", "unset", "mcp.run-writes"],
        ["config", "set", "mcp.attach-roots", "~/Desktop"],
    ],
)
def test_a_preference_other_than_tailnet_leaves_the_services_alone(applied, capsys, argv):
    assert main([*argv, "--json"]) == 0
    assert "applied" not in json.loads(capsys.readouterr().out)
    assert applied == []


@pytest.mark.parametrize(
    "argv, message",
    [
        (["config", "set", "tailnet.auto-serve", "maybe"], "true or false"),
        (["config", "set", "tailnet.editor-port", "0"], "port between 1 and 65535"),
        (["config", "set", "tailnet.editor-port", "99999"], "port between 1 and 65535"),
        (["config", "set", "mcp.widget", "hidden"], "full, compact, or off"),
        (["config", "get", "tailnet.nope"], "unknown preference"),
    ],
)
def test_invalid_input_fails_without_writing(applied, capsys, argv, message):
    assert main([*argv, "--json"]) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    assert message in payload["message"]
    assert applied == []
    assert preferences.read() == {
        "tailnet.auto-serve": False,
        "tailnet.editor-port": 9392,
        "mcp.run-writes": False,
        "mcp.rich-links": False,
        "mcp.widget": "full",
        "mcp.installed-clients": [],
        "mcp.attach-roots": ["~/Desktop", "~/Documents", "~/Downloads"],
    }


def test_the_widget_preference_round_trips_through_config(applied, capsys):
    for mode in ("compact", "off", "full", "compact"):
        assert main(["config", "set", "mcp.widget", mode]) == 0
        capsys.readouterr()
        assert main(["config", "get", "mcp.widget"]) == 0
        assert capsys.readouterr().out.strip() == mode
    assert main(["config", "unset", "mcp.widget", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["value"] == "full"
    assert applied == []


def test_a_service_failure_is_reported_as_a_clean_error(monkeypatch, capsys):
    def fail():
        raise services.ServiceError("Open Tailscale and sign in first")

    monkeypatch.setattr(services, "apply_preferences", fail)

    assert main(["config", "set", "tailnet.auto-serve", "true", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["applied"]["status"] == "error"
    assert "sign in" in payload["applied"]["message"]
    # The preference is still recorded, so the service starts on the next attempt.
    assert preferences.get(preferences.TAILNET_AUTO_SERVE) is True


def test_config_status_never_prints_the_token(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("NOTESCTL_EDITOR_SUPPORT_DIR", str(tmp_path))
    token = template_editor.rotate_service_token()
    monkeypatch.setattr(
        services,
        "status",
        lambda: {
            "status": "ok",
            "preferences": preferences.read(),
            "editor": {
                "available": True,
                "published": True,
                "origin": "https://mac.example.ts.net:9392",
            },
            "resolver": {"available": True, "baseUrl": "https://mac.example.ts.net:9390"},
        },
    )

    assert main(["config", "status"]) == 0

    output = capsys.readouterr().out
    assert "https://mac.example.ts.net:9392" in output
    assert token not in output
    assert "#token=" not in output


def test_config_status_suggests_reconciling_an_enabled_but_stopped_editor(
    monkeypatch, capsys
):
    monkeypatch.setattr(
        services,
        "status",
        lambda: {
            "status": "ok",
            "preferences": {"tailnet.auto-serve": True, "tailnet.editor-port": 9392},
            "editor": {
                "available": False,
                "published": False,
                "origin": "https://mac.example.ts.net:9392",
            },
            "resolver": {"available": False, "baseUrl": None},
        },
    )

    assert main(["config", "status"]) == 0

    output = capsys.readouterr().out
    assert "Reconcile the editor: notesctl config set tailnet.auto-serve true" in output


def test_service_url_is_only_printed_when_asked(monkeypatch, capsys):
    monkeypatch.setattr(
        services, "editor_service_url", lambda template: "https://mac.example.ts.net:9392/#token=secret"
    )

    assert main(["template", "editor", "--service-url", "--json"]) == 0

    assert json.loads(capsys.readouterr().out)["url"].endswith("#token=secret")


def test_unavailable_service_url_reports_actionable_json_error(monkeypatch, capsys):
    def fail(template):
        raise services.ServiceError(
            "the editor service is unavailable; enable it with "
            "notesctl config set tailnet.auto-serve true"
        )

    monkeypatch.setattr(services, "editor_service_url", fail)

    assert main(["template", "editor", "--service-url", "--json"]) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["code"] == "service_unavailable"
    assert "notesctl config set tailnet.auto-serve true" in payload["message"]


def test_tailnet_port_requires_the_tailnet_flag(capsys):
    assert main(["template", "editor", "--tailnet-port", "9500", "--json"]) == 1

    assert "--tailnet-port requires --tailnet" in json.loads(capsys.readouterr().out)["message"]


def test_config_actions_are_all_documented_in_help(capsys):
    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["config", "--help"])

    output = capsys.readouterr().out
    for action in ("list", "get", "set", "unset", "status"):
        assert action in output
    assert "notesctl config set tailnet.auto-serve true" in output
    assert "applied.status" in output


def test_config_get_prints_a_list_that_config_set_accepts_back(applied, capsys):
    assert main(["config", "set", "mcp.installed-clients", "claude-code,codex", "--json"]) == 0
    capsys.readouterr()

    assert main(["config", "get", "mcp.installed-clients"]) == 0
    printed = capsys.readouterr().out.strip()
    assert printed == '["claude-code", "codex"]'

    assert main(["config", "set", "mcp.installed-clients", printed, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["changed"] is False
