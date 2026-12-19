"""Deterministic native tests for fallback-PDF path and paint semantics."""

from __future__ import annotations

import json
import platform
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).parents[1]
SOURCE = ROOT / "notesctl-paperkit-decode.swift"
INFO_PLIST = ROOT / "notesctl-pencilkit-Info.plist"


def _pdf(content: str) -> bytes:
    stream = content.encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] "
        b"/Resources << >> /Contents 4 0 R >>",
        b"<< /Length %d >>\nstream\n" % len(stream)
        + stream
        + b"\nendstream",
    ]
    data = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for index, body in enumerate(objects, start=1):
        offsets.append(len(data))
        data.extend(f"{index} 0 obj\n".encode())
        data.extend(body)
        data.extend(b"\nendobj\n")
    xref = len(data)
    data.extend(f"xref\n0 {len(objects) + 1}\n".encode())
    data.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        data.extend(f"{offset:010d} 00000 n \n".encode())
    data.extend(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n"
        ).encode()
    )
    return bytes(data)


@pytest.fixture(scope="module")
def pdf_parser(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if sys.platform != "darwin" or int(platform.mac_ver()[0].split(".")[0]) < 27:
        pytest.skip("the full PaperKit decoder requires macOS 27+")
    build = tmp_path_factory.mktemp("paperkit-pdf-parser")
    test_source = build / "main.swift"
    test_source.write_bytes(SOURCE.read_bytes())
    binary = build / "pdf-parser"
    command = [
        "xcrun",
        "swiftc",
        "-warnings-as-errors",
        "-D",
        "NOTESCTL_PDF_TESTING",
        "-target",
        f"{platform.machine()}-apple-macosx27.0",
        "-O",
        "-framework",
        "Foundation",
        "-framework",
        "AppKit",
        "-framework",
        "CoreData",
        "-framework",
        "PaperKit",
        "-framework",
        "PencilKit",
        "-Xlinker",
        "-F",
        "-Xlinker",
        "/System/Library/PrivateFrameworks",
        "-Xlinker",
        "-framework",
        "-Xlinker",
        "Coherence",
        "-Xlinker",
        "-sectcreate",
        "-Xlinker",
        "__TEXT",
        "-Xlinker",
        "__info_plist",
        "-Xlinker",
        str(INFO_PLIST),
        "-o",
        str(binary),
        str(test_source),
    ]
    compiled = subprocess.run(command, capture_output=True, text=True, check=False)
    assert compiled.returncode == 0, compiled.stderr
    return binary


def _decode(binary: Path, content: str) -> list[dict]:
    result = subprocess.run(
        [str(binary)], input=_pdf(content), capture_output=True, check=False
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    return json.loads(result.stdout)


@pytest.mark.parametrize("clip", ["W", "W*"])
def test_clip_only_rectangle_is_discarded(pdf_parser: Path, clip: str):
    shapes = _decode(
        pdf_parser,
        f" 0 0 0 rg\n 0 0 0 RG\n 0.5 0.5 0.5 rg\n 10 20 30 40 re\n {clip}\n n\n",
    )
    assert shapes == []


@pytest.mark.parametrize("clip", ["W", "W*"])
def test_clipped_larger_fill_fails_closed(pdf_parser: Path, clip: str):
    shapes = _decode(
        pdf_parser,
        f" 0 0 0 rg\n 0 0 10 10 re\n {clip}\n n\n 0 0 100 100 re\n f\n",
    )
    assert shapes == []


def test_transformed_rectangle_fails_closed(pdf_parser: Path):
    shapes = _decode(
        pdf_parser,
        " 0 1 0 rg\n 1 0 0 RG\n 1 0 0 1 50 60 cm\n 10 20 30 40 re\n S\n",
    )
    assert shapes == []


@pytest.mark.parametrize(
    "curve",
    [
        "30 30 40 40 50 50 c",
        "40 40 50 50 v",
        "40 40 50 50 y",
    ],
    ids=["c", "v", "y"],
)
def test_mixed_line_and_curve_path_fails_closed(pdf_parser: Path, curve: str):
    shapes = _decode(
        pdf_parser,
        f" 0 0 0 rg\n 0 0 0 RG\n 10 10 m\n 20 20 l\n {curve}\n S\n",
    )
    assert shapes == []


def test_stroked_rectangle_keeps_rectangle_identity(pdf_parser: Path):
    shapes = _decode(
        pdf_parser,
        " 0 1 0 rg\n 1 0 0 RG\n 10 20 30 40 re\n S\n",
    )
    assert len(shapes) == 1
    assert shapes[0]["shape"] == "rectangle"
    assert shapes[0]["frame"] == [10, 20, 30, 40]
    assert shapes[0]["stroke"] == [1, 0, 0, 1]
    assert "fill" not in shapes[0]


def test_filled_rectangle_has_fill_without_an_invented_stroke(pdf_parser: Path):
    shapes = _decode(
        pdf_parser,
        " 0 1 0 rg\n 1 0 0 RG\n 10 20 30 40 re\n f\n",
    )
    assert len(shapes) == 1
    assert shapes[0]["shape"] == "rectangle"
    assert shapes[0]["fill"] == [0, 1, 0, 1]
    assert "stroke" not in shapes[0]


def test_fill_and_stroke_colors_are_independent(pdf_parser: Path):
    shapes = _decode(
        pdf_parser,
        " 0 1 0 rg\n 1 0 0 RG\n 10 20 30 40 re\n B\n",
    )
    assert len(shapes) == 1
    assert shapes[0]["fill"] == [0, 1, 0, 1]
    assert shapes[0]["stroke"] == [1, 0, 0, 1]


def test_same_origin_rectangles_with_different_sizes_both_survive(pdf_parser: Path):
    shapes = _decode(
        pdf_parser,
        " 0 0 0 rg\n 0 0 0 RG\n 10 20 30 40 re\n S\n 10 20 50 60 re\n S\n",
    )
    assert [shape["frame"] for shape in shapes] == [
        [10, 20, 30, 40],
        [10, 20, 50, 60],
    ]


def test_each_moveto_emits_one_m_and_mixed_geometry_is_a_path(pdf_parser: Path):
    shapes = _decode(
        pdf_parser,
        " 0 0 0 rg\n 0 0 0 RG\n 10 10 m\n 20 20 l\n 30 10 l\n S\n",
    )
    assert len(shapes) == 1
    assert shapes[0]["shape"] == "path"
    assert shapes[0]["svgPath"].count("M ") == 1


@pytest.mark.parametrize(
    ("operator", "fill", "stroke", "closed"),
    [
        ("S", False, True, False),
        ("s", False, True, True),
        ("f", True, False, False),
        ("F", True, False, False),
        ("f*", True, False, False),
        ("B", True, True, False),
        ("B*", True, True, False),
        ("b", True, True, True),
        ("b*", True, True, True),
    ],
)
def test_only_pdf_paint_operators_commit_pending_paths(
    pdf_parser: Path, operator: str, fill: bool, stroke: bool, closed: bool
):
    shapes = _decode(
        pdf_parser,
        f" 0 1 0 rg\n 1 0 0 RG\n 10 10 m\n 20 20 l\n 30 10 l\n {operator}\n",
    )
    assert len(shapes) == 1
    shape = shapes[0]
    assert ("fill" in shape) is fill
    assert ("stroke" in shape) is stroke
    assert shape["svgPath"].endswith("Z") is closed


def test_n_discards_a_non_rectangle_path(pdf_parser: Path):
    shapes = _decode(
        pdf_parser,
        " 0 0 0 rg\n 0 0 0 RG\n 10 10 m\n 20 20 l\n 30 10 l\n n\n",
    )
    assert shapes == []


def test_path_points_keep_their_x_and_y(pdf_parser: Path):
    # `x y m` and `x y l` push y last, so popping x first mirrored every
    # recovered path across the diagonal.
    shapes = _decode(
        pdf_parser,
        " 0 0 0 RG\n 10 100 m\n 20 150 l\n 30 180 l\n S\n",
    )
    assert len(shapes) == 1
    assert shapes[0]["svgPath"] == "M 10.000 100.000 L 20.000 150.000 L 30.000 180.000"
    assert shapes[0]["frame"] == [10, 100, 20, 80]


def test_rectangle_plus_another_subpath_is_generic_geometry(pdf_parser: Path):
    shapes = _decode(
        pdf_parser,
        " 0 0 0 rg\n 0 0 0 RG\n 10 20 30 40 re\n 70 80 m\n 90 100 l\n S\n",
    )
    assert len(shapes) == 1
    assert shapes[0]["shape"] == "path"
    assert shapes[0]["svgPath"].count("M ") == 2
