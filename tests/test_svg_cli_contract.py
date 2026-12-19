from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from notesctl import cli
from notesctl import paper as paper_mod
from notesctl import pencilkit
from notesctl import private as private_mod
from notesctl import svg_import


NOTE_UUID = "00000000-0000-0000-0000-000000000001"
FIXTURES = Path(__file__).parent / "fixtures" / "svg"
SHOWCASE = Path(__file__).parents[1] / "examples" / "svg-showcase"


# Per-asset ceilings intentionally leave room for small art-directed revisions
# while keeping accidental complexity growth well below global importer limits.
SHOWCASE_ASSET_MATRIX = [
    (
        "colosseum-color.svg",
        "lossy",
        ["paint-approximation", "geometry-approximation"],
        (10_000, 4_000, 28_500, 2_500, 0, 200_000),
        (3_272, 18_990),
    ),
    ("colosseum-coloring-page.svg", "safe", [], (8_000, 160, 11_500, 2_500, 0, 0), (81, 7_509)),
    (
        "corgi-color.svg",
        "lossy",
        ["paint-approximation", "geometry-approximation"],
        (10_000, 3_500, 21_000, 3_000, 0, 200_000),
        (2_676, 13_772),
    ),
    ("corgi-coloring-page.svg", "safe", [], (8_000, 128, 9_500, 3_000, 0, 0), (69, 6_046)),
    (
        "game-boy-1989-color.svg",
        "lossy",
        ["paint-approximation", "geometry-approximation"],
        (8_000, 3_000, 12_000, 1_500, 0, 100_000),
        (2_046, 7_884),
    ),
    (
        "game-boy-1989-coloring-page.svg",
        "lossy",
        ["geometry-approximation"],
        (6_000, 96, 8_500, 1_200, 0, 0),
        (46, 5_577),
    ),
    (
        "mandala-color.svg",
        "lossy",
        ["paint-approximation", "geometry-approximation"],
        (12_000, 3_000, 27_500, 5_000, 0, 150_000),
        (2_279, 18_185),
    ),
    ("mandala-coloring-page.svg", "safe", [], (12_000, 192, 17_000, 5_000, 0, 0), (164, 11_124)),
]

COLORING_PAGE_ASSETS = (
    "colosseum-coloring-page.svg",
    "corgi-coloring-page.svg",
    "game-boy-1989-coloring-page.svg",
    "mandala-coloring-page.svg",
)
COLORING_PAGE_STROKE = "#171717"


def _forbid_notes_and_helper(monkeypatch) -> None:
    monkeypatch.setattr(
        cli,
        "NotesStore",
        lambda *_args, **_kwargs: pytest.fail("SVG analysis opened NotesStore"),
    )
    monkeypatch.setattr(
        private_mod,
        "require_private",
        lambda *_args, **_kwargs: pytest.fail("SVG analysis checked the private helper"),
    )
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda *_args, **_kwargs: pytest.fail("SVG analysis called the private helper"),
    )


def test_svg_analysis_is_local_nonmutating_and_omits_the_drawing(
    monkeypatch, capsys
):
    _forbid_notes_and_helper(monkeypatch)
    source = FIXTURES / "accept_stroke_parrot.svg"

    assert cli.main(["--json", "paper", "--analyze-svg", str(source)]) == 0

    receipt = json.loads(capsys.readouterr().out)
    assert receipt["status"] == "ok"
    assert receipt["classification"] == "safe"
    assert receipt["defaultWriteAllowed"] is True
    assert receipt["analysisDigest"].startswith("sha256:")
    assert "drawing" not in receipt
    assert "drawing" not in receipt["analysis"]


@pytest.mark.parametrize(
    ("filename", "classification", "required_losses", "ceilings", "exact_counts"),
    SHOWCASE_ASSET_MATRIX,
    ids=[entry[0] for entry in SHOWCASE_ASSET_MATRIX],
)
def test_showcase_asset_matrix_through_public_local_analyzer(
    filename,
    classification,
    required_losses,
    ceilings,
    exact_counts,
    monkeypatch,
    capsys,
):
    _forbid_notes_and_helper(monkeypatch)
    source = SHOWCASE / filename

    assert cli.main(["--json", "paper", "--analyze-svg", str(source)]) == 0

    receipt = json.loads(capsys.readouterr().out)
    analysis = receipt["analysis"]
    counts = analysis["counts"]
    source_bytes, strokes, points, geometry_work, dash_work, scan_work = ceilings
    assert receipt["status"] == "ok"
    assert receipt["classification"] == classification
    assert analysis["classification"] == classification
    assert receipt["requiredLosses"] == required_losses
    assert analysis["requiredLosses"] == required_losses
    assert receipt["importable"] is True
    assert receipt["analysisDigest"] == analysis["analysisDigest"]
    assert "drawing" not in receipt
    assert (counts["strokes"]["used"], counts["points"]["used"]) == exact_counts
    assert analysis["source"]["bytes"] == source.stat().st_size
    assert analysis["source"]["bytes"] <= source_bytes
    for key, ceiling, maximum in (
        ("strokes", strokes, svg_import.MAX_OUTPUT_STROKES),
        ("points", points, svg_import.MAX_OUTPUT_POINTS),
        ("geometryWork", geometry_work, svg_import.MAX_PATH_SEGMENTS),
        ("dashWork", dash_work, svg_import.MAX_DASH_WORK),
        ("scanWork", scan_work, svg_import.MAX_SCAN_WORK),
    ):
        assert counts[key]["used"] <= ceiling
        assert counts[key]["max"] == maximum
        if key.endswith("Work"):
            assert analysis["limits"][key] == maximum


@pytest.mark.parametrize("filename", COLORING_PAGE_ASSETS)
def test_coloring_page_assets_are_fill_free_monochrome(filename):
    root = ET.parse(SHOWCASE / filename).getroot()
    paints = {"fill": set(), "stroke": set()}

    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] == "style":
            pytest.fail(f"{filename} uses a stylesheet outside the paint audit")

        for property_name in paints:
            value = element.get(property_name)
            if value is not None:
                paints[property_name].add(value.strip().lower())

        for declaration in element.get("style", "").split(";"):
            property_name, separator, value = declaration.partition(":")
            property_name = property_name.strip().lower()
            if separator and property_name in paints:
                paints[property_name].add(value.strip().lower())

    assert paints["fill"] <= {"none", "transparent"}
    assert paints["stroke"] <= {
        "none",
        "transparent",
        COLORING_PAGE_STROKE,
    }
    assert COLORING_PAGE_STROKE in paints["stroke"]


@pytest.mark.parametrize(
    "extra",
    [
        [NOTE_UUID],
        ["--private"],
        ["--svg"],
        ["--png", "out.png"],
        ["--from-svg", "other.svg"],
        ["--drawing-json", "drawing.json"],
        ["--scope-guard", "{}"],
        ["--if-folder-identifier", "DefaultFolder-CloudKit"],
        ["--if-svg-analysis", "sha256:" + "0" * 64],
        ["--allow-svg-loss", "paint-approximation"],
    ],
)
def test_svg_analysis_rejects_every_incompatible_argument_before_input_read(
    extra, monkeypatch, capsys
):
    monkeypatch.setattr(
        cli,
        "read_private_input_file",
        lambda *_args, **_kwargs: pytest.fail("invalid analyzer arguments read input"),
    )
    _forbid_notes_and_helper(monkeypatch)

    assert cli.main(
        ["--json", "paper", "--analyze-svg", "missing.svg", *extra]
    ) == 1

    error = json.loads(capsys.readouterr().out)
    assert error["code"] == "invalid_request"
    assert "--analyze-svg" in error["message"]


@pytest.mark.parametrize(
    "argv",
    [
        ["paper"],
        ["paper", "--svg"],
        ["paper", "--png", "out.png"],
        ["paper", "--from-svg", "drawing.svg", "--private"],
        ["paper", "--drawing-json", "drawing.json", "--private"],
    ],
)
def test_every_non_analyzer_paper_mode_requires_note_id_before_input_read(
    argv, monkeypatch, capsys
):
    monkeypatch.setattr(
        cli,
        "read_private_input_file",
        lambda *_args, **_kwargs: pytest.fail("missing NOTE_ID read input"),
    )
    _forbid_notes_and_helper(monkeypatch)

    assert cli.main(["--json", *argv]) == 1
    error = json.loads(capsys.readouterr().out)
    assert error["code"] == "invalid_request"
    assert "requires NOTE_ID" in error["message"]


@pytest.mark.parametrize(
    ("flag", "expected_message"),
    [
        (
            ["--if-svg-analysis", "sha256:" + "0" * 64],
            "paper --if-svg-analysis requires --from-svg",
        ),
        (
            ["--allow-svg-loss", "paint-approximation"],
            "paper --allow-svg-loss requires --from-svg",
        ),
        (
            [
                "--if-svg-analysis",
                "sha256:" + "0" * 64,
                "--allow-svg-loss",
                "paint-approximation",
            ],
            "paper --if-svg-analysis, --allow-svg-loss require --from-svg",
        ),
    ],
)
def test_svg_write_policy_flags_require_from_svg(flag, expected_message, capsys):
    assert cli.main(["--json", "paper", NOTE_UUID, *flag]) == 1
    error = json.loads(capsys.readouterr().out)
    assert error["code"] == "invalid_request"
    assert error["message"] == expected_message


def _capture_svg_write(monkeypatch, result_data: dict | None = None) -> list[dict]:
    calls: list[dict] = []
    monkeypatch.setattr(private_mod, "require_private", lambda _enabled: None)
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda payload, timeout=30: calls.append(payload)
        or private_mod.PrivateResult("updated", result_data or {"attachmentIdentifier": "A"}),
    )
    monkeypatch.setattr(
        cli,
        "NotesStore",
        lambda *_args, **_kwargs: pytest.fail("SVG creation opened NotesStore"),
    )
    return calls


def test_safe_svg_write_sends_only_normalized_drawing_and_merges_receipt(
    monkeypatch, capsys
):
    calls = _capture_svg_write(monkeypatch)
    source = FIXTURES / "accept_stroke_parrot.svg"

    assert cli.main(
        ["--json", "--private", "paper", NOTE_UUID, "--from-svg", str(source)]
    ) == 0

    assert len(calls) == 1
    request = calls[0]
    assert set(request) == {"action", "identifier", "drawing"}
    assert request["action"] == "add_paper"
    assert request["identifier"] == NOTE_UUID
    assert request["drawing"]["strokes"]
    assert request["drawing"]["shapes"] == []
    assert "svg" not in request
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["svgAnalysis"]["classification"] == "safe"
    assert receipt["svgAnalysis"]["acceptedLosses"] == []
    assert "drawing" not in receipt["svgAnalysis"]


def test_lossy_svg_requires_exact_digest_and_every_loss_mode(
    monkeypatch, tmp_path, capsys
):
    source = tmp_path / "fill.svg"
    source.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg"><rect width="10" height="10"/></svg>',
        encoding="utf-8",
    )
    plan = svg_import.analyze_svg(source.read_text(encoding="utf-8"))
    calls = _capture_svg_write(monkeypatch)

    base = ["--json", "--private", "paper", NOTE_UUID, "--from-svg", str(source)]
    assert cli.main(base) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "svg_lossy_import_refused"

    assert cli.main([*base, "--allow-svg-loss", "paint-approximation"]) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "svg_analysis_required"

    assert cli.main(
        [
            *base,
            "--if-svg-analysis",
            "sha256:" + "0" * 64,
            "--allow-svg-loss",
            "paint-approximation",
        ]
    ) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "svg_analysis_conflict"

    assert cli.main(
        [
            *base,
            "--if-svg-analysis",
            plan.analysis_digest,
            "--allow-svg-loss",
            "paint-approximation",
            "--allow-svg-loss",
            "drop-content",
        ]
    ) == 1
    unexpected = json.loads(capsys.readouterr().out)
    assert unexpected["code"] == "svg_lossy_import_refused"
    assert unexpected["details"]["unexpectedLosses"] == ["drop-content"]
    assert calls == []

    assert cli.main(
        [
            *base,
            "--if-svg-analysis",
            plan.analysis_digest,
            "--allow-svg-loss",
            "paint-approximation",
            "--allow-svg-loss",
            "paint-approximation",
        ]
    ) == 0
    success = json.loads(capsys.readouterr().out)
    assert success["svgAnalysis"]["acceptedLosses"] == ["paint-approximation"]
    assert len(calls) == 1


def test_lossy_svg_policy_failure_precedes_missing_helper_probe(
    monkeypatch, tmp_path, capsys
):
    source = tmp_path / "fill.svg"
    source.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg"><rect width="10" height="10"/></svg>',
        encoding="utf-8",
    )
    helper_checks: list[bool] = []
    monkeypatch.setattr(
        private_mod,
        "private_available",
        lambda: helper_checks.append(True) or False,
    )

    assert cli.main(
        ["--json", "--private", "paper", NOTE_UUID, "--from-svg", str(source)]
    ) == 1

    error = json.loads(capsys.readouterr().out)
    assert error["code"] == "svg_lossy_import_refused"
    assert helper_checks == []


def test_invalid_drawing_json_precedes_missing_helper_probe(
    monkeypatch, tmp_path, capsys
):
    source = tmp_path / "drawing.json"
    source.write_text('{"drawing":[]}', encoding="utf-8")
    helper_checks: list[bool] = []
    monkeypatch.setattr(
        private_mod,
        "private_available",
        lambda: helper_checks.append(True) or False,
    )

    assert cli.main(
        [
            "--json",
            "--private",
            "paper",
            NOTE_UUID,
            "--drawing-json",
            str(source),
        ]
    ) == 1

    error = json.loads(capsys.readouterr().out)
    assert error["code"] == "invalid_request"
    assert "must be an object" in error["message"]
    assert helper_checks == []


def test_digest_without_allowances_is_a_strict_safe_source_guard(
    monkeypatch, capsys
):
    source = FIXTURES / "accept_stroke_parrot.svg"
    plan = svg_import.analyze_svg(source.read_text(encoding="utf-8"))
    calls = _capture_svg_write(monkeypatch)
    base = ["--json", "--private", "paper", NOTE_UUID, "--from-svg", str(source)]

    assert cli.main([*base, "--if-svg-analysis", "sha256:" + "0" * 64]) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "svg_analysis_conflict"
    assert calls == []

    assert cli.main([*base, "--if-svg-analysis", plan.analysis_digest]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "updated"
    assert len(calls) == 1


def test_digest_drift_to_nonimportable_svg_reports_conflict_before_importability(
    monkeypatch, tmp_path, capsys
):
    source = tmp_path / "drift.svg"
    source.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg"><line x1="1" y1="1" '
        'x2="2" y2="2" fill="none" stroke="black" stroke-linecap="round" '
        'stroke-linejoin="round"/></svg>',
        encoding="utf-8",
    )
    prior = svg_import.analyze_svg(source.read_text(encoding="utf-8"))
    source.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg"><defs><path id="x" '
        'd="M0 0L1 1"/></defs></svg>',
        encoding="utf-8",
    )
    calls = _capture_svg_write(monkeypatch)

    assert cli.main(
        [
            "--json",
            "--private",
            "paper",
            NOTE_UUID,
            "--from-svg",
            str(source),
            "--if-svg-analysis",
            prior.analysis_digest,
        ]
    ) == 1

    error = json.loads(capsys.readouterr().out)
    assert error["code"] == "svg_analysis_conflict"
    assert error["details"]["providedDigest"] == prior.analysis_digest
    assert error["details"]["analysisDigest"] != prior.analysis_digest
    assert error["details"]["classification"] == "unsupported"
    assert calls == []


def test_svg_without_drawable_output_has_a_stable_error(
    monkeypatch, tmp_path, capsys
):
    source = tmp_path / "empty.svg"
    source.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg"><defs><path id="x" d="M0 0L1 1"/></defs></svg>',
        encoding="utf-8",
    )
    calls = _capture_svg_write(monkeypatch)

    assert cli.main(
        ["--json", "--private", "paper", NOTE_UUID, "--from-svg", str(source)]
    ) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "svg_not_importable"
    assert calls == []


def test_analyzer_file_limit_is_exact_and_typed(monkeypatch, tmp_path, capsys):
    _forbid_notes_and_helper(monkeypatch)
    prefix = '<svg xmlns="http://www.w3.org/2000/svg"><!--'
    suffix = "--></svg>"
    exact = prefix + "x" * (
        private_mod.MAX_INPUT_BYTES - len(prefix.encode()) - len(suffix.encode())
    ) + suffix
    source = tmp_path / "exact.svg"
    source.write_text(exact, encoding="utf-8")

    assert cli.main(["--json", "paper", "--analyze-svg", str(source)]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["analysis"]["source"]["bytes"] == private_mod.MAX_INPUT_BYTES

    source.write_text(exact + " ", encoding="utf-8")
    assert cli.main(["--json", "paper", "--analyze-svg", str(source)]) == 1
    error = json.loads(capsys.readouterr().out)
    assert error["code"] == "invalid_request"
    assert "byte input limit" in error["message"]


def test_analyzer_preserves_svg_parser_error_codes(monkeypatch, tmp_path, capsys):
    _forbid_notes_and_helper(monkeypatch)
    source = tmp_path / "bad.svg"
    source.write_text("<svg><path></svg>", encoding="utf-8")

    assert cli.main(["--json", "paper", "--analyze-svg", str(source)]) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "invalid_svg"


class _DrawingNoteStore:
    def __init__(self, note):
        self.note = note

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def get_note(self, _note_id):
        return self.note

    def attachment_mergeable_data(self, attachment_id):
        return f"drawing-{attachment_id}".encode()


@pytest.mark.parametrize("command", ["drawing", "paper"])
def test_drawing_and_paper_svg_export_several_drawings_as_one_document(
    command, monkeypatch, capsys
):
    black = {"red": 0, "green": 0, "blue": 0, "alpha": 1.0}
    drawings = [
        {"strokes": [{"color": black, "width": 2, "points": [{"x": 0, "y": 0}, {"x": 100, "y": 50}]}]},
        {"strokes": [{"color": black, "width": 2, "points": [{"x": 10, "y": 10}, {"x": 40, "y": 70}]}]},
    ]
    note = {
        "id": 42,
        "identifier": "NOTE",
        "attachments": [
            {"id": 1, "identifier": "A", "kind": "drawing", "uti": "com.apple.drawing.2"},
            {"id": 2, "identifier": "B", "kind": "drawing", "uti": "com.apple.drawing.2"},
        ],
    }
    monkeypatch.setattr(cli, "NotesStore", lambda: _DrawingNoteStore(note))
    monkeypatch.setattr(cli.read_broker_mod, "force_requested", lambda: False)
    monkeypatch.setattr(cli.read_broker_mod, "routing_available", lambda: False)
    monkeypatch.setattr(
        pencilkit,
        "decode_blob",
        lambda blob: drawings[int(blob.decode().rsplit("-", 1)[1]) - 1],
    )
    monkeypatch.setattr(
        paper_mod,
        "decode_note_papers",
        lambda _store, _note_id: {"noteId": 42, "drawings": drawings},
    )

    assert cli.main(["--json", command, "42", "--svg"]) == 0

    payload = json.loads(capsys.readouterr().out)
    root = ET.fromstring(payload["svg"])
    namespace = "{http://www.w3.org/2000/svg}"
    assert payload["drawingCount"] == 2
    assert root.tag == f"{namespace}svg"
    assert root.get("viewBox") == "0 0 102 130"
    assert len(root.findall(f"{namespace}g/{namespace}svg")) == 2
    assert len(svg_import.analyze_svg(payload["svg"]).drawing["strokes"]) == 2
