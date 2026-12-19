# NotesCTL SVG Showcase

Eight original, square vector illustrations for trying NotesCTL's SVG-to-Paper
conversion. Every file declares `width="1200"`, `height="1200"`, and
`viewBox="0 0 1200 1200"`.

## Files

| File | What it shows |
| --- | --- |
| `colosseum-color.svg` | A travel-poster scene with a layered Roman amphitheater facade, repeated arches, masonry, landscape, and foreground ruins. |
| `colosseum-coloring-page.svg` | A fill-free coloring page with three tiers of arches, broken-stone outlines, block details, sky ornaments, and broad regions. |
| `game-boy-1989-color.svg` | An original illustration of the 1989 handheld's physical form, with its screen, controls, speaker, hardware details, and a period-inspired backdrop. It contains no logo or product text. |
| `game-boy-1989-coloring-page.svg` | A fill-free coloring page with closed outlines for the device, screen, controls, buttons, screws, and decorations. |
| `corgi-color.svg` | A storybook scene with a sitting corgi, layered fur patches, face, paws, bandana, flowers, and pasture. |
| `corgi-coloring-page.svg` | A fill-free coloring page with clean fur regions, facial detail, bandana, toe lines, flowers, and leaves. |
| `mandala-color.svg` | A jewel-toned book page with a framed twelve-fold mandala, nested petal rings, veins, beads, and corner flourishes. |
| `mandala-coloring-page.svg` | A fill-free coloring page with repeated closed petals, concentric rings, inner veins, beadwork, and page ornaments. |

## SVG features used

The files use only features NotesCTL supports:

- explicit square dimensions and `viewBox`;
- nested `g` groups that pass down paint and stroke settings;
- translate, rotate, and scale transforms;
- reusable `defs` with local `use` references;
- paths with lines and cubic curves;
- rectangles, circles, ellipses, and open detail strokes;
- flat solid fills, outlines, round caps, and round joins;
- opacity on two highlight shapes in the color handheld illustration.

They use no text, images, gradients, patterns, filters, masks, or clipping
paths. They are detailed but stay within NotesCTL's stroke and point limits.
The coloring pages use `fill="none"` throughout to save that budget for
outlines, so their backgrounds are transparent. They are meant for the white
Paper canvas, even if an image viewer shows the transparency as a dark
checkerboard.

## Analyze and write

Run the analyzer again before every write. It changes nothing, works on macOS
26 Tahoe and macOS 27 Golden Gate, opens no Notes store, and calls no helper:

```sh
SVG_PATH=/absolute/path/to/drawing.svg
ANALYSIS_JSON=$(notesctl paper --analyze-svg "$SVG_PATH" --json)
printf '%s\n' "$ANALYSIS_JSON" | jq '{status, importable, classification, requiredLosses, analysisDigest, counts: .analysis.counts}'
```

Require `status: "ok"` and `importable: true`, and trust the receipt's
`classification`, `requiredLosses`, and `analysisDigest`. A `safe` file needs
no loss approval. A `lossy` file needs the user's explicit approval for every
reported loss. An `unsupported` file can be written only if it is still
importable and the user explicitly accepts `drop-content`; nothing overrides
`importable: false`.

The current results for these files are:

| File | Classification | Required losses | Strokes | Points |
| --- | --- | --- | ---: | ---: |
| `colosseum-color.svg` | `lossy` | `paint-approximation`, `geometry-approximation` | 3,272 | 18,990 |
| `colosseum-coloring-page.svg` | `safe` | none | 81 | 7,509 |
| `game-boy-1989-color.svg` | `lossy` | `paint-approximation`, `geometry-approximation` | 2,046 | 7,884 |
| `game-boy-1989-coloring-page.svg` | `lossy` | `geometry-approximation` | 46 | 5,577 |
| `corgi-color.svg` | `lossy` | `paint-approximation`, `geometry-approximation` | 2,676 | 13,772 |
| `corgi-coloring-page.svg` | `safe` | none | 69 | 6,046 |
| `mandala-color.svg` | `lossy` | `paint-approximation`, `geometry-approximation` | 2,279 | 18,185 |
| `mandala-coloring-page.svg` | `safe` | none | 164 | 11,124 |

Counts and digests can change with any edit to a file or to NotesCTL. Analyze
again and never copy a digest from this page.

For a safe file, still bind the write to the fresh digest. `NOTE_UUID` must be
the exact target note, and the write needs the user's permission and a live
`paperAuthoring` capability:

```sh
SVG_PATH=/absolute/path/to/examples/svg-showcase/mandala-coloring-page.svg
ANALYSIS_JSON=$(notesctl paper --analyze-svg "$SVG_PATH" --json)
printf '%s\n' "$ANALYSIS_JSON" | jq -e '.status == "ok" and .importable == true and .classification == "safe" and (.requiredLosses | length) == 0'
ANALYSIS_DIGEST=$(printf '%s\n' "$ANALYSIS_JSON" | jq -er '.analysisDigest')

notesctl --private paper "$NOTE_UUID" --from-svg "$SVG_PATH" \
  --if-svg-analysis "$ANALYSIS_DIGEST" --json
```

For a lossy color file, check the exact reported losses, get approval for
both, and pass `--allow-svg-loss` once per approved loss. Always take the
digest from the fresh receipt:

```sh
SVG_PATH=/absolute/path/to/examples/svg-showcase/colosseum-color.svg
ANALYSIS_JSON=$(notesctl paper --analyze-svg "$SVG_PATH" --json)
printf '%s\n' "$ANALYSIS_JSON" | jq -e '.status == "ok" and .importable == true and .classification == "lossy" and ((.requiredLosses | sort) == ["geometry-approximation", "paint-approximation"])'
ANALYSIS_DIGEST=$(printf '%s\n' "$ANALYSIS_JSON" | jq -er '.analysisDigest')

notesctl --private paper "$NOTE_UUID" --from-svg "$SVG_PATH" \
  --if-svg-analysis "$ANALYSIS_DIGEST" \
  --allow-svg-loss paint-approximation \
  --allow-svg-loss geometry-approximation \
  --json
```

After a write, require a nonempty `attachmentIdentifier`, the same analysis
digest, and exactly the approved losses, then read the drawing back.

### How it looks in Notes

NotesCTL turns SVG geometry into editable `com.apple.ink.monoline` strokes.
Solid fills become overlapping strokes; paths, fills, groups, and reused
definitions are not kept as native vector objects or fills. Notes renders the
Paper preview on an opaque white background, so the transparent coloring pages
appear on white. No white background is stored, and source transparency is
not preserved. Attach a PNG instead when exact appearance matters more than
editable strokes.

## Originality and license

All eight illustrations were drawn as original SVG for this showcase. No
third-party vector art was copied or embedded. The 1989 handheld's filename
and description name the subject only; the artwork has no Nintendo or Game Boy
logo, wordmark, or other text. The files use the same license as the NotesCTL
repository.
