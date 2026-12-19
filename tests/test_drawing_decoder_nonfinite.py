"""Native classic-drawing decoders must survive non-finite synced values."""

import json
import platform
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).parents[1]
INFO_PLIST = ROOT / "notesctl-pencilkit-Info.plist"

# Writes a PKDrawing with one ordinary stroke and one whose second point is
# NaN. PencilKit keeps NaN through dataRepresentation, as synced data can.
_GENERATOR = r"""
#import <Foundation/Foundation.h>
#import <PencilKit/PencilKit.h>
#import <AppKit/AppKit.h>
#include <math.h>

static PKStroke *Stroke(CGFloat secondX) {
    NSMutableArray<PKStrokePoint *> *points = [NSMutableArray array];
    for (NSUInteger i = 0; i < 2; i++) {
        CGPoint location = CGPointMake(i ? secondX : 10, 20);
        [points addObject:[[PKStrokePoint alloc] initWithLocation:location
                                                       timeOffset:i
                                                             size:CGSizeMake(2, 2)
                                                          opacity:1
                                                            force:1
                                                          azimuth:0
                                                         altitude:M_PI_2]];
    }
    PKInk *ink = [[PKInk alloc] initWithInkType:PKInkTypePen color:NSColor.blackColor];
    PKStrokePath *path = [[PKStrokePath alloc] initWithControlPoints:points
                                                        creationDate:[NSDate date]];
    return [[PKStroke alloc] initWithInk:ink strokePath:path
                               transform:CGAffineTransformIdentity mask:nil];
}

int main(int argc, char **argv) {
    @autoreleasepool {
        PKDrawing *drawing = [[PKDrawing alloc] initWithStrokes:@[Stroke(30), Stroke(NAN)]];
        return [drawing.dataRepresentation writeToFile:@(argv[1]) atomically:YES] ? 0 : 1;
    }
}
"""


def _compile(clang: str, source: Path, output: Path, *extra: str) -> None:
    command = [
        clang, "-fobjc-arc", "-O",
        "-framework", "Foundation", "-framework", "AppKit", "-framework", "PencilKit",
        *extra,
        "-sectcreate", "__TEXT", "__info_plist", str(INFO_PLIST),
        "-o", str(output), str(source),
    ]
    subprocess.run(command, check=True, capture_output=True)


@pytest.fixture(scope="module")
def nan_drawing(tmp_path_factory: pytest.TempPathFactory) -> Path:
    clang = shutil.which("clang")
    if sys.platform != "darwin" or clang is None:
        pytest.skip("PencilKit is macOS-only")
    build = tmp_path_factory.mktemp("nan-drawing")
    source = build / "generate.m"
    source.write_text(_GENERATOR, encoding="utf-8")
    generator = build / "generate"
    _compile(clang, source, generator)
    blob = build / "drawing.pk"
    subprocess.run([generator, blob], check=True)
    return blob


def _decoded(result: subprocess.CompletedProcess, output: Path) -> dict:
    assert result.returncode == 0, result.stderr[-2000:]
    return json.loads(output.read_text(encoding="utf-8"))


def test_pencilkit_decoder_drops_only_the_nonfinite_stroke(nan_drawing, tmp_path):
    # NSJSONSerialization aborts on NaN, so one bad point used to crash the
    # decode and lose every stroke in the drawing.
    helper = tmp_path / "notesctl-pencilkit"
    _compile(shutil.which("clang"), ROOT / "notesctl-pencilkit.m", helper)
    output = tmp_path / "out.json"
    result = subprocess.run(
        [helper, "decode", nan_drawing, output], capture_output=True, text=True, check=False
    )
    decoded = _decoded(result, output)
    assert decoded["strokeCount"] == 2
    assert [point["x"] for point in decoded["strokes"][0]["points"]] == [10, 30]
    assert len(decoded["strokes"]) == 1


@pytest.mark.skipif(
    sys.platform == "darwin" and int(platform.mac_ver()[0].split(".")[0]) < 26,
    reason="PaperKit links on macOS 26 or later",
)
def test_paper_decoder_drops_only_the_nonfinite_stroke(nan_drawing, tmp_path):
    helper = tmp_path / "notesctl-paper"
    _compile(
        shutil.which("clang"), ROOT / "notesctl-paper.m", helper,
        "-framework", "PaperKit", "-lsqlite3",
    )
    database = tmp_path / "bundle" / "Database" / "data.sqlite3"
    database.parent.mkdir(parents=True)
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE Reference (Data BLOB)")
        connection.execute("INSERT INTO Reference VALUES (?)", (nan_drawing.read_bytes(),))
    output = tmp_path / "out.json"
    result = subprocess.run(
        [helper, "decode", database.parents[1], output],
        capture_output=True, text=True, check=False,
    )
    decoded = _decoded(result, output)
    assert decoded["strokeCount"] == 2
    assert [point["x"] for point in decoded["strokes"][0]["points"]] == [10, 30]
    assert len(decoded["strokes"]) == 1
