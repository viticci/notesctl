# Validated JSON examples

The test suite checks these files with the same validators the CLI uses, so
they stay accurate.

```bash
notesctl compose --file examples/compose.json --json

notesctl --private edit <note-uuid> \
  --file examples/edit.json --json

notesctl --private smart-folder create "Pinned Photos" \
  --query-json "$(jq -c . examples/smart-folder.json)" --json

checkpoint="${NOTESCTL_CHECKPOINT:?set the previous modifiedCheckpoint}"
limit=100
batch="$(notesctl recent --since "$checkpoint" --limit "$limit" --json)"
count="$(jq 'length' <<<"$batch")"
if (( count >= limit )); then
  echo "Batch saturated; retry from the same checkpoint with a larger limit." >&2
  exit 1
fi
if (( count > 0 )); then
  jq -r '.[0].modifiedCheckpoint' <<<"$batch"
fi
```

`edit.json` sets `dryRun: true`, so running it only plans the edit. To apply
it, read `revisionBefore` from the result, then make a copy with `dryRun` set
to `false` and `ifRevision` set to that token. Leave the original unchanged so
the tests keep checking the safe default. Its `operations` array is also what
the `notesctl_preview_edit` MCP tool takes; see
[Edit operations](../docs/mcp.md#edit-operations).

The applied edit returns `syncReceipt`. To wait up to 20 seconds for this Mac
to upload the edit to iCloud, save the result as `result.json` and run:

```bash
notesctl sync-status --receipt "$(jq -r .syncReceipt result.json)" --wait 20 --json
```

The checkpoint loop reads notes changed since the last run.
`modifiedCheckpoint` is an opaque strict modification boundary, not a page
cursor. Keep the complete `apple:<hex-float>` value, and never rebuild it from
the readable `modified` timestamp. Results come newest first, so move to the
newest checkpoint only after a batch smaller than `--limit` shows nothing was
cut off. A full batch means you should retry from the same checkpoint with a
larger limit. To page through every change instead, use
`notesctl recent --changed-after start` and pass each page's last
`changeCursor` to the next call.

[`svg-showcase/`](svg-showcase/) holds eight original SVG files for the Paper
analyzer. Their classifications and the digest-bound write steps are in
[SVG to Paper](../docs/svg-to-paper.md). They are examples, not
pixel-accuracy fixtures.
