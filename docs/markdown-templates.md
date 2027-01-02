# Markdown export templates

NotesCTL can export a note as Markdown. A Markdown export template is a JSON
file that changes the output: it maps each kind of Notes content (blocks,
inline formatting, attachments) to literal Markdown or to your site's own
syntax, such as a callout tag your publishing system understands. Use one to
match the dialect of the website or wiki you publish to.

A template applies only when you name it on an `export` command or pick it
from 'Export as Markdown…' in the ChatGPT workspace, and only to Markdown
exports. The workspace saves only the Markdown file, so its exports leave
attachment files out; tables, links, and maps still render. It never changes
the note. Templates are data only: no expressions, scripts, selectors, or
code.

## Quick start

This template keeps every Standard Markdown default and changes only blue
highlights:

```json
{
  "schemaVersion": 1,
  "name": "editorial",
  "extends": "standard-markdown",
  "inlineOrder": [
    "superscript",
    "subscript",
    "strikethrough",
    "underline",
    "italic",
    "bold",
    "color",
    "link",
    "highlight"
  ],
  "rules": {
    "inline.highlight.blue": {
      "mode": "wrap",
      "before": "[callout]",
      "after": "[/callout]"
    }
  }
}
```

With this order, a bold blue Notes run exports as
`[callout]**contents**[/callout]`.

Validate, save, and use it:

```bash
notesctl template validate --file editorial.json --json
notesctl template save editorial --file editorial.json --json
notesctl export --note <note-id-or-uuid> --template editorial --output note.md --json
```

For a one-off export, skip the library:

```bash
notesctl export --note <note-id-or-uuid> \
  --template-file editorial.json \
  --output note.md \
  --json
```

Or build the same template in the visual editor, without editing JSON:

```bash
notesctl template editor
```

## Template commands and storage

```bash
notesctl template list --json
notesctl template show standard-markdown --json
notesctl template show editorial --json
notesctl template validate editorial --json
notesctl template validate --file template.json --json
notesctl template validate --file - --json < template.json
notesctl template save editorial --file template.json --json
notesctl template save editorial --file - --json < template.json
notesctl template save editorial --file template.json --force --json
notesctl template delete editorial --json
notesctl template editor --template editorial
notesctl template editor --file template.json
```

`standard-markdown` is built in. You can show it, validate it, export with it,
or open it in the editor, but you cannot save over it or delete it.
`template list` shows only your saved templates.

Saved templates live in:

```text
~/Library/Application Support/NotesCTL/templates
```

Set `NOTESCTL_TEMPLATE_DIR` to use another folder. NotesCTL creates the folder
with mode `0700` and each template with mode `0600`. It rejects a symlinked
folder, symlinked template files, and anything that is not a regular file.
Saves write a temporary file and rename it into place. An existing template
stays unchanged unless you pass `--force`. `template list` skips corrupt,
invalid, or unsafe files.

A saved template's name is a lowercase slug matching
`[a-z0-9][a-z0-9_-]{0,63}`. The `name` inside the JSON is only a display label.
Exports report the saved slug as the template name.

When the Capability Host (the signed app that holds NotesCTL's macOS
permissions) runs an export, your own process loads and validates the saved
template first. It passes the host only the checked JSON, as an open file
with no path. The host never reads the template library and never accepts a
template path.

A template is at most 256 KiB of UTF-8 JSON, and `name` and `description` are
at most 512 characters each. A short template that overrides only a few rules
is stored and shown in that short form. NotesCTL fills in the Standard
Markdown defaults only when it validates, previews, or renders it.

## Schema version 1

The allowed top-level keys are:

| Key | Required | Meaning |
| --- | --- | --- |
| `schemaVersion` | yes | Must be the integer `1` |
| `name` | no | Display name, at most 512 characters |
| `description` | no | Description, at most 512 characters |
| `extends` | no | If present, must be `standard-markdown`; leaving it out does the same |
| `assets` | no | How attachment files are copied and linked |
| `inlineOrder` | no | Complete inner-to-outer order of inline formatting |
| `rules` | no | Rule overrides, keyed by the rule IDs below |
| `options` | no | Title fallback and image-URL rich-link settings |

Unknown top-level keys, rule IDs, rule fields, asset fields, option fields, and
placeholders are errors. Each error names its JSON path, such as
`$.rules.inline.highlight.blue.before`.

`assets` and `options` are merged field by field with their defaults. A rule
override replaces the whole rule, so it must include every field its mode
needs. `inlineOrder`, when present, must be complete.

### Rule modes

Every rule has one `mode`:

| Mode | Required fields | Output |
| --- | --- | --- |
| `wrap` | string `before`, string `after` | `before + content + after` |
| `linePrefix` | string `value` | `value` added to every line of the content |
| `pattern` | string `value` | `value` with its placeholders filled in |
| `plain` | none | The content unchanged |
| `omit` | none | Nothing |

A rule may also set `join: "line"` or `join: "paragraph"`. `line` joins
neighboring blocks of the same group with one newline; every other block
boundary gets a blank line. Blank lines in the note are kept on top of that, and
the lines of a list restart its numbering after one, as Notes does. A template
always writes your own list marker, so Markdown may join two lists of one kind
that only a blank line separates. List blocks are grouped by list kind, other
blocks by rule ID. The image rule's join sets the spacing between images in a
Notes gallery. On rules that are never grouped, `join` has no effect. A line
break inside a block (Shift-Return in Notes) is not a block boundary: it becomes
a Markdown hard break, or a space in a title or heading. To import paragraphs
that `join: "line"` put together as separate paragraphs again, use
[`--line-breaks paragraph`](commands.md#line-breaks).

Only `attachment.drawing.classic` and `attachment.drawing.paper` may set
`format`, and its only value is `svg`.

### Placeholders

These placeholders work in `before`, `after`, `value`, and `assets.directory`:

```text
{{content}}  {{title}}    {{id}}       {{uuid}}      {{folder}}
{{account}}  {{created}}  {{modified}} {{tags}}      {{index}}
{{checked}}  {{url}}      {{path}}     {{alt}}       {{caption}}
{{filename}} {{kind}}     {{uti}}      {{color}}     {{highlight}}
{{exportStem}}
```

Substitution is literal, and missing values become empty strings. `tags` is a
comma-separated string, `checked` is `true` or `false`, and a structured color
is written as compact, sorted JSON. URLs and file paths are escaped for
Markdown before they reach a placeholder.

For `attachment.url.image`, `caption` is the escaped text of a qualifying
italic paragraph after the link, or empty. `alt` is that caption when there is
one, and otherwise the attachment's filename, title, identifier, or kind.

`content` is the input to the current rule. A `wrap` rule always keeps the
content between its wrappers, so `{{content}}` inside `before` or `after`
repeats it. A `pattern` rule must include `{{content}}` to keep the content.

## Standard Markdown defaults

The built-in template has 39 rule IDs, and a custom template can override any
of them. Its asset, inline-order, and option defaults are listed in their
sections below. `notesctl template show standard-markdown --json` prints the
whole template.

### Document, block, and paragraph rules

| Rule ID | Standard rule |
| --- | --- |
| `document.header` | `pattern`, value `""` |
| `document.footer` | `pattern`, value `""` |
| `document.separator` | `pattern`, value `"\n\n---\n\n"` |
| `block.title` | `wrap`, before `"# "`, after `""`, paragraph join |
| `block.heading` | `wrap`, before `"## "`, after `""`, paragraph join |
| `block.subheading` | `wrap`, before `"### "`, after `""`, paragraph join |
| `block.body` | `plain`, paragraph join |
| `block.bulleted` | `wrap`, before `"- "`, after `""`, line join |
| `block.dashed` | `wrap`, before `"- "`, after `""`, line join |
| `block.numbered` | `pattern`, value `"{{index}}. {{content}}"`, line join |
| `block.checklist.checked` | `wrap`, before `"- [x] "`, after `""`, line join |
| `block.checklist.unchecked` | `wrap`, before `"- [ ] "`, after `""`, line join |
| `block.code` | `wrap`, before <code>"```\n"</code>, after <code>"\n```"</code>, paragraph join |
| `paragraph.quote` | `linePrefix`, value `"> "`, paragraph join |

`document.header` and `document.footer` run once per note, not once per
export. `document.separator` runs once between each pair of notes, and its
placeholders describe the note that follows. A folder export is still one
document: `import-markdown` never splits it into notes at the separator.

Numbered lists count per indent level. They restart after any block that is
not a list item and after a different list style at the same level; a nested
list does not interrupt its parent's numbering.

Indentation is applied after the block rule. A nested list item is indented to
its parent item's text (three spaces under `1. `), so Markdown nests it. Any
other indented block gets two spaces, however deep it is indented in Notes,
because Markdown has no paragraph indentation and four spaces would start a
code block. Decoded alignment stays in the structured JSON but has no rule.

Consecutive monospaced paragraphs with the same indent and quote state become
one `block.code` block. Its content is the code exactly as written: no inline
rules run inside it, so bold markers and links never appear inside the fence.
An attachment inside code is left out of the fence and placed after the note
like any unplaced attachment. The backtick fence grows longer than any run of
backticks in the code.

A block with `blockQuote: true` goes through its normal block rule and then
`paragraph.quote`. A native or composed `quote` block uses `block.body` and
then `paragraph.quote`.

### Inline rules and order

| Rule ID | Standard rule |
| --- | --- |
| `inline.bold` | `wrap`, `**` / `**` |
| `inline.italic` | `wrap`, `*` / `*` |
| `inline.underline` | `wrap`, `<u>` / `</u>` |
| `inline.strikethrough` | `wrap`, `~~` / `~~` |
| `inline.link` | `pattern`, `[{{content}}]({{url}})` |
| `inline.superscript` | `wrap`, `<sup>` / `</sup>` |
| `inline.subscript` | `wrap`, `<sub>` / `</sub>` |
| `inline.highlight.purple` | `wrap`, `==` / `==` |
| `inline.highlight.pink` | `wrap`, `==` / `==` |
| `inline.highlight.orange` | `wrap`, `==` / `==` |
| `inline.highlight.mint` | `wrap`, `==` / `==` |
| `inline.highlight.blue` | `wrap`, `==` / `==` |
| `inline.color` | `plain` |

The standard `inlineOrder` is:

```json
[
  "superscript",
  "subscript",
  "highlight",
  "strikethrough",
  "underline",
  "italic",
  "bold",
  "color",
  "link"
]
```

An override must list those nine values exactly once. NotesCTL applies them
first to last, inner to outer, so later entries wrap earlier ones. The
Quick Start order moves `highlight` to the end, which makes the blue-highlight
wrapper the outermost one around bold text:

```text
[callout]**contents**[/callout]
```

Neighboring runs with identical formatting are merged first, so a wrapper
spans the whole run instead of repeating for every fragment. If an active
inline rule uses `omit`, the whole run is dropped. Leading and trailing spaces
stay outside the markers (`**Deadline:** Friday`). Neighboring runs that share
a link, and every rule from `link` onward in the order, render as one link:
the earlier rules wrap each run, then `link` and the later rules wrap them
together.

### Attachment rules

| Rule ID | Standard rule |
| --- | --- |
| `attachment.image` | `pattern`, `![{{alt}}]({{path}})` |
| `attachment.drawing.classic` | `pattern`, `![{{alt}}]({{path}})`, SVG format |
| `attachment.drawing.paper` | `pattern`, `![{{alt}}]({{path}})`, SVG format |
| `attachment.table` | `plain`, paragraph join |
| `attachment.audio` | `pattern`, `[{{alt}}]({{path}})` |
| `attachment.video` | `pattern`, `[{{alt}}]({{path}})` |
| `attachment.pdf` | `pattern`, `[{{alt}}]({{path}})` |
| `attachment.scan` | `pattern`, `![{{alt}}]({{path}})` |
| `attachment.map` | `pattern`, `[{{alt}}]({{url}})` |
| `attachment.url.image` | `pattern`, `![{{alt}}]({{url}})` |
| `attachment.url` | `pattern`, `[{{alt}}]({{url}})` |
| `attachment.other` | `pattern`, `[{{alt}}]({{path}})` |

Notes marks each attachment's place in the text with a marker. An attachment
is rendered at its marker. A marker that does not name its attachment takes
the next unplaced one, oldest first, and attachments with no marker follow the
note body in the same order. Each attachment is placed once. Text you typed
yourself, such as `[attachment]`, stays as text; only a real Notes marker
places an attachment.

Tables become GitHub-Flavored Markdown and are passed to the table rule as
`content`. Classic (`com.apple.drawing.2`) and Paper (`com.apple.paper`)
drawings are converted and written as SVG files. Images, audio, video, PDFs,
scans, and other files use their local files. URL and map attachments need no
file.

A gallery (`com.apple.notes.gallery`) is expanded through `attachment.image`.
Its images are sorted by numeric ID, then identifier, and are not repeated
when both the gallery and an image have markers. A missing image warns on its
own while the others still export. An empty gallery warns unless images or
assets were deliberately omitted.

Inline hashtags and mentions keep their display text and are not treated as
files. A Notes link to another note uses `inline.link` and its target URL.
Missing token data produces a warning rather than a made-up target. A
paragraph that holds only a divider line exports as a `---` break; it has no
rule of its own.

To drop an attachment and its file, use `omit`. `plain` suits attachments that
carry content, such as tables. On a file attachment, `plain` outputs nothing
but can still copy the file, so it is not a substitute for `omit`.

### Image-URL rich links and italic alt text

This rule is off by default, so templates that rely on `attachment.url` keep
their output. Turn it on with:

```json
{
  "options": {
    "richLinkImages": true,
    "richLinkImageCaption": "none"
  }
}
```

When `richLinkImages` is true, an HTTP(S) rich link goes through
`attachment.url.image` when its decoded URL path ends, in any case, in
`.apng`, `.avif`, `.bmp`, `.gif`, `.heic`, `.heif`, `.ico`, `.jfif`, `.jpeg`,
`.jpg`, `.jxl`, `.png`, `.svg`, `.svgz`, `.tif`, `.tiff`, or `.webp`. The query
string and fragment stay in `{{url}}` but do not count toward detection.
NotesCTL never fetches the URL or guesses from its title, query, preview, or
file type.

Set `richLinkImageCaption` to `followingItalicParagraph` to use the next
all-italic body paragraph as the image's alt text. The rich link must be the
only content in its paragraph, the caption must be the very next paragraph with
no blank line between, and every non-space run of the caption must be italic. The
caption cannot be a list, quote, indented paragraph, or contain an
attachment. It is used only when the link is classified as an image and its
rule is not `omit`; otherwise it renders as a normal paragraph. The one-line
rule keeps italic prose after a blank line from being taken as a caption.

In Markdown, the bracketed image text is alt text, not a visible caption. A
custom `attachment.url.image` pattern can place `{{caption}}` wherever your
dialect expects a visible caption.

## Renderer options

The standard options are:

```json
{
  "titleFallback": true,
  "richLinkImages": false,
  "richLinkImageCaption": "none"
}
```

With `titleFallback`, NotesCTL adds a `block.title` only when the note has no
title block and its first non-empty paragraph does not already match the
note's title. The match also accepts the decoder's 160-character cut-off and
Notes' stored form of 67 characters plus an ellipsis, but not any short title
that happens to end in an ellipsis. Set it to `false` to render only the title
material in the note.

`richLinkImages` and `richLinkImageCaption` are described above. The caption
setting does nothing unless `richLinkImages` is on.

## Assets and Markdown paths

The standard asset settings are:

```json
{
  "mode": "copy",
  "pathStyle": "relative",
  "directory": "{{exportStem}}.assets"
}
```

The three `mode` values:

- `copy` copies attachment files when the export has an output file or
  `--assets-dir`. When Markdown goes only to stdout with no assets folder, it
  links to the original files instead.
- `reference` leaves files in place and links to them. Drawings are generated,
  so they still need an assets folder for their SVG.
- `omit` skips file attachments, galleries, and drawings without warnings. It
  does not drop tables or URL and map attachments; use their own rules for
  that.

`pathStyle: "relative"` makes links relative to the Markdown file's folder.
Without an output file, a direct-mode export uses the current folder, and an
export run by the Capability Host fails instead of pointing links at the
host's own folder, so pass `--output`. `pathStyle: "absolute"` writes absolute
paths. Paths use forward slashes and percent-encode spaces and other unsafe
characters.

Without `--assets-dir`, `assets.directory` is resolved inside the Markdown
file's folder. It must be a relative, non-empty path with no `..`, and
NotesCTL checks again after filling in placeholders such as `{{title}}`. An
absolute path or anything that escapes the output folder is an error.
`--assets-dir` overrides it and may point anywhere, but it must be a real
folder, not a symlink. An existing asset folder below the output folder can't
be a symlink either. Links are always relative to the Markdown file's
folder, and internal staging paths never appear in the Markdown or the JSON
receipt.

Each copied or generated file is named after its source plus an eight-digit
hex hash, so repeated exports reuse the same name. Names are cleaned the
same way as `attachments --export-dir`: leading dots, dashes, and spaces are
removed, and control characters, text-direction characters, and `\` become
`_`. NotesCTL also
shortens long names to fit the 255-byte file name limit, so awkward names
are copied instead of failing the export.

In direct mode, a later export updates the same file. Output from the
Capability Host is create-only, so an existing file with that name fails with
`output_exists`: choose a new `--assets-dir` or remove the old file. Below
the deepest asset folder that already exists when the export starts, the host
also never enters an existing folder, so a path built from a placeholder such
as `{{folder}}` that names an existing folder fails with `output_exists`. Two
attachments that would share a name in one export get `-2`, `-3`, and so on.
Symlinks and other non-regular files are never replaced. Failure handling
never deletes a file or folder you can see, so a failed export can leave a new
file behind for you to remove.

The `assets` array in the JSON result always holds absolute paths, whatever
the `pathStyle`.

## Export contract

Templates can render one note, one folder, or the usual limited list of
recent notes when you pass neither:

```bash
notesctl export --note 123 --template editorial --json
notesctl export --note <uuid> --template editorial --output note.md --json
notesctl export --folder Notes --limit 100 --template editorial --output notes.md --json
notesctl export --folder Notes --template-file template.json --assets-dir ./assets --output notes.md --json
```

The rules:

- `--note` takes a numeric NotesCTL ID or a Notes UUID and cannot be combined
  with `--folder`.
- `--template` and `--template-file` cannot be combined.
- Either template option selects Markdown when `--export-format` is omitted.
  An explicit format must be `markdown`.
- `--no-embed-assets` is for HTML only.
- For Markdown, `--assets-dir` needs `--template` or `--template-file`. It is
  also valid for non-embedded HTML.
- `--template-file -` reads the template from stdin.
- A Capability Host export with relative asset paths needs `--output`;
  `--assets-dir` alone does not tell it where the Markdown lives.

NotesCTL checks these rules and loads the template before it opens the Notes
database.

With `--json` and no output file, the result looks like this:

```json
{
  "status": "ok",
  "format": "markdown",
  "markdown": "# Note\n",
  "assets": [],
  "warnings": [],
  "count": 1,
  "template": "editorial"
}
```

With `--output`, the result drops `markdown` and adds the absolute `output`
path; `assets` and `warnings` stay. Without `--json`, Markdown goes to stdout
or the file, and warnings go to stderr. Warnings never change a successful
export's exit status.

Warning codes:

| Code | Meaning |
| --- | --- |
| `attachment_not_found` | A marker named an attachment the note does not list |
| `inline_token_metadata_missing` | An inline token had no display text or link target |
| `table_decode_failed` | A table could not be decoded |
| `drawing_decode_failed` | A classic or Paper drawing could not be converted to SVG |
| `missing_asset` | An attachment had no readable file |
| `asset_copy_failed` | A file could not be copied safely |
| `asset_write_failed` | A generated drawing could not be written safely |
| `assets_dir_required` | A generated drawing had nowhere to be written |
| `gallery_children_missing` | A gallery had no images |

Warnings include `noteId` and `attachmentIdentifier` when known. Invalid
templates, asset folders that escape the output folder, and conflicting
options are errors, not warnings.

## Visual template editor

```bash
notesctl template editor
notesctl template editor --template editorial
notesctl template editor --file template.json
notesctl template editor --no-open --port 0 --idle-timeout 1800
notesctl template editor --tailnet
notesctl template editor --tailnet --tailnet-port 9500
notesctl template editor --service-url
notesctl template editor --service-url --template editorial
```

`--tailnet` and `--service-url` are covered in
[Tailnet service](#tailnet-service).

The editor is a local web app called **Export Templates**. It has three
panels:

1. **Elements**: all 39 Notes elements, grouped as Whole note, Paragraphs,
   Text formatting, and Attachments. Search them or filter by All, Changed, or
   Standard. Each row shows a plain-English name, its rule ID, and a yellow dot
   when you changed it. Once you have saved a template, a **Template** menu at
   the top opens any saved template or `standard-markdown`.
2. **The selected element**: a *What this does* strip that shows Notes text
   next to the Markdown it produces; the five ways to write an element (Wrap,
   Prefix lines, Pattern, Keep as-is, Remove); the syntax fields with one-tap
   variables; spacing; and, for text formatting, the formatting order. The
   Image URL rich link element adds the image and alt-text options.
3. **Preview**: a sample note as Notes shows it, with Markdown, JSON, and
   Changes tabs. Selecting a paragraph or styled text in the sample opens the
   rule that produced it.

Wide windows show all three panels; narrow windows, iPhones, and iPads use
tabs. If the connection or access token fails, the app shows an offline
message with **Try again** instead of the editor.

The **Changes** tab lists every override next to the standard value, each
with its own Reset. The **JSON** tab shows the short override form NotesCTL
saves, with a toggle for the full 39-rule form, plus import, apply, copy, and
download.

`⌘K` finds any element by name, rule ID, or current syntax. `/` focuses the
search field, `⌘1`, `⌘2`, and `⌘3` switch the output tabs, and `⌘S` opens Save.

The preview uses a built-in sample note. Starting the editor, editing, and
previewing never open the Notes database or change a note. Saving writes only
to your template library, and produces:

1. a shell-safe command for `notesctl template save`;
2. a prompt that tells an agent to validate and save the exact JSON without
   rewriting it;
3. an example `notesctl export --note ... --template ... --output ...`
   command.

### Server security

The editor runs in one of two modes:

- **Foreground (default).** `notesctl template editor` starts a temporary
  server with an access token made for that run. It stops after 1,800 idle
  seconds (`--idle-timeout 0` turns that off), when you press Control-C, or
  when you click **Close the editor server** in the Save panel.
- **Service.** `notesctl config set tailnet.auto-serve true` runs the editor as
  a LaunchAgent (a macOS background job that starts at login) and publishes it
  to your tailnet, your own private Tailscale network. It never times out, and
  it refuses the close button with a `service_managed` error. See
  [Tailnet service](#tailnet-service).

In both modes:

- The server listens only on `127.0.0.1`. Other devices reach it only through
  Tailscale Serve.
- Every API call needs the token, which the page sends in the
  `X-NotesCTL-Token` header. Static files and `GET /health`, which returns
  only `{"status":"ok"}`, need none.
- The token arrives in the URL fragment (`#token=`), which browsers do not
  send to the server. Treat any address that contains it as a password. Once
  the page connects, it removes the token from the address bar and keeps it:
  in tab-scoped `sessionStorage` on this Mac, and in `localStorage` over
  HTTPS, so a new tab or a restored Safari session stays signed in.
- Requests must name the editor's own address in `Host` and, when they send
  one, `Origin`. Responses allow no cross-origin access, and scripts, styles,
  and fonts are local.
- Request bodies are capped at 256 KiB, and at most 16 requests run at once;
  more get HTTP 503 with `code: "server_busy"`.
- The server logs no requests, so editor URLs never leak into a caller's
  output.

[SECURITY.md](../SECURITY.md#template-editor) explains what the token can
reach and how to revoke it.

### Tailnet service

To edit templates from an iPad, the editor must be running and reachable from
it. `tailnet.auto-serve` does both:

```bash
notesctl config set tailnet.auto-serve true
notesctl config status
notesctl template editor --service-url    # prints the URL; treat it as a password
```

This needs Tailscale installed and signed in, and NotesCTL installed with
`./install.sh`, which adds the editor's LaunchAgent. If a step fails, NotesCTL
stops the editor and withdraws the route rather than leave it half-published.
If Tailscale is not ready, the preference is saved and reported as waiting.
`notesctl config status` only reports; once Tailscale is back, run
`notesctl config set tailnet.auto-serve true` again.

What it turns on:

- A LaunchAgent (`net.macstories.notesctl.editor`) keeps the editor on
  `127.0.0.1:9393` and restarts it when you log in. If it starts before
  Tailscale is ready, it keeps looking for the tailnet address.
- Tailscale Serve publishes it at `https://<machine>.<your-tailnet>.ts.net:9392`.
  `notesctl config status` prints the exact address, and the
  `tailnet.editor-port` preference sets the port. Serve is never Funnel, so
  only your own devices can reach it.
- The same preference starts the paragraph-link resolver when its own
  requirements are met.

Because the URL must keep working on a device you are not holding, the service
uses a stored token instead of a per-run one:

- The token lives in `~/Library/Application Support/NotesCTL/editor-token`,
  mode `0600`. If anyone else can read it or another user owns it, NotesCTL
  replaces it.
- `notesctl template editor --service-url` is the only command that prints the
  service's URL with its token. It changes nothing, and it succeeds only when
  the service is on, loaded, healthy, and published. `notesctl config status`
  prints the address without the token. Add `--template NAME` to get a URL
  that opens that saved template.
- Anyone on your tailnet can load the page, but every API call still needs
  the token. Templates are inert data and the editor never opens the Notes
  database, so the most an attacker could touch is your template library.

Turning the preference off stops the service and removes its route:

```bash
notesctl config set tailnet.auto-serve false
```

For a one-off share without the service, `notesctl template editor --tailnet`
publishes only that run and removes the route when it exits. It will not take
over a port another service already uses. `--tailnet-port` (1 to 65535, except
443) overrides the preference for that run and needs `--tailnet`.
`--service-url` reads the running service, so it cannot be combined with
`--file`, `--tailnet`, or `--tailnet-port`.

## Maintainer live test

`scripts/live_template_smoke.py` is a maintainer test that creates, exports,
and deletes 20 real notes. Its default is a dry run that does not call
NotesCTL:

```bash
python3 scripts/live_template_smoke.py --dry-run
python3 scripts/live_template_smoke.py --execute \
  --account "iCloud" --folder "Notes" --json
```

`--execute` creates real iCloud notes, which may briefly sync to other devices
before cleanup, so never run it in CI. It needs an explicit `--account` and
`--folder` (or `NOTESCTL_SMOKE_ACCOUNT` and `NOTESCTL_SMOKE_FOLDER`), a working
private capability, and macOS 27 Golden Gate for its PaperKit drawing. It never
retries a write blindly and deletes only notes whose identity and content
`show` confirms. `tests/test_live_template_smoke.py` covers the harness
without touching live Notes.
