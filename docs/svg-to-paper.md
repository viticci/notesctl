# SVG to Paper

Paper is the newer drawing format in Apple Notes (`com.apple.paper`). SVG is a
text-based vector image format. NotesCTL can analyze an SVG file on this Mac,
turn it into editable monoline strokes (strokes of one uniform width), and
write those strokes into a note as a native Paper drawing. People use this to
turn a diagram or a coloring page into a drawing they can keep editing in
Notes.

Analysis and writing have different requirements:

- `paper --analyze-svg` changes nothing. It runs in Python on macOS 26 Tahoe
  and macOS 27 Golden Gate, opens no Notes store, calls no helper, and needs no
  Notes permission. `capabilities.features.paperSVGAnalysis` is its gate.
- `paper --from-svg` analyzes the file again and then writes the drawing. It
  works only on Golden Gate when `paperAuthoring.available` is true.

Reading existing Paper drawings also depends on the OS. Tahoe always returns
the raster fallback, the bitmap image Notes stores with each drawing. Some
drawings also carry older embedded PKDrawing strokes that Tahoe can recover as
a best-effort, partial result, reported as `vectorDecode: "strokes-only"`,
`decodePath: "legacy-pkdrawing-reference"`, and `bestEffort: true`. That does
not make `paperVectorDecode.available` true, and it is not full System Paper
decoding. Golden Gate plus `notesctl-paperkit-decode` adds authoritative
PKStroke ink, color, and width data, typed ShapeMarkup when PaperKit exposes
it, and exact painted fallback-PDF rectangles and paths. It never invents
geometry from opaque CRDT bytes, the raw sync data Notes stores for a drawing.

## Analyze and write

Analyze the exact file first:

```bash
notesctl paper --analyze-svg drawing.svg --json
```

The result is a receipt, a JSON report of what the analyzer found. It contains
`classification`, `importable`, `defaultWriteAllowed`, `requiredLosses`,
bounded issues and counts, the SHA-256 of the source file, and
`analysisDigest`. It leaves out the converted drawing itself, which can be
large.

`analysisDigest` fingerprints the analysis and the converted drawing, not just
the source bytes. Passing it to the write with `--if-svg-analysis` binds the
write to that exact plan. `--private` selects the private helper, the program
NotesCTL uses for deep writes. For a `safe` result the digest is optional,
but pass it anyway:

```bash
notesctl --private paper <note-uuid> --from-svg drawing.svg \
  --if-svg-analysis <analysisDigest> --json
```

For a lossy or partly unsupported file, pass the digest and accept each
reported loss by name:

```bash
notesctl --private paper <note-uuid> --from-svg drawing.svg \
  --if-svg-analysis <analysisDigest> \
  --allow-svg-loss paint-approximation \
  --allow-svg-loss geometry-approximation --json
```

The write reads and analyzes the file again. If the file or the converted
drawing changed, it returns `svg_analysis_conflict`. If a required loss was not
accepted, or you accept one that was not reported, it returns
`svg_lossy_import_refused`. A file with nothing drawable returns
`svg_not_importable`. `--allow-svg-loss` without the digest returns
`svg_analysis_required`.

## Classifications and losses

| Classification | Meaning | Default write |
| --- | --- | --- |
| `safe` | The drawing needs no visible approximation or omission. | Allowed. |
| `lossy` | The drawing needs `paint-approximation` or `geometry-approximation`. | Refused until every loss is accepted with the exact digest. |
| `unsupported` | Visible content would be dropped, or nothing drawable remains. | `drop-content` can be accepted only when something drawable remains; an empty result is never importable. |

The three losses are:

- `paint-approximation`: solid fills become overlapping editable strokes, and
  an `opacity` on an element or group is applied to each stroke. A filled
  subpath thinner than the gap between scan rows still gets a row of its own,
  so it is drawn, not silently dropped.
- `geometry-approximation`: non-round caps or joins become plain ink, uneven
  stroke scaling becomes one width, clipping to the viewport changes stroke
  centerlines, or a zero-length subpath with butt caps is left out. Curves are
  always flattened to within 0.25 units, and that alone needs no acceptance.
- `drop-content`: a visible SVG feature cannot be represented and is left
  out.

Accepting a loss allows those known changes. It does not make the result
lossless.

## Supported and rejected SVG

The analyzer handles inert SVG, meaning drawing instructions with no active
content:

- `path`, `rect`, `circle`, `ellipse`, `line`, `polyline`, and `polygon`, and
  every standard path command;
- nested groups and links, and local `defs`, `symbol`, and `use` references;
- affine transforms, `viewBox`, and `preserveAspectRatio`;
- solid named, hexadecimal, `rgb`, and `rgba` colors;
- inherited presentation attributes and inline style;
- opacity, fill rules, dashes, and static viewport clipping.

Lengths may use `px` or the absolute CSS units `pt`, `pc`, `mm`, `cm`, and `in`
(96 `px` per inch), in any letter case. Any other unit fails with
`invalid_svg`, including a lookalike such as `ın` spelled with a dotless `ı`,
and so does any other color syntax, such as `hsl()`. Opacities may be
percentages such as `50%`. When the root `svg` has a `viewBox` but no absolute
`width` or `height` (missing, `auto`, or a percentage), the `viewBox` sets the
size, and a single given dimension keeps the `viewBox` aspect ratio. Only a
root with no usable `viewBox` falls back to the CSS default of 300 by 150.

Supported input can still need a loss. Fills are scan-converted into strokes,
and cap, join, scale, or clipping differences can need geometry acceptance.
PencilKit draws a smooth curve near, not through, a stroke's control points.
So stroke outlines are resampled until neighboring points are at most 4 units
apart, and sharp corners are repeated so the curve keeps them. The extra
points count toward the 100,000-point limit. As in SVG, a zero-length subpath
or dash (such as `M50 50 h0`, `M50 50 z`, or dash array `0 12`) paints a dot
with round or square caps. With butt caps it paints nothing and is reported as
`geometry-approximation`.

Visible text, images, gradient or pattern paint, filters, masks, clipping
paths, markers, elements from another XML namespace, and unsupported visual or
CSS properties report `drop-content`. Exporter settings that never change the
drawing (`enable-background`, rendering hints such as `shape-rendering`, and
`-inkscape-*` properties) are ignored. Every `display` value except `none`
renders. `use` accepts one existing local `#id` only; external targets are
never fetched.

Active or unsafe input fails outright and cannot be accepted: DTD and entity
declarations, non-XML processing instructions, scripts, stylesheets, animation,
embedded or active objects (including `foreignObject`), event-handler
attributes, active or embedded URL schemes, malformed XML, duplicate or
circular references, non-finite or unrepresentable geometry, and any limit
breach. Analysis reads only the file you named and makes no network request.

## Exact limits

The analyzer enforces these limits before anything reaches native code:

| Resource | Limit |
| --- | ---: |
| UTF-8 SVG source | 1,048,576 bytes |
| Source elements | 16,384 |
| Expanded elements | 16,384 |
| Attribute text parsed after `use` expansion | 33,554,432 characters (32 MiB) |
| `use` elements, and `use` expansions while drawing | 8,192 each |
| Traversal / reference depth | 64 / 32 |
| Path commands | 100,000 |
| `geometryWork` (flattened geometry segments) | 100,000 per command |
| `dashWork` (generated dash segments) | 100,000 per command |
| `scanWork` (fill scan-line segment checks) | 5,000,000 per command |
| Output strokes / points | 4,096 / 100,000 |
| Canonical normalized drawing | 8,388,608 bytes |
| Absolute coordinate magnitude | 1,000,000 |
| Stroke width | 8,192 |
| Native preview | 8,192 pixels per axis and 16,777,216 pixels total |
| Reported issues | 128, with 240-character locations |

The attribute-text cap counts every attribute of every drawn element again
for each `use` expansion that repeats it, and it fails with
`svg_complexity_limit` before drawing starts. Each `use` element counts once
toward the 8,192 limit, however many of its ancestors have an `id`.

The three work budgets add up across the whole command, including `use`
expansions, so splitting work across elements or references cannot reset
them. The analyzer checks the projected cost before each loop. Every receipt
reports `analysis.counts.geometryWork`, `analysis.counts.dashWork`, and
`analysis.counts.scanWork`, each with numeric `used` and `max` fields, and
the same maxima appear under `analysis.limits`. A limit failure is a typed
error such as `svg_complexity_limit` or `normalized_drawing_too_large`, not a
loss you can accept.

## Native boundary

Raw SVG never enters `notesctl-private`. The CLI sends only the converted
`drawing` object, at most 8,388,608 bytes. On Golden Gate, the helper hands it
to `notesctl-paperkit-create`, a separate sealed (signed and validated)
executable, and validates that program's whole reply before it edits the
note. A drawing can hold at most 4,096 strokes, 1,000 structured shapes,
100,000 points, and 512 vertices per polygon or star.

Structured JSON shapes are saved as visible strokes and report
`shapePersistence: "stroke-fallback"`. SVG conversion already produces strokes
and an empty `shapes` array. The
[private helper contract](private-helper.md) has the remaining native limits.

## Verify and export

A successful write proves that the helper saved an attachment. The reply
reports its identifier, format, type, stroke and shape counts, persistence
mode, and warnings. The `svgAnalysis` receipt shows which plan and losses you
accepted. Neither proves the drawing looks like the source, reached iCloud, or
appears on another device.

Look at the note in Notes and read it back with `show` or `paper`. Check
another device when sync matters. A timeout is indeterminate: inspect before
you retry.

`paper --svg` writes colors as `rgba(R,G,B,A)`, with `R`, `G`, and `B` from 0
to 255 and `A` from 0 to 1. Stroke paths carry no separate `stroke-opacity`,
because the alpha is already in the color. The file renders with the original
colors and round-trips through `paper --from-svg` with the same RGB values.
Points are in drawing coordinates with each stroke's transform applied, and
the root `svg` declares `width`, `height`, and `viewBox` around every stroke,
so nothing is cropped. When a note has several drawings, `paper --svg` and
`drawing --svg` return one SVG that stacks them top to bottom in note order,
16 units apart, each in its own nested `svg`. `paper --json` lists them in the
same order.

If exact appearance matters more than editable ink, rasterize the SVG with a
trusted image tool and attach the PNG instead:

```bash
notesctl --private attach --file drawing.png --id <note-uuid> --json
```

## Showcase

The eight original files in [`examples/svg-showcase`](../examples/svg-showcase/)
exercise the analyzer:

| Source | Analysis |
| --- | --- |
| `colosseum-coloring-page.svg` | `safe` |
| `corgi-coloring-page.svg` | `safe` |
| `mandala-coloring-page.svg` | `safe` |
| `game-boy-1989-coloring-page.svg` | `lossy`: `geometry-approximation` |
| All four `*-color.svg` files | `lossy`: `paint-approximation` and `geometry-approximation` |

All eight are importable. Analyze them again after any change to the files or
to NotesCTL; never reuse an old digest.

See the [command reference](commands.md) and [safety model](safety.md) for the
surrounding write and verification rules.
