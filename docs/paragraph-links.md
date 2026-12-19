# Paragraph links

A paragraph link is a URL that opens one specific paragraph of one Apple Notes
note. Use one to point at a line inside a long note from a reminder, another
note, a document, or an automation, and to open that exact line later on
iPhone, iPad, or Mac.

Apple Notes accepts paragraph targets in the form
`applenotes://showNote?identifier=<NOTE_UUID>&paragraphID=<PARAGRAPH_UUID>`.
The paragraph UUID is an ID that Notes stores in the note. Headings usually
keep theirs. Ordinary body paragraphs can share one UUID, and a small edit can
replace it, so a plain paragraph URL can stop working.

Paragraph links work on macOS 26 Tahoe and later. In a script, check
`capabilities.features.paragraphLinks.available` first. They are separate from
`link-section`, which inserts a native section-link chip inside a note and
requires macOS 27 Golden Gate; see [Deep writes](deep-writes.md#section-links).

NotesCTL makes two kinds of link:

- **Apple Notes link** (default): an `applenotes://` URL that needs no setup
  and works on iPhone, iPad, and Mac. It breaks if Notes replaces the
  paragraph UUID.
- **Resilient link** (optional): a private HTTPS URL that asks this Mac to
  find and repair the paragraph before it opens Notes. It works on your other
  Apple devices through Tailscale and needs the Mac to be online.

```bash
# Default: direct Apple Notes URL, no Tailscale setup
notesctl paragraph-link create "Top of Mind" \
  "Try Halo app on iOS again" --json

# Optional: self-healing HTTPS URL; first use opens guided setup
notesctl paragraph-link create "Top of Mind" \
  "Try Halo app on iOS again" --resilient --json

# Explicit form for automation
notesctl paragraph-link create 42 --contains "Try Halo app" --resilient --json

notesctl paragraph-link status --json              # what is set up
notesctl paragraph-link setup --json               # set up resilient links
notesctl paragraph-link list --json                # saved anchors
notesctl paragraph-link show <anchor-id> --json
notesctl paragraph-link heal <anchor-id> --json    # repair a stale paragraph UUID
notesctl paragraph-link resolve notesctl://paragraph/<anchor-id> --json   # heal without opening Notes
notesctl paragraph-link open <anchor-id> --json    # heal, then open the paragraph
notesctl paragraph-link delete <anchor-id> --json  # delete the anchor only, not the note
notesctl paragraph-link disable --json             # stop serving resilient links
notesctl url-handler --json                        # check the Link Service
```

## Creating links

Pass the note first and the paragraph text second. The note can be an exact
title, a numeric ID, or a UUID; add `--folder` when two notes share a title.
The paragraph text is a unique snippet from that paragraph. If it matches more
than one paragraph, the command fails: use a longer snippet or add
`--occurrence N`. `--contains` is the same snippet selector as a flag, and
`--match` instead requires the complete paragraph text. `--resilient` is short
for `--link-type resilient`.

`create` returns the chosen URL as `selectedUrl`. An Apple link also returns
`appleUrl` and creates no anchor. A resilient link returns `resilientUrl`, the
current `appleUrl`, and a `localUrl` that works only on this Mac.

NotesCTL links only to a paragraph ID that is stored in the note and belongs
to that paragraph alone. When the paragraph has no stored ID, which is common
in notes last edited before iOS 18, or shares its ID with another paragraph,
`create` saves a new ID in the note first. Creating a link can therefore
change the note.

The first resilient link opens a small setup app, **NotesCTL Resilient
Links**, before it touches the note. It checks Tailscale, the Capability
Host's permissions, the Link Service, and the private HTTPS route. Cancelling
leaves the note and the registry unchanged. `--no-onboard` makes automation
fail instead of opening the app.

## How healing works

An anchor is the record NotesCTL keeps so it can find a paragraph again. For a
resilient link, NotesCTL stores the note title, the paragraph text, the text of
the nearest non-empty paragraphs before and after it, the position, and the
current UUID in a private registry at
`~/Library/Application Support/NotesCTL/paragraph-links.json`, readable only by
you (mode `0600`).

`heal` first checks the UUID. If it is gone, it looks for the paragraph by
exact text, then by text plus the surrounding paragraphs. An ambiguous match
fails and changes nothing. When NotesCTL assigns a new paragraph UUID, it keeps
the paragraph's links, highlights, emphasis, and other inline formatting.
After a heal, `open` refreshes the note and waits before it opens the new
URL, so Notes has time to load the change. On Tahoe this uses the same core
deep-write check as other native paragraph work and does not need Golden
Gate's section-link API.

Direct `applenotes://` URLs cannot heal themselves.

## The Link Service and Capability Host

NotesCTL installs `~/Applications/NotesCTL Link Service.app`, a small
background app with no special permissions. It owns the `notesctl://` URL
scheme. When someone clicks a `notesctl://paragraph/<anchor-id>` URL, macOS
launches the Link Service. It checks the URL, asks the Capability Host to run
the Notes paragraph lookup, and opens the fresh Apple Notes URL. Apps such as
Reminders or Safari only store or open the URL; NotesCTL adds nothing to them.

Healing needs the same Full Disk Access and private-helper access as other
deep writes. Those permissions belong to the Capability Host, the signed app
that holds NotesCTL's macOS permissions, so the grant you made in
`notesctl onboard` covers clicked links too. If you build from source, keep a
[stable signing identity](install.md#stable-signing-identity) so the grant
survives rebuilds.

## Cross-device healing

Tailscale is a private network service; your tailnet is your own set of
devices on it. For healing from another device, NotesCTL also installs
`~/Applications/NotesCTL Resilient Links.app` and
`~/Library/LaunchAgents/net.macstories.notesctl.resolver.plist`. A
LaunchAgent is a macOS background job that starts when you log in.

Choosing a resilient link starts the resolver, the Link Service's local web
server, on loopback only (reachable from this Mac alone). NotesCTL then
publishes it through Tailscale Serve on private HTTPS port `9390` and saves
the tailnet URL in a config file readable only by you (mode `0600`). The URL
contains only an opaque anchor UUID; note titles and paragraph text never
appear in the URL or the landing page. Serve is never Funnel, so only devices
in your tailnet can reach it.

The resolver waits briefly for a just-edited note to save before it looks up
the link. A normal match opens right away. A repaired match waits longer for
Notes and iCloud, posts a notification on the Mac that shows no note content,
and offers **Open exact paragraph**, **Open note instead**, and **Resolve
again**. The page remembers a failed hand-off to Notes so it does not redirect
in a loop. The HTTPS URL never changes and is never replaced on the
clipboard.

The resolver runs at most 16 requests at once. Each connection, and each
request's first line and headers, must arrive within five seconds. When all
16 are busy, it answers HTTP 503 with `code: "server_busy"`. A heal holds a
lock on its anchor through the Notes change and the registry save; a second
request for the same anchor gets HTTP 429 with
`code: "paragraph_heal_in_progress"` instead of waiting. Both answers are
uncached JSON.

`paragraph-link disable` removes the Serve route if it still points at the
resolver, stops the LaunchAgent, and deletes its config. Anchors stay. While
the `tailnet.auto-serve` preference is on, the next `notesctl config set` or
`config unset` of a `tailnet.*` preference starts the resolver again, so turn
the preference off first to keep it stopped. A setup that fails, for example because port `9390` already
serves something else, leaves the other route alone. `paragraph-link status`
reports Tailscale, Capability Host permission and readiness, the Link Service,
the resolver, and HTTPS readiness.

## Reference

- Flags for every `paragraph-link` subcommand:
  [Commands → Deep write](commands.md#deep-write-via-notesctl-private-most-commands-require---private)
- Registry format, matching strategy, and service internals:
  [Architecture → Paragraph-link paths](architecture.md#paragraph-link-paths)
