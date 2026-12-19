from __future__ import annotations

import argparse

from notesctl import read_broker
from notesctl.cli import build_parser
from tests.capability_policy import (
    EXPECTED_PARSER_FIELDS,
    PARSER_FIELD_POLICIES,
    PARTIAL_COMMAND_POLICIES,
    PROTOCOL_OPERATION_POLICIES,
    UNIVERSAL_BENIGN_FIELDS,
)


def _parser_inventory() -> tuple[
    dict[str, frozenset[str]], dict[tuple[str, str], tuple[str, ...]]
]:
    fields: dict[str, frozenset[str]] = {}
    options: dict[tuple[str, str], tuple[str, ...]] = {}

    def visit(parser: argparse.ArgumentParser, path: tuple[str, ...] = ()) -> None:
        current: set[str] = set()
        command = "/".join(path) if path else "<root>"
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                for name, child in action.choices.items():
                    visit(child, (*path, name))
                continue
            if (
                action.dest in UNIVERSAL_BENIGN_FIELDS
                or action.dest == argparse.SUPPRESS
            ):
                continue
            current.add(action.dest)
            key = (command, action.dest)
            assert key not in options, f"duplicate argparse destination: {key}"
            options[key] = tuple(action.option_strings)
        if current:
            fields[command] = frozenset(current)

    visit(build_parser())
    return fields, options


def test_parser_field_manifest_is_exhaustive() -> None:
    fields, _options = _parser_inventory()

    assert fields == EXPECTED_PARSER_FIELDS


def test_security_relevant_parser_fields_are_classified_exactly_once() -> None:
    _fields, actual_options = _parser_inventory()
    keys = [policy.key for policy in PARSER_FIELD_POLICIES]

    assert len(keys) == len(set(keys))
    for policy in PARSER_FIELD_POLICIES:
        assert policy.key in actual_options
        assert actual_options[policy.key] == policy.options


def test_hosted_path_surfaces_never_use_ambient_path_transport() -> None:
    forbidden = {"raw-path", "ambient-cwd", "host-path-resolution"}

    for policy in PARSER_FIELD_POLICIES:
        if policy.hosted and policy.surface in {
            "directory-output",
            "file-input",
            "file-output",
            "structured-file-input",
            "structured-inline-input",
        }:
            assert policy.transport not in forbidden


def test_paper_svg_analysis_source_is_caller_owned_and_local_only() -> None:
    policy = next(
        policy
        for policy in PARSER_FIELD_POLICIES
        if policy.key == ("paper", "analyze_svg")
    )

    assert policy.options == ("--analyze-svg",)
    assert policy.surface == "file-input"
    assert policy.owner == "caller"
    assert policy.access == "read"
    assert policy.transport == "local-file-only"
    assert policy.hosted is False


def test_partial_command_policy_matches_parser_and_runtime_router() -> None:
    policies = {policy.command: policy for policy in PARTIAL_COMMAND_POLICIES}

    assert len(policies) == len(PARTIAL_COMMAND_POLICIES)
    assert set(policies) == {"paragraph-link", "paper"}
    parser = build_parser()
    top_level = next(
        action
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
    )

    policy = policies["paragraph-link"]
    assert policy.selector_type == "subparser-choice"
    assert policy.selector_default is None
    command_parser = top_level.choices[policy.command]
    action_parser = next(
        action
        for action in command_parser._actions
        if isinstance(action, argparse._SubParsersAction)
        and action.dest == policy.selector_dest
    )
    parser_actions = frozenset(action_parser.choices)

    assert not policy.hosted_actions & policy.local_actions
    assert policy.hosted_actions | policy.local_actions == parser_actions
    assert policy.hosted_actions == read_broker.PARAGRAPH_LINK_HOSTED_ACTIONS
    assert policy.local_actions == read_broker.PARAGRAPH_LINK_LOCAL_ACTIONS
    assert policy.native_transaction_actions == frozenset(
        {"create", "heal", "resolve", "open"}
    )

    paper_policy = policies["paper"]
    assert paper_policy.selector_type == "option-presence"
    assert paper_policy.selector_default == "hosted"
    paper_parser = top_level.choices[paper_policy.command]
    selector = next(
        action
        for action in paper_parser._actions
        if action.dest == paper_policy.selector_dest
    )
    assert tuple(selector.option_strings) == ("--analyze-svg",)
    assert not paper_policy.hosted_actions & paper_policy.local_actions
    assert paper_policy.hosted_actions == read_broker.PAPER_HOSTED_MODES
    assert paper_policy.local_actions == read_broker.PAPER_LOCAL_MODES
    assert paper_policy.native_transaction_actions == frozenset()
    assert read_broker.is_namespace_allowed(
        argparse.Namespace(command="paper", analyze_svg=None)
    )
    assert not read_broker.is_namespace_allowed(
        argparse.Namespace(command="paper", analyze_svg="drawing.svg")
    )


def test_every_smart_folder_action_is_capability_hosted() -> None:
    parser = build_parser()

    create = parser.parse_args(
        [
            "smart-folder",
            "create",
            "Coding",
            "--query-json",
            '{"entity":"note","type":{"and":[{"tag":"Coding"}]}}',
        ]
    )
    delete = parser.parse_args(
        [
            "smart-folder",
            "delete",
            "00000000-0000-4000-8000-000000000000",
            "--if-title",
            "Coding",
            "--if-current-query-json",
            '{"entity":"note","type":{"and":[{"tag":"Coding"}]}}',
            "--if-account-identifier",
            "00000000-0000-4000-8000-000000000001",
            "--if-root",
            "--dry-run",
        ]
    )

    assert read_broker.is_namespace_allowed(create)
    assert read_broker.is_namespace_allowed(delete)


def test_rmfolder_is_capability_hosted_and_private_only() -> None:
    parser = build_parser()
    namespace = parser.parse_args(
        [
            "rmfolder",
            "00000000-0000-4000-8000-000000000000",
            "--if-title",
            "Old Folder",
            "--if-account-identifier",
            "00000000-0000-4000-8000-000000000001",
            "--if-root",
            "--dry-run",
        ]
    )

    assert read_broker.is_namespace_allowed(namespace)
    assert "rmfolder" in read_broker.PRIVATE_CONTRACT_COMMANDS
    assert "rmfolder" not in read_broker.PRIVATE_OPTIONAL_COMMANDS


def test_narrow_protocol_operation_policy_matches_runtime() -> None:
    assert len(PROTOCOL_OPERATION_POLICIES) == 1
    policy = PROTOCOL_OPERATION_POLICIES[0]

    assert policy.operation == read_broker.PARAGRAPH_LINK_NATIVE_OPERATION
    assert policy.actions == frozenset({"create", "heal"})
    assert policy.filesystem_paths == "forbidden"
