# SVG importer corpus

This directory is a small, hand-authored corpus for the Paper SVG importer.
The filename prefix describes the intended analyzer path:

- `accept_`: produce bounded drawable output; the result can still be `lossy`
  and require explicit loss acceptance.
- `reject_unsupported_`: report an explicit unsupported feature and
  `drop-content`; it is importable only when other drawable output remains and
  the caller accepts that loss.
- `reject_invalid_`: reject the document as malformed, cyclic, or over budget.

| Fixture | Expected result | What it covers |
| --- | --- | --- |
| `accept_stroke_parrot.svg` | `safe` | Clean, stroke-only, parrot-style line art. |
| `accept_nested_transforms.svg` | `lossy`: `geometry-approximation` | Nested groups, a non-trivial `viewBox`, and chained transforms. |
| `accept_inherited_current_color.svg` | `lossy`: `paint-approximation`, `geometry-approximation` | Presentation-attribute inheritance, inline `style`, opacity, and `currentColor`. |
| `accept_primitives_and_paths.svg` | `lossy`: `paint-approximation`, `geometry-approximation` | `rect`, `circle`, `ellipse`, `polygon`, `polyline`, and every SVG path command family. |
| `accept_fill_only.svg` | Lossy paint approximation | Fill-only artwork is scan-converted into bounded monoline strokes and reports `paint-approximation`; a write requires the exact digest and explicit acceptance. |
| `accept_defs_use.svg` | `lossy`: `paint-approximation`, `geometry-approximation` | Local `defs`, `symbol`, `use`, modern `href`, and legacy `xlink:href`. |
| `accept_nonzero_viewbox_aspect_ratio.svg` | `lossy`: `paint-approximation`, `geometry-approximation` | A non-zero `viewBox` origin and non-default `preserveAspectRatio="xMaxYMin slice"`. |
| `reject_unsupported_text.svg` | `unsupported`, importable: `paint-approximation`, `drop-content` | Visible text is reported as dropped; other drawable content remains. |
| `reject_unsupported_image.svg` | `unsupported`, not importable: `drop-content` | Raster or external image content cannot be discarded or fetched silently. |
| `reject_unsupported_gradient.svg` | `unsupported`, not importable: `drop-content` | Gradient paint cannot be reduced to an arbitrary solid color. |
| `reject_unsupported_clip.svg` | `unsupported`, not importable: `drop-content` | Clipping cannot be ignored without changing the artwork. |
| `reject_unsupported_mask.svg` | `unsupported`, not importable: `drop-content` | Masking cannot be ignored without changing the artwork. |
| `reject_invalid_malformed.svg` | Reject as malformed XML | An intentionally unclosed group. This is the only fixture that is not well-formed XML. |
| `reject_invalid_cyclic_use.svg` | Reject as a reference cycle | Two local definitions that reference each other. |
| `reject_invalid_expansion_bomb.svg` | Reject as too complex | A compact, acyclic `use` graph that expands to 65,536 leaf paths. |

The accepted fixtures deliberately avoid CSS stylesheets, animation, scripts,
filters, markers, and external resources. The unsupported fixtures isolate one
unsupported feature each so an earlier error cannot hide another one.
