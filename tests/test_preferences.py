import json

import pytest

from notesctl import preferences

DEFAULTS = {
    "tailnet.auto-serve": False,
    "tailnet.editor-port": 9392,
    "mcp.run-writes": False,
    "mcp.rich-links": False,
    "mcp.widget": "full",
    "mcp.installed-clients": [],
    "mcp.attach-roots": ["~/Desktop", "~/Documents", "~/Downloads"],
}


@pytest.fixture
def prefs(tmp_path, monkeypatch):
    path = tmp_path / "preferences.json"
    monkeypatch.setenv("NOTESCTL_PREFERENCES", str(path))
    return path


def test_defaults_apply_without_a_file(prefs):
    assert not prefs.exists()
    assert preferences.read() == DEFAULTS
    assert preferences.get("tailnet.auto-serve") is False
    assert preferences.get("mcp.run-writes") is False
    assert preferences.get("mcp.installed-clients") == []


def test_set_writes_a_private_versioned_file(prefs):
    result = preferences.set_value("tailnet.auto-serve", "true")

    assert result["value"] is True
    assert result["previous"] is False
    assert result["changed"] is True
    assert prefs.stat().st_mode & 0o777 == 0o600
    assert json.loads(prefs.read_text()) == {
        "version": preferences.PREFERENCES_VERSION,
        "tailnet.auto-serve": True,
    }
    assert preferences.get("tailnet.auto-serve") is True


def test_setting_the_same_value_reports_no_change(prefs):
    preferences.set_value("tailnet.editor-port", 9400)

    result = preferences.set_value("tailnet.editor-port", "9400")

    assert result["changed"] is False
    assert result["previous"] == 9400


@pytest.mark.parametrize("raw", ["true", "yes", "on", "1", "ENABLED", True])
def test_boolean_spellings_a_shell_user_would_try(prefs, raw):
    assert preferences.parse_value("tailnet.auto-serve", raw) is True


@pytest.mark.parametrize("raw", ["false", "no", "off", "0", "Disabled", False])
def test_false_spellings_a_shell_user_would_try(prefs, raw):
    assert preferences.parse_value("tailnet.auto-serve", raw) is False


@pytest.mark.parametrize("raw", ["maybe", "", "2", 2, None, 1.5])
def test_invalid_booleans_are_refused(prefs, raw):
    with pytest.raises(preferences.PreferenceError, match="true or false"):
        preferences.parse_value("tailnet.auto-serve", raw)


@pytest.mark.parametrize("raw", ["0", "65536", "-1", "http", "", 0, 65536, True, None])
def test_invalid_ports_are_refused(prefs, raw):
    with pytest.raises(preferences.PreferenceError, match="port between 1 and 65535"):
        preferences.parse_value("tailnet.editor-port", raw)


@pytest.mark.parametrize("raw", ["443", 443])
def test_the_editor_port_cannot_share_the_default_https_origin(prefs, raw):
    with pytest.raises(preferences.PreferenceError, match="cannot be 443"):
        preferences.set_value("tailnet.editor-port", raw)


def test_an_editor_port_of_443_saved_earlier_reads_as_the_default(prefs):
    prefs.write_text(json.dumps({"version": 1, "tailnet.editor-port": 443}))
    assert preferences.get("tailnet.editor-port") == 9392


def test_the_widget_preference_takes_one_of_its_choices(prefs):
    assert preferences.set_value("mcp.widget", " Compact ")["value"] == "compact"
    assert json.loads(prefs.read_text())["mcp.widget"] == "compact"
    assert preferences.get("mcp.widget") == "compact"
    for raw in ("tiny", "", "false", "9392", False, None):
        with pytest.raises(preferences.PreferenceError, match="full, compact, or off"):
            preferences.parse_value("mcp.widget", raw)


def test_unknown_preferences_name_the_known_ones(prefs):
    with pytest.raises(preferences.PreferenceError) as excinfo:
        preferences.get("tailnet.everything")

    assert excinfo.value.code == "unknown_preference"
    assert "tailnet.auto-serve" in str(excinfo.value)


def test_unset_restores_the_default_and_drops_the_entry(prefs):
    preferences.set_value("tailnet.editor-port", 9400)

    result = preferences.unset("tailnet.editor-port")

    assert result["value"] == 9392
    assert result["previous"] == 9400
    assert "tailnet.editor-port" not in json.loads(prefs.read_text())
    assert preferences.unset("tailnet.editor-port")["changed"] is False


@pytest.mark.parametrize(
    "payload",
    [
        "[]",
        "null",
        "not json",
        '{"version": 2, "tailnet.auto-serve": true}',
        '{"version": 1, "tailnet.auto-serve": "true"}',
        '{"version": 1, "tailnet.auto-serve": 1}',
        '{"version": 1, "tailnet.editor-port": 0}',
        '{"version": 1, "tailnet.editor-port": true}',
        '{"version": 1, "tailnet.editor-port": "9392"}',
        '{"version": 1, "mcp.widget": "tiny"}',
        '{"version": 1, "mcp.widget": false}',
    ],
)
def test_malformed_entries_fall_back_to_defaults(prefs, payload):
    prefs.write_text(payload, encoding="utf-8")

    assert preferences.read() == DEFAULTS


def test_an_oversized_file_is_ignored(prefs):
    prefs.write_text(" " * (preferences.PREFERENCES_LIMIT + 1), encoding="utf-8")

    assert preferences.get("tailnet.auto-serve") is False


def test_unknown_keys_in_the_file_are_dropped_on_the_next_write(prefs):
    prefs.write_text(
        json.dumps({"version": 1, "tailnet.auto-serve": True, "rogue": {"deep": [1]}}),
        encoding="utf-8",
    )

    preferences.set_value("tailnet.editor-port", 9400)

    assert json.loads(prefs.read_text()) == {
        "version": 1,
        "tailnet.auto-serve": True,
        "tailnet.editor-port": 9400,
    }


def test_describe_reports_value_default_and_origin(prefs):
    preferences.set_value("tailnet.auto-serve", "true")

    entries = {entry["name"]: entry for entry in preferences.describe()}

    assert entries["tailnet.auto-serve"]["source"] == "file"
    assert entries["tailnet.auto-serve"]["value"] is True
    assert entries["tailnet.editor-port"]["source"] == "default"
    assert entries["tailnet.editor-port"]["value"] == 9392
    assert entries["mcp.run-writes"]["value"] is False
    assert entries["mcp.installed-clients"]["value"] == []
    assert all(entry["summary"] for entry in entries.values())


def test_mcp_installed_clients_round_trip(prefs):
    preferences.add_mcp_client("grok-build")
    preferences.add_mcp_client("codex")
    preferences.add_mcp_client("grok-build")

    assert preferences.mcp_installed_clients() == ["grok-build", "codex"]
    assert json.loads(prefs.read_text())["mcp.installed-clients"] == ["grok-build", "codex"]

    preferences.remove_mcp_client("grok-build")
    assert preferences.mcp_installed_clients() == ["codex"]
    preferences.remove_mcp_client("missing")
    assert preferences.mcp_installed_clients() == ["codex"]
