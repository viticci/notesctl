import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from scripts import live_template_smoke as smoke


def fixtures(tmp_path):
    return smoke.write_local_fixtures(tmp_path)


def identity():
    return smoke.new_run_identity(stamp="20260710T120000Z", token="abcdef12")


def test_run_identity_is_unique_scoped_and_template_safe():
    first = identity()
    second = smoke.new_run_identity(stamp="20260710T120000Z", token="12345678")

    assert first.run_id == "20260710T120000Z-abcdef12"
    assert first.prefix == "NotesCTL QA 20260710T120000Z-abcdef12"
    assert first.template_slug == "live-smoke-20260710t120000z-abcdef12"
    assert first != second
    assert len(first.template_slug) <= 64


def test_template_has_exact_shortcode_and_inner_to_outer_order():
    template = smoke.smoke_template(identity())

    assert template["rules"]["block.dashed"]["before"] == "~ "
    assert template["rules"]["inline.color"]["value"] == "[color={{color}}]{{content}}[/color]"
    assert template["rules"]["inline.highlight.blue"] == {
        "mode": "wrap",
        "before": "[callout]",
        "after": "[/callout]",
    }
    assert template["inlineOrder"].index("bold") < template["inlineOrder"].index("highlight")
    assert template["options"] == {
        "richLinkImages": True,
        "richLinkImageCaption": "followingItalicParagraph",
    }


def test_matrix_is_the_exact_twenty_case_contract(tmp_path):
    cases = smoke.build_matrix(fixtures(tmp_path))

    assert [case.number for case in cases] == list(range(1, 21))
    assert len({case.name for case in cases}) == 20
    # A divider now composes as a native inline attachment with no warning.
    assert cases[0].expected_compose_warnings == ()
    assert cases[4].blocks[0]["type"] == "dashed"
    assert cases[15].expected_fragments == (smoke.BLUE_SHORTCODE,)
    assert len(cases[16].expected_urls) == 5
    assert [block["type"] for block in cases[16].blocks[-2:]] == ["link", "body"]
    assert cases[16].expected_fragments[-1] == (
        f"![{smoke.RICH_IMAGE_CAPTION}]({smoke.RICH_IMAGE_URL})"
    )
    assert cases[16].forbidden_fragments == (f"*{smoke.RICH_IMAGE_CAPTION}*",)
    assert [block["type"] for block in cases[17].blocks] == ["body", "attachment", "attachment"]
    assert cases[18].blocks[0]["rows"] == [
        ["Feature", "Status"],
        ["Templates", "Pass"],
        ["Assets", "Pass"],
    ]
    assert cases[19].blocks == [{"type": "body", "text": "QA20 PaperKit triangle"}]
    smoke.verify_safe_title_budget(identity(), cases)
    assert max(len(case.title(identity().prefix)) for case in cases) <= smoke.SAFE_LIVE_TITLE_LENGTH


def test_safe_title_budget_rejects_an_oversized_run_token(tmp_path):
    cases = smoke.build_matrix(fixtures(tmp_path))
    oversized = smoke.new_run_identity(
        stamp="20260710T120000Z",
        token="abcdef0123456789abcdef0123456789",
    )

    with pytest.raises(smoke.SmokeFailure, match="safety limit"):
        smoke.verify_safe_title_budget(oversized, cases)


def test_every_case_has_enforced_markdown_evidence(tmp_path):
    prefix = identity().prefix
    for case in smoke.build_matrix(fixtures(tmp_path)):
        title = case.title(prefix)
        body = "\n\n".join(case.expected_fragments)
        if case.number == 1:
            body = "QA01 Before divider\n\n---\n\nQA01 After divider"
        for url in case.expected_urls:
            if url not in body:
                body += f"\n\n{url}"
        markdown = f"# {title}\n\n{body}\n"
        smoke.verify_markdown_case(case, title, markdown)


def test_blue_shortcode_precedence_and_count_are_exact(tmp_path):
    case = smoke.build_matrix(fixtures(tmp_path))[15]
    title = case.title(identity().prefix)

    smoke.verify_markdown_case(case, title, f"# {title}\n\n{smoke.BLUE_SHORTCODE}\n")
    with pytest.raises(smoke.SmokeFailure, match="fragment|precedence"):
        smoke.verify_markdown_case(
            case,
            title,
            f"# {title}\n\n**[callout]QA16 Blue advisory[/callout]**\n",
        )


def test_image_rich_link_caption_must_be_consumed_once(tmp_path):
    case = smoke.build_matrix(fixtures(tmp_path))[16]
    title = case.title(identity().prefix)
    body = "\n\n".join(case.expected_fragments)
    for url in case.expected_urls:
        if url not in body:
            body += f"\n\n{url}"

    smoke.verify_markdown_case(case, title, f"# {title}\n\n{body}\n")
    with pytest.raises(smoke.SmokeFailure, match="forbidden Markdown fragment"):
        smoke.verify_markdown_case(
            case,
            title,
            f"# {title}\n\n{body}\n\n*{smoke.RICH_IMAGE_CAPTION}*\n",
        )


def test_attachment_verifier_checks_links_stable_names_and_content_hashes(tmp_path):
    sources = {
        "image": tmp_path / "source.png",
        "file": tmp_path / "source.toml",
    }
    sources["image"].write_bytes(b"png bytes")
    sources["file"].write_bytes(b"toml bytes")
    output = tmp_path / "18.md"
    assets = tmp_path / "18.assets"
    assets.mkdir()
    image = assets / "qa18-image-1234abcd.png"
    document = assets / "pyproject-90abcdef.toml"
    image.write_bytes(sources["image"].read_bytes())
    document.write_bytes(sources["file"].read_bytes())
    markdown = (
        "![qa18](18.assets/qa18-image-1234abcd.png)\n\n"
        "[pyproject](18.assets/pyproject-90abcdef.toml)\n"
    )
    output.write_text(markdown)

    verified = smoke.verify_attachment_export(
        markdown=markdown,
        output_path=output,
        assets_dir=assets,
        payload_assets=[str(image), str(document)],
        sources=sources,
    )

    assert verified == [image.resolve(), document.resolve()]
    document.write_bytes(b"changed")
    with pytest.raises(smoke.SmokeFailure, match="hashes differ"):
        smoke.verify_attachment_export(
            markdown=markdown,
            output_path=output,
            assets_dir=assets,
            payload_assets=[str(image), str(document)],
            sources=sources,
        )


def test_paper_verifier_requires_one_hashed_valid_svg(tmp_path):
    output = tmp_path / "20.md"
    assets = tmp_path / "20.assets"
    assets.mkdir()
    drawing = assets / "triangle-a1b2c3d4.svg"
    drawing.write_text('<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0"/></svg>')
    markdown = "![triangle](20.assets/triangle-a1b2c3d4.svg)\n"
    output.write_text(markdown)

    assert smoke.verify_paper_export(
        markdown=markdown,
        output_path=output,
        assets_dir=assets,
        payload_assets=[str(drawing)],
    ) == drawing.resolve()

    drawing.write_text("not xml")
    with pytest.raises(smoke.SmokeFailure, match="valid SVG XML"):
        smoke.verify_paper_export(
            markdown=markdown,
            output_path=output,
            assets_dir=assets,
            payload_assets=[str(drawing)],
        )


def test_exact_owned_notes_never_claims_unexpected_prefix_matches():
    prefix = identity().prefix
    expected = {f"{prefix} 01 body-divider-body"}
    results = [
        {"title": f"{prefix} 01 body-divider-body", "identifier": "OWNED"},
        {"title": f"{prefix} surprise", "identifier": "UNKNOWN"},
        {"title": "someone else's note", "identifier": "OTHER"},
    ]

    owned, unexpected = smoke.exact_owned_notes(results, prefix=prefix, expected_titles=expected)

    assert owned == {f"{prefix} 01 body-divider-body": ["OWNED"]}
    assert unexpected == [f"{prefix} surprise"]


def test_exact_live_truncated_title_shape_is_narrowly_supported():
    expected = "NotesCTL Template Smoke 20260709T233445Z-781c118de6 01 body-divider-body"
    actual = "NotesCTL Template Smoke 20260709T233445Z-781c118de6 01 body-divider…"

    assert len(expected) == 72
    assert len(actual) == 68
    assert smoke.displayed_title_matches_expected(actual, expected) is True
    assert smoke.displayed_title_matches_expected(actual[:-2] + "…", expected) is False
    assert smoke.displayed_title_matches_expected(expected[:67] + "...", expected) is False


def make_harness(tmp_path, cli, *, selected_case=1):
    local_fixtures = fixtures(tmp_path)
    case = smoke.build_matrix(local_fixtures)[selected_case - 1]
    harness = smoke.LiveTemplateHarness(
        cli=cli,
        identity=identity(),
        temp_dir=tmp_path,
        fixtures=local_fixtures,
        cases=[case],
        poll_timeout=0.02,
        poll_interval=0.001,
        verbose=False,
    )
    harness.expected_account_id = 3
    harness.expected_folder_id = 1
    return harness, case


def case01_note(*, title, displayed=None, identifier="OWNED", complete=True):
    after = "\nQA01 After divider" if complete else ""
    blocks = [
        {"style": "title", "text": title, "runs": [{"text": title}]},
        {"style": "body", "text": "QA01 Before divider"},
    ]
    if complete:
        blocks.append({"style": "body", "text": "QA01 After divider"})
    return {
        "id": 3466,
        "identifier": identifier,
        "title": displayed or title,
        "titleSource": "title",
        "folderId": 1,
        "folder": "Notes",
        "accountId": 3,
        "account": "iCloud",
        "created": datetime.now(timezone.utc).isoformat(),
        "body": f"{title}\nQA01 Before divider{after}",
        "blocks": blocks,
        "attachments": [],
    }


def result(args, returncode, payload):
    return smoke.CommandResult(
        tuple(["notesctl", *args]),
        returncode,
        payload,
        json.dumps(payload),
        "",
    )


def test_readiness_accepts_exact_observed_truncation_but_requires_full_structure(tmp_path):
    class UnusedCLI:
        pass

    harness, case = make_harness(tmp_path, UnusedCLI())
    expected = "NotesCTL Template Smoke 20260709T233445Z-781c118de6 01 body-divider-body"
    displayed = "NotesCTL Template Smoke 20260709T233445Z-781c118de6 01 body-divider…"
    note = case01_note(title=expected, displayed=displayed)

    assert harness._verified_snapshot(
        note=note,
        identifier="OWNED",
        title=expected,
        case=case,
        extra_ready=None,
    ) is True

    note["blocks"][0]["text"] = displayed
    note["blocks"][0]["runs"] = [{"text": displayed}]
    note["body"] = f"{displayed}\nQA01 Before divider\nQA01 After divider"
    assert harness._verified_snapshot(
        note=note,
        identifier="OWNED",
        title=expected,
        case=case,
        extra_ready=None,
    ) is False


def test_wrong_uuid_never_becomes_verified_owned(tmp_path):
    class UnusedCLI:
        pass

    harness, case = make_harness(tmp_path, UnusedCLI())
    title = case.title(harness.identity.prefix)
    note = case01_note(title=title, identifier="WRONG")

    assert harness._verified_snapshot(
        note=note,
        identifier="EXPECTED",
        title=title,
        case=case,
        extra_ready=None,
    ) is False


def test_duplicate_exact_title_is_terminal_and_no_uuid_is_claimed(tmp_path):
    class DuplicateCLI:
        def run(self, args, *, input_value=None, allow_failure=False):
            title = case.title(harness.identity.prefix)
            payload = [
                {"title": title, "identifier": "ONE"},
                {"title": title, "identifier": "TWO"},
            ]
            return result(args, 0, payload)

    cli = DuplicateCLI()
    harness, case = make_harness(tmp_path, cli)
    title = case.title(harness.identity.prefix)

    with pytest.raises(smoke.SmokeFailure, match="duplicate title"):
        harness._inspect_ambiguous_compose(case, title)
    assert harness.candidate_identifiers == {}
    assert harness.verified_owned == {}


class CleanupCLI:
    def __init__(self, search_hits, *, show_payloads=None):
        self.search_hits = search_hits
        self.show_payloads = dict(show_payloads or {})
        self.calls = []

    def run(self, args, *, input_value=None, allow_failure=False):
        self.calls.append(list(args))
        if args[:2] == ["--private", "delete"]:
            return result(args, 0, {"status": "deleted"})
        if args[0] == "show":
            identifier = args[1]
            if identifier in self.show_payloads:
                return result(args, 0, self.show_payloads[identifier])
            return result(args, 1, {"status": "error", "message": f"No active note found: {identifier}"})
        if args[0] == "search":
            return result(args, 0, self.search_hits)
        raise AssertionError(args)


def test_verified_uuid_cleanup_ignores_changed_or_truncated_search_title(tmp_path):
    cli = CleanupCLI([])
    harness, case = make_harness(tmp_path, cli)
    title = case.title(harness.identity.prefix)
    created = smoke.CreatedNote(case, title, "VERIFIED", 10)
    harness.verified_owned[title] = created
    harness.compose_attempted = True
    # Search can lag behind deletion and can expose a changed/truncated display
    # title. UUID ownership remains authoritative after the earlier full show.
    cli.search_hits = [{"title": f"{harness.identity.prefix} 01 changed…", "identifier": "VERIFIED"}]
    cleanup = smoke.CleanupState()

    harness.cleanup_notes(cleanup)

    deletes = [call for call in cli.calls if call[:2] == ["--private", "delete"]]
    assert deletes == [["--private", "delete", "VERIFIED"]]
    assert cleanup.notes_verified_absent is True
    assert cleanup.unknown_prefix_hits == []
    assert cleanup.errors == []


def test_verified_uuid_cleanup_accepts_exact_note_in_recently_deleted(tmp_path):
    cli = CleanupCLI(
        [],
        show_payloads={
            "VERIFIED": {
                "identifier": "VERIFIED",
                "folder": "Recently Deleted",
            }
        },
    )
    harness, case = make_harness(tmp_path, cli)
    title = case.title(harness.identity.prefix)
    harness.verified_owned[title] = smoke.CreatedNote(case, title, "VERIFIED", 10)
    harness.compose_attempted = True
    cleanup = smoke.CleanupState()

    harness.cleanup_notes(cleanup)

    assert cleanup.notes_verified_absent is True
    assert cleanup.errors == []


def test_unknown_prefix_hit_is_reported_and_never_deleted(tmp_path):
    cli = CleanupCLI([])
    harness, case = make_harness(tmp_path, cli)
    title = case.title(harness.identity.prefix)
    harness.verified_owned[title] = smoke.CreatedNote(case, title, "VERIFIED", 10)
    harness.compose_attempted = True
    cli.search_hits = [
        {"title": title, "identifier": "VERIFIED"},
        {"title": title, "identifier": "UNKNOWN"},
    ]
    cleanup = smoke.CleanupState()

    harness.cleanup_notes(cleanup)

    deletes = [call for call in cli.calls if call[:2] == ["--private", "delete"]]
    assert deletes == [["--private", "delete", "VERIFIED"]]
    assert cleanup.unknown_prefix_hits == [{"title": title, "uuid": "UNKNOWN"}]
    assert any("left untouched" in message for message in cleanup.errors)


def test_partial_case01_candidate_is_unready_and_never_deleted(tmp_path):
    cli = CleanupCLI([])
    harness, case = make_harness(tmp_path, cli)
    title = case.title(harness.identity.prefix)
    partial = case01_note(title=title, identifier="CANDIDATE", complete=False)
    cli.show_payloads["CANDIDATE"] = partial
    cli.search_hits = [{"title": title, "identifier": "CANDIDATE"}]
    harness.candidate_identifiers[title] = "CANDIDATE"
    harness.compose_attempted = True
    cleanup = smoke.CleanupState()

    harness.cleanup_notes(cleanup)

    assert not any(call[:2] == ["--private", "delete"] for call in cli.calls)
    assert cleanup.unverified_candidates == [{"title": title, "uuid": "CANDIDATE"}]
    assert cleanup.unknown_prefix_hits == [{"title": title, "uuid": "CANDIDATE"}]


def test_template_permission_failure_never_counts_as_absence(tmp_path):
    class PermissionCLI:
        def __init__(self):
            self.calls = []

        def run(self, args, *, input_value=None, allow_failure=False):
            self.calls.append(list(args))
            return result(args, 1, {"status": "error", "message": "permission denied"})

    cli = PermissionCLI()
    harness, _ = make_harness(tmp_path, cli)
    harness.template_owned = True
    cleanup = smoke.CleanupState()

    harness.cleanup_template(cleanup)

    assert cleanup.template_verified_absent is False
    assert cleanup.template_delete_attempted is False
    assert not any(call[:2] == ["template", "delete"] for call in cli.calls)
    assert any("permission denied" in message for message in cleanup.errors)


def test_notesctl_timeout_is_returned_for_state_inspection_when_allowed(monkeypatch):
    def timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(["notesctl"], 5)

    monkeypatch.setattr(smoke.subprocess, "run", timeout)
    cli = smoke.NotesCTL(["notesctl"], timeout=5)

    result = cli.run(["compose"], input_value={"blocks": []}, allow_failure=True)

    assert result.returncode == 124
    assert result.ok is False
    assert "not retried" in result.failure_text()


class RecordingExportCLI:
    def __init__(self, *, template_slug, title):
        self.template_slug = template_slug
        self.title = title
        self.calls = []
        self.payload = None

    def run(self, args, *, input_value=None, allow_failure=False):
        self.calls.append(list(args))
        assert input_value is None
        assert allow_failure is True
        output = Path(args[args.index("--output") + 1])
        output.write_text(f"# {self.title}\n\n## QA02 Heading\n\nQA02 Body\n")
        payload = {
            "status": "ok",
            "format": "markdown",
            "count": 1,
            "template": self.template_slug,
            "output": str(output.resolve()),
            "assets": [],
            "warnings": [],
        }
        self.payload = payload
        return smoke.CommandResult(("notesctl", *args), 0, payload, json.dumps(payload), "")


def test_export_argv_has_one_assets_dir_and_accepts_output_only_json(tmp_path):
    run_identity = identity()
    case = smoke.build_matrix(fixtures(tmp_path))[1]
    title = case.title(run_identity.prefix)
    cli = RecordingExportCLI(template_slug=run_identity.template_slug, title=title)
    harness = smoke.LiveTemplateHarness(
        cli=cli,
        identity=run_identity,
        temp_dir=tmp_path,
        fixtures=fixtures(tmp_path),
        cases=[case],
        poll_timeout=1,
        poll_interval=0.01,
        verbose=False,
    )
    created = smoke.CreatedNote(case, title, "UUID-2", 2)

    harness.export_case(created)

    argv = cli.calls[0]
    assert argv.count("--assets-dir") == 1
    assert argv[argv.index("--assets-dir") + 1] == str(tmp_path / "02.assets")
    assert "markdown" not in cli.payload
    assert len(harness.exports) == 1


def test_dry_run_never_invokes_notesctl_and_removes_temp_dir(tmp_path, monkeypatch, capsys):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("dry run invoked NotesCTL")

    monkeypatch.setattr(smoke.subprocess, "run", forbidden)

    assert smoke.main(["--dry-run", "--json", "--temp-root", str(tmp_path)]) == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["status"] == "dry-run"
    assert payload["willInvokeNotesCTL"] is False
    assert payload["willMutateNotes"] is False
    assert len(payload["notes"]) == 20
    assert payload["tempRemoved"] is True
    assert not Path(payload["tempDir"]).exists()


def test_live_execution_requires_an_explicit_account_and_folder():
    parser = smoke.build_parser()
    args = parser.parse_args(["--execute"])

    with pytest.raises(SystemExit):
        smoke._validate_args(parser, args)
