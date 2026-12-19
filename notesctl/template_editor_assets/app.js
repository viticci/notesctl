(() => {
  "use strict";

  const PLACEHOLDERS = [
    "content", "title", "id", "uuid", "folder", "account", "created", "modified",
    "tags", "index", "checked", "url", "path", "alt", "caption", "filename", "kind", "uti",
    "color", "highlight", "exportStem",
  ];
  const MODES = ["wrap", "linePrefix", "pattern", "plain", "omit"];
  const TOKEN_PREFIX = "X-NotesCTL-Token";
  const TOKEN_STORAGE_KEY = "notesctl.editor.token";
  const RESERVED_TEMPLATE_SLUG = "standard-markdown";
  const CUSTOM_TEMPLATE_SLUG = "custom-markdown";
  const BOOTSTRAP_RETRY_DELAYS = [0, 250, 750, 1500];

  // Plain English first; the mode keyword stays in the JSON, not in the UI.
  const MODE_META = {
    wrap: ["Wrap", "«»", "Put syntax before and after the content."],
    linePrefix: ["Prefix lines", ">_", "Add syntax to the start of every line."],
    pattern: ["Pattern", "{{}}", "Replace the element with your own text. Put {{content}} where the Notes text goes."],
    plain: ["Keep as-is", "=", "Export the text with no added syntax."],
    omit: ["Remove", "∅", "Leave this element out of the export."],
  };

  const INLINE_ORDER_LABELS = {
    superscript: "Superscript", subscript: "Subscript", highlight: "Highlight",
    strikethrough: "Strikethrough", underline: "Underline", italic: "Italic",
    bold: "Bold", color: "Text colour", link: "Link",
  };

  const RULE_GROUPS = [
    {
      name: "Whole note",
      rules: ["document.header", "document.footer", "document.separator"],
    },
    {
      name: "Paragraphs",
      rules: [
        "block.title", "block.heading", "block.subheading", "block.body", "block.bulleted",
        "block.dashed", "block.numbered", "block.checklist.checked",
        "block.checklist.unchecked", "block.code", "paragraph.quote",
      ],
    },
    {
      name: "Text formatting",
      rules: [
        "inline.bold", "inline.italic", "inline.underline", "inline.strikethrough",
        "inline.link", "inline.superscript", "inline.subscript", "inline.highlight.purple",
        "inline.highlight.pink", "inline.highlight.orange", "inline.highlight.mint",
        "inline.highlight.blue", "inline.color",
      ],
    },
    {
      name: "Attachments",
      rules: [
        "attachment.image", "attachment.drawing.classic", "attachment.drawing.paper",
        "attachment.table", "attachment.audio", "attachment.video", "attachment.pdf",
        "attachment.scan", "attachment.map", "attachment.url.image", "attachment.url",
        "attachment.other",
      ],
    },
  ];

  const LABELS = {
    "document.header": ["Note header", "Hd", "Added before every exported note"],
    "document.footer": ["Note footer", "Ft", "Added after every exported note"],
    "document.separator": ["Between notes", "§", "Sits between notes when you export more than one"],
    "block.title": ["Title", "T", "The note's title paragraph"],
    "block.heading": ["Heading", "H1", "A heading paragraph"],
    "block.subheading": ["Subheading", "H2", "A subheading paragraph"],
    "block.body": ["Body text", "¶", "An ordinary paragraph"],
    "block.bulleted": ["Bullet", "•", "An item in a bulleted list"],
    "block.dashed": ["Dash", "–", "An item in a dashed list"],
    "block.numbered": ["Numbered item", "1.", "An item in a numbered list"],
    "block.checklist.checked": ["Ticked item", "☑", "A completed checklist item"],
    "block.checklist.unchecked": ["Unticked item", "☐", "An open checklist item"],
    "block.code": ["Monospaced", "</>", "A monospaced paragraph"],
    "paragraph.quote": ["Quote", "❝", "A quoted paragraph"],
    "inline.bold": ["Bold", "B", "Bold text"],
    "inline.italic": ["Italic", "I", "Italic text"],
    "inline.underline": ["Underline", "U", "Underlined text"],
    "inline.strikethrough": ["Strikethrough", "S", "Struck-through text"],
    "inline.link": ["Link", "↗", "Linked text"],
    "inline.superscript": ["Superscript", "x²", "Superscript text"],
    "inline.subscript": ["Subscript", "x₂", "Subscript text"],
    "inline.highlight.purple": ["Purple highlight", "Pu", "Text highlighted purple"],
    "inline.highlight.pink": ["Pink highlight", "Pi", "Text highlighted pink"],
    "inline.highlight.orange": ["Orange highlight", "Or", "Text highlighted orange"],
    "inline.highlight.mint": ["Mint highlight", "Mi", "Text highlighted mint"],
    "inline.highlight.blue": ["Blue highlight", "Bl", "Text highlighted blue"],
    "inline.color": ["Coloured text", "#", "Text with a custom colour"],
    "attachment.image": ["Image", "▧", "An image attachment"],
    "attachment.drawing.classic": ["Classic drawing", "✎", "A PencilKit-era drawing"],
    "attachment.drawing.paper": ["Paper drawing", "✐", "A modern PaperKit drawing"],
    "attachment.table": ["Table", "▦", "A Notes table"],
    "attachment.audio": ["Audio", "♪", "An audio or voice recording"],
    "attachment.video": ["Video", "▶", "A video attachment"],
    "attachment.pdf": ["PDF", "PDF", "A PDF attachment"],
    "attachment.scan": ["Scan", "⌗", "A scanned document"],
    "attachment.map": ["Map", "⌖", "A map attachment"],
    "attachment.url.image": ["Image link", "IMG", "A rich link whose URL is an image"],
    "attachment.url": ["Rich link", "www", "A rich link preview"],
    "attachment.other": ["Other file", "…", "Any other attached file"],
  };

  const SAMPLES = {
    "document.header": "Template Preview",
    "document.footer": "Template Preview",
    "document.separator": "Next note",
    "block.title": "Template Preview",
    "block.heading": "A heading",
    "block.subheading": "A subheading",
    "block.body": "A body paragraph",
    "block.bulleted": "A bullet",
    "block.dashed": "A dashed item",
    "block.numbered": "A numbered item",
    "block.checklist.checked": "Finished task",
    "block.checklist.unchecked": "Open task",
    "block.code": "let ready = true",
    "paragraph.quote": "A quoted paragraph",
    "inline.bold": "Bold words",
    "inline.italic": "Italic words",
    "inline.underline": "Underlined words",
    "inline.strikethrough": "Struck words",
    "inline.link": "Example site",
    "inline.superscript": "2",
    "inline.subscript": "2",
    "inline.highlight.purple": "Purple note",
    "inline.highlight.pink": "Pink note",
    "inline.highlight.orange": "Orange note",
    "inline.highlight.mint": "Mint note",
    "inline.highlight.blue": "Important context",
    "inline.color": "Colored words",
    "attachment.image": "sample image.png",
    "attachment.drawing.classic": "classic drawing.svg",
    "attachment.drawing.paper": "paper drawing.svg",
    "attachment.table": "| Feature | Status |",
    "attachment.audio": "recording.m4a",
    "attachment.video": "clip.mov",
    "attachment.pdf": "document.pdf",
    "attachment.scan": "scan.png",
    "attachment.map": "Rome",
    "attachment.url.image": "cdn.example.com/preview.png",
    "attachment.url": "Example link",
    "attachment.other": "archive.zip",
  };

  const state = {
    token: "",
    template: null,
    standard: null,
    selected: "block.title",
    initialName: null,
    savedTemplates: [],
    dirty: false,
    filter: "all",
    outputTab: "markdown",
    jsonScope: "override",
    jsonText: "",
    noteCollapsed: false,
    sampleNote: null,
    paletteMatches: [],
    paletteIndex: 0,
    renderSequence: 0,
    renderTimer: null,
    artifact: "command",
    lastProof: "",
    lastSyntaxField: null,
    pendingReplaceSlug: null,
    bootstrapSequence: 0,
    eventsBound: false,
  };

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));
  const clone = (value) => JSON.parse(JSON.stringify(value));
  const same = (left, right) => JSON.stringify(left) === JSON.stringify(right);

  function element(tag, options = {}, children = []) {
    const node = document.createElement(tag);
    const {className, text, dataset, attrs, ...rest} = options;
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    Object.assign(node, rest);
    if (dataset) Object.assign(node.dataset, dataset);
    if (attrs) {
      for (const [name, value] of Object.entries(attrs)) node.setAttribute(name, value);
    }
    for (const child of children) {
      if (child) node.append(child);
    }
    return node;
  }

  function deepMergeTemplate(base, incoming) {
    const merged = clone(base);
    for (const [key, value] of Object.entries(incoming || {})) {
      if (value && typeof value === "object" && !Array.isArray(value) && merged[key] && typeof merged[key] === "object" && !Array.isArray(merged[key])) {
        merged[key] = deepMergeTemplate(merged[key], value);
      } else {
        merged[key] = clone(value);
      }
    }
    return merged;
  }

  function isLoopbackHostname(hostname) {
    const normalized = String(hostname || "").toLowerCase().replace(/^\[|\]$/g, "");
    if (normalized === "localhost" || normalized.endsWith(".localhost")) return true;
    if (normalized === "::1" || normalized === "0:0:0:0:0:0:0:1") return true;
    const octets = normalized.split(".");
    return octets.length === 4
      && octets[0] === "127"
      && octets.every((octet) => /^\d{1,3}$/.test(octet) && Number(octet) <= 255);
  }

  function tokenStorageForLocation(locationLike, storageHost) {
    const secureRemoteOrigin = String(locationLike.protocol || "").toLowerCase() === "https:"
      && !isLoopbackHostname(locationLike.hostname);
    const storageName = secureRemoteOrigin ? "localStorage" : "sessionStorage";
    try {
      return storageHost[storageName];
    } catch (_error) {
      // A fresh fragment remains usable when browser storage is disabled.
      return null;
    }
  }

  function readTokenFromLocation(locationLike, historyLike, storageLike, clearFragment = true) {
    const parameters = new URLSearchParams(locationLike.hash.slice(1));
    const fragmentToken = parameters.get("token") || "";
    let storedToken = "";
    try {
      storedToken = storageLike.getItem(TOKEN_STORAGE_KEY) || "";
      if (fragmentToken) storageLike.setItem(TOKEN_STORAGE_KEY, fragmentToken);
    } catch (_error) {
      // A disabled storage backend should not prevent a fresh tokenized URL from working.
    }
    if (clearFragment && locationLike.hash) {
      historyLike.replaceState(null, "", `${locationLike.pathname}${locationLike.search}`);
    }
    return fragmentToken || storedToken;
  }

  function clearLocationFragment(locationLike, historyLike) {
    if (locationLike.hash) {
      historyLike.replaceState(null, "", `${locationLike.pathname}${locationLike.search}`);
    }
  }

  function clearStoredToken(storageLike) {
    try {
      storageLike.removeItem(TOKEN_STORAGE_KEY);
    } catch (_error) {
      // The server is already closing; an unavailable storage backend needs no recovery.
    }
  }

  function clearTokenForLocation(locationLike, storageHost) {
    clearStoredToken(tokenStorageForLocation(locationLike, storageHost));
  }

  async function clearTokenAfterSuccessfulShutdown(requestShutdown, locationLike, storageHost) {
    await requestShutdown();
    clearTokenForLocation(locationLike, storageHost);
  }

  function readToken() {
    // Keep the capability in the fragment until the first bootstrap succeeds.
    // That leaves a failed first load recoverable even when Safari discards
    // sessionStorage while handing a tab off between apps.
    const storage = tokenStorageForLocation(location, window);
    state.token = readTokenFromLocation(location, history, storage, false);
  }

  async function api(path, options = {}) {
    if (!state.token) {
      throw new Error("This link is missing its access key. Open a fresh editor link from NotesCTL on your Mac.");
    }
    const headers = {...(options.headers || {}), [TOKEN_PREFIX]: state.token};
    const request = {method: options.method || "GET", headers};
    if (Object.prototype.hasOwnProperty.call(options, "body")) {
      headers["Content-Type"] = "application/json";
      request.body = JSON.stringify(options.body);
    }
    const response = await fetch(path, request);
    let payload;
    try {
      payload = await response.json();
    } catch (_error) {
      const error = new Error(`The local editor returned HTTP ${response.status} without JSON.`);
      error.status = response.status;
      throw error;
    }
    if (!response.ok) {
      const error = new Error(payload.message || `The local editor returned HTTP ${response.status}.`);
      error.payload = payload;
      error.status = response.status;
      throw error;
    }
    return payload;
  }

  const wait = (milliseconds) => new Promise((resolve) => setTimeout(resolve, milliseconds));

  function isTransientBootstrapError(error) {
    if (error instanceof TypeError) return true;
    return Number.isInteger(error?.status) && error.status >= 500 && error.status <= 599;
  }

  function setWorkbenchControlsEnabled(enabled) {
    $$('[data-requires-workbench]').forEach((control) => {
      control.disabled = !enabled;
    });
  }

  function setEditorState(value, body = document.body) {
    if (!["loading", "ready", "unavailable"].includes(value)) {
      throw new Error(`Unknown editor state: ${value}`);
    }
    body.dataset.editorState = value;
    body.setAttribute("aria-busy", String(value === "loading"));
  }

  function compactChangedCount(value) {
    const count = Math.max(0, Number.parseInt(value, 10) || 0);
    return count > 999 ? "999+" : String(count);
  }

  function visualViewportGeometry(viewport, fallbackHeight) {
    const scale = Number(viewport?.scale || 1);
    if (Math.abs(scale - 1) > 0.01) return null;
    return {
      height: Math.max(1, Math.round(viewport?.height || fallbackHeight)),
      offsetTop: Math.max(0, Math.round(viewport?.offsetTop || 0)),
    };
  }

  function syncVisualViewportHeight() {
    const geometry = visualViewportGeometry(window.visualViewport, window.innerHeight);
    if (!geometry) return;
    document.documentElement.style.setProperty("--editor-viewport-height", `${geometry.height}px`);
    document.documentElement.style.setProperty("--editor-viewport-offset-top", `${geometry.offsetTop}px`);
    const active = document.activeElement;
    if (active?.matches("input, textarea, select") && active.closest("dialog[open]")) {
      window.requestAnimationFrame(() => active.scrollIntoView({block: "nearest", inline: "nearest"}));
    }
  }

  function renderBootstrapState(message, {error = null, retry = false} = {}) {
    setEditorState(error ? "unavailable" : "loading");
    setWorkbenchControlsEnabled(false);
    const container = $("#element-groups");
    const panel = element("div", {
      className: "element-group",
      attrs: {role: error ? "alert" : "status"},
    });
    const mark = $(".brand-mark").cloneNode(true);
    mark.classList.add("state-mark");
    mark.setAttribute("width", "56");
    mark.setAttribute("height", "56");
    panel.append(
      mark,
      element("p", {
        className: "bootstrap-eyebrow",
        text: error ? "Editor offline" : "Opening workbench",
      }),
      element("h3", {
        className: "bootstrap-title",
        text: error ? "This workbench lost its connection." : "Setting out the markup desk…",
      }),
      element("p", {className: "empty-search", text: message}),
    );
    if (retry) {
      panel.append(element("button", {
        type: "button",
        className: "text-button",
        text: "Try again",
        dataset: {action: "retry-bootstrap"},
      }));
    }
    panel.append(element("p", {className: "bootstrap-privacy", text: "Notes stay on this Mac."}));
    container.replaceChildren(panel);
    $("#mapped-count").textContent = error ? "Unavailable" : "Loading…";
  }

  function displayBootstrapError(error) {
    const message = error?.message || "The editor could not load its template.";
    renderBootstrapState(message, {error, retry: true});
    setStatus("Could not open the editor", "error");
    const summary = $("#validation-summary");
    summary.classList.add("is-error");
    summary.textContent = message;
    $("#markdown-output").textContent = "Reconnect here, or open a fresh editor URL from NotesCTL.";
  }

  function applyBootstrap(bootstrap) {
    state.standard = clone(bootstrap.standardTemplate);
    state.template = deepMergeTemplate(state.standard, bootstrap.template);
    state.initialName = bootstrap.initialName;
    state.savedTemplates = bootstrap.templates.map((item) => item.name);
    state.sampleNote = bootstrap.sample?.note || null;
    $("#template-name").value = state.template.name || "Untitled Template";
    setDirty(false);
    renderTemplatePicker();
    renderElementList();
    renderRuleEditor();
    renderSampleNote();
    setWorkbenchControlsEnabled(true);
    state.lastProof = bootstrap.sample?.markdown || "";
    $("#markdown-output").textContent = state.lastProof || "Generating Markdown…";
    updateOutputMeta();
    const summary = $("#validation-summary");
    summary.classList.remove("is-error");
    summary.textContent = "Checking the template with NotesCTL…";
    clearLocationFragment(location, history);
    setEditorState("ready");
    setStatus("Ready", "ok");
    scheduleRender(true);
  }

  function bootstrapPath(search) {
    const name = new URLSearchParams(search).get("template");
    return name ? `/api/bootstrap?${new URLSearchParams({template: name})}` : "/api/bootstrap";
  }

  // The menu appears only when there is a saved template to switch to, and not
  // for a run started from a file (?initial=1), which has no saved name yet.
  function renderTemplatePicker() {
    const select = $("#template-select");
    const names = [RESERVED_TEMPLATE_SLUG, ...state.savedTemplates];
    select.replaceChildren(...names.map((name) => element("option", {text: name, attrs: {value: name}})));
    select.value = state.initialName || RESERVED_TEMPLATE_SLUG;
    const fromFile = !state.initialName && new URLSearchParams(location.search).has("initial");
    $("#template-picker").hidden = fromFile || state.savedTemplates.length === 0;
  }

  // JSON that was typed but not applied counts too, though Save would not keep it.
  function hasUnsavedWork() {
    return state.dirty || $("#json-source").value !== state.jsonText;
  }

  function openTemplate(name) {
    // Show the current name until the page loads again with the new one. Ask
    // here because Safari on iPhone and iPad skips the beforeunload prompt.
    renderTemplatePicker();
    if (hasUnsavedWork() && !window.confirm(`Open ${name} and lose your unsaved changes?`)) return;
    setDirty(false);
    state.jsonText = $("#json-source").value;
    location.search = new URLSearchParams({template: name}).toString();
  }

  async function bootstrapEditor() {
    const sequence = ++state.bootstrapSequence;
    if (location.hash) readToken();
    let lastError = null;
    for (let attempt = 0; attempt < BOOTSTRAP_RETRY_DELAYS.length; attempt += 1) {
      const delay = BOOTSTRAP_RETRY_DELAYS[attempt];
      renderBootstrapState(attempt === 0 ? "Loading the template…" : "Reconnecting to NotesCTL…");
      if (delay) await wait(delay);
      if (sequence !== state.bootstrapSequence) return;
      try {
        const bootstrap = await api(bootstrapPath(location.search));
        if (sequence !== state.bootstrapSequence) return;
        applyBootstrap(bootstrap);
        return;
      } catch (error) {
        lastError = error;
        if (error?.payload?.code === "template_not_found") {
          // A link, or the run that opened it, outlives a deleted template:
          // open the default by name, because that one always exists.
          history.replaceState(null, "", `${location.pathname}?template=${RESERVED_TEMPLATE_SLUG}${location.hash}`);
          showToast("That template no longer exists.");
          attempt = -1;
          continue;
        }
        if (!isTransientBootstrapError(error) || attempt === BOOTSTRAP_RETRY_DELAYS.length - 1) break;
      }
    }
    if (sequence === state.bootstrapSequence) displayBootstrapError(lastError);
  }

  function setStatus(message, kind = "") {
    const status = $("#sync-status");
    status.classList.toggle("is-error", kind === "error");
    status.textContent = message;
  }

  function setDirty(value = true) {
    state.dirty = value;
    $("#dirty-marker").classList.toggle("is-dirty", value);
  }

  function showToast(message) {
    const toast = $("#toast");
    toast.textContent = message;
    toast.classList.add("is-visible");
    clearTimeout(toast.dataset.timer);
    toast.dataset.timer = String(setTimeout(() => toast.classList.remove("is-visible"), 2600));
  }

  function ruleMeta(id) {
    return LABELS[id] || [id, "·", id];
  }

  function richLinkImageOptionState(options = {}) {
    return {
      richLinkImages: options.richLinkImages === true,
      richLinkImageCaption: options.richLinkImageCaption === "followingItalicParagraph"
        ? "followingItalicParagraph"
        : "none",
    };
  }

  function updateRichLinkImageOptions(options, name, checked) {
    const next = {...options};
    if (name === "richLinkImages") {
      next.richLinkImages = Boolean(checked);
      if (!next.richLinkImages) next.richLinkImageCaption = "none";
    } else if (name === "richLinkImageCaption") {
      next.richLinkImageCaption = checked ? "followingItalicParagraph" : "none";
      if (checked) next.richLinkImages = true;
    }
    return next;
  }

  function isRuleCustomized(template, standard, id) {
    if (!same(template?.rules?.[id], standard?.rules?.[id])) return true;
    if (id !== "attachment.url.image") return false;
    return !same(
      richLinkImageOptionState(template?.options),
      richLinkImageOptionState(standard?.options),
    );
  }

  function isCustomRule(id) {
    return isRuleCustomized(state.template, state.standard, id);
  }

  function allRuleIds() {
    return RULE_GROUPS.flatMap((group) => group.rules);
  }

  function changedRuleIds() {
    return allRuleIds().filter(isCustomRule);
  }

  function ruleMatchesFilter(id) {
    if (state.filter === "changed") return isCustomRule(id);
    if (state.filter === "standard") return !isCustomRule(id);
    return true;
  }

  function ruleSyntaxSummary(id) {
    const rule = state.template?.rules?.[id] || {};
    if (rule.mode === "omit") return "removed";
    if (rule.mode === "plain") return "no syntax added";
    if (rule.mode === "wrap") return `${rule.before || ""}TEXT${rule.after || ""}`.replace(/\n/g, "⏎");
    return String(rule.value || "").replace(/\n/g, "⏎");
  }

  function renderElementList(filter = "") {
    const container = $("#element-groups");
    const needle = filter.trim().toLocaleLowerCase();
    const fragments = [];
    for (const group of RULE_GROUPS) {
      const matches = group.rules.filter((id) => {
        if (!ruleMatchesFilter(id)) return false;
        const [label, , description] = ruleMeta(id);
        return !needle || `${label} ${description} ${id}`.toLocaleLowerCase().includes(needle);
      });
      if (!matches.length) continue;
      const changedHere = group.rules.filter(isCustomRule).length;
      const section = element("section", {className: "element-group"});
      section.append(element("h3", {}, [
        element("span", {text: group.name}),
        element("span", {text: changedHere ? `${changedHere} changed` : ""}),
      ]));
      for (const id of matches) {
        const [label, glyph] = ruleMeta(id);
        const custom = isCustomRule(id);
        const button = element("button", {
          className: `element-button${id === state.selected ? " is-selected" : ""}`,
          type: "button",
          dataset: {ruleId: id},
          attrs: {"aria-pressed": id === state.selected ? "true" : "false"},
        }, [
          element("span", {className: "element-glyph", text: glyph, attrs: {"aria-hidden": "true"}}),
          element("span", {className: "element-text"}, [
            element("span", {className: "element-name", text: label}),
            element("span", {className: "element-id", text: id}),
          ]),
          element("span", {
            className: `change-dot${custom ? " is-changed" : ""}`,
            attrs: {"aria-label": custom ? "Changed" : "Standard"},
          }),
        ]);
        section.append(button);
      }
      fragments.push(section);
    }
    if (!fragments.length) {
      fragments.push(element("p", {className: "empty-search", text: "No elements match that search."}));
    }
    container.replaceChildren(...fragments);

    const changed = changedRuleIds().length;
    const total = allRuleIds().length;
    $("#count-all").textContent = String(total);
    $("#count-changed").textContent = String(changed);
    $("#count-standard").textContent = String(total - changed);
    $("#mapped-count").textContent = `${total} elements`;
    $("#changed-count").textContent = changed === 1 ? "1 change" : `${changed} changes`;
    $("#changed-count-compact").textContent = compactChangedCount(changed);
    $("#changed-pill").classList.toggle("is-changed", changed > 0);
    $$(".chip").forEach((chip) => {
      const active = chip.dataset.filter === state.filter;
      chip.classList.toggle("is-active", active);
      chip.setAttribute("aria-pressed", String(active));
    });
  }

  function sampleContext(id, content) {
    return {
      content,
      title: "Template Preview",
      id: "42",
      uuid: "SAMPLE-NOTE-UUID",
      folder: "Samples",
      account: "iCloud",
      created: "2026-07-10T10:00:00+02:00",
      modified: "2026-07-10T10:05:00+02:00",
      tags: "preview, notesctl",
      index: "1",
      checked: id.endsWith("checked") ? "true" : "false",
      url: id === "inline.link"
        ? "https://example.com/articles/preview"
        : id === "attachment.url.image"
          ? "https://cdn.example.com/images/template-preview.png"
          : "https://example.com",
      path: "preview.assets/sample.png",
      alt: id === "attachment.url.image" ? "Left: ChatGPT Work." : content,
      caption: id === "attachment.url.image" ? "Left: ChatGPT Work." : "",
      filename: content,
      kind: id.split(".")[1] || "",
      uti: id.includes("drawing.paper") ? "com.apple.paper" : "public.data",
      color: "#3366FF",
      highlight: id.split(".").at(-1) || "",
      exportStem: "preview",
    };
  }

  function substitute(pattern, context) {
    return String(pattern).replace(/\{\{\s*([A-Za-z][A-Za-z0-9]*)\s*\}\}/g, (_all, name) => context[name] || "");
  }

  function localRulePreview(id, rule) {
    const content = SAMPLES[id] || "Sample";
    const context = sampleContext(id, content);
    switch (rule.mode) {
      case "omit": return "∅ omitted";
      case "plain": return content;
      case "wrap": return `${substitute(rule.before || "", context)}${content}${substitute(rule.after || "", context)}`;
      case "linePrefix": return content.split("\n").map((line) => `${substitute(rule.value || "", context)}${line}`).join("\n");
      case "pattern": return substitute(rule.value || "", context);
      default: return content;
    }
  }

  function syntaxFieldNames(rule) {
    if (rule.mode === "wrap") return ["before", "after"];
    if (rule.mode === "linePrefix" || rule.mode === "pattern") return ["value"];
    return [];
  }

  function preferredSyntaxField(rule, lastFocused = null) {
    const fields = syntaxFieldNames(rule);
    if (!fields.length) return null;
    return fields.includes(lastFocused) ? lastFocused : fields[0];
  }

  function makeCard(title, children) {
    return element("section", {className: "card"}, [
      element("h3", {text: title}),
      ...children,
    ]);
  }

  function makeField(labelText, name, value, help, multiline = false) {
    const wrapper = element("label", {className: "rule-field"});
    wrapper.append(element("span", {className: "field-label", text: labelText}));
    const control = multiline
      ? element("textarea", {name, value: value || "", rows: 3, spellcheck: false})
      : element("input", {name, value: value || "", type: "text", spellcheck: false, autocomplete: "off"});
    wrapper.append(control);
    if (help) wrapper.append(element("span", {className: "field-help", text: help}));
    return wrapper;
  }

  function makeTranslation(id, rule) {
    const source = SAMPLES[id] || "Sample";
    const output = localRulePreview(id, rule);
    return makeCard("What this does", [
      element("div", {className: "translation"}, [
        element("div", {className: "translation-side"}, [
          element("span", {className: "translation-label", text: "In Notes"}),
          element("code", {className: "translation-value", text: source}),
        ]),
        element("div", {className: "translation-arrow", attrs: {"aria-hidden": "true"}}),
        element("div", {className: "translation-side is-output"}, [
          element("span", {className: "translation-label", text: "In Markdown"}),
          element("code", {className: "translation-value translation-output", text: output}),
        ]),
      ]),
    ]);
  }

  function makeModeGrid(rule) {
    const grid = element("div", {className: "mode-grid"});
    for (const mode of MODES) {
      const [label, glyph] = MODE_META[mode];
      grid.append(element("button", {
        type: "button",
        className: `mode-button${rule.mode === mode ? " is-active" : ""}`,
        dataset: {mode},
        attrs: {"aria-pressed": rule.mode === mode ? "true" : "false"},
      }, [
        element("span", {className: "mode-glyph", text: glyph, attrs: {"aria-hidden": "true"}}),
        element("span", {text: label}),
      ]));
    }
    return makeCard("How it is written", [
      grid,
      element("p", {className: "mode-help", text: MODE_META[rule.mode]?.[2] || ""}),
    ]);
  }

  function makeSyntaxCard(id, rule) {
    const fields = [];
    if (rule.mode === "wrap") {
      fields.push(
        makeField("Before the content", "before", rule.before, "Placed in front of the Notes text. Variables allowed."),
        makeField("After the content", "after", rule.after, "Placed after it. Leave empty for one-sided syntax."),
      );
    } else if (rule.mode === "linePrefix") {
      fields.push(makeField("Start of every line", "value", rule.value, "Added to each line. Variables allowed.", true));
    } else if (rule.mode === "pattern") {
      fields.push(makeField("Replacement", "value", rule.value, "Put {{content}} where the Notes text belongs.", true));
    } else {
      return null;
    }

    const chips = element("div", {className: "variable-row"}, [
      element("span", {className: "field-label", text: "Insert a variable"}),
    ]);
    for (const name of PLACEHOLDERS) {
      chips.append(element("button", {
        type: "button",
        className: "variable-chip",
        text: `{{${name}}}`,
        dataset: {placeholder: name},
      }));
    }
    fields.push(chips);
    return makeCard("Syntax", fields);
  }

  function makeJoinField(id, rule) {
    if (!id.startsWith("block.") && id !== "paragraph.quote") return null;
    const wrapper = element("label", {className: "rule-field"});
    wrapper.append(element("span", {className: "field-label", text: "Spacing between neighbours"}));
    const select = element("select", {name: "join"});
    for (const [value, label] of [["paragraph", "Blank line"], ["line", "Single line break"], ["none", "No break"]]) {
      select.append(element("option", {value, text: label, selected: (rule.join || "paragraph") === value}));
    }
    wrapper.append(select);
    wrapper.append(element("span", {className: "field-help", text: "Applies between neighbouring elements of this kind, such as list items."}));
    return makeCard("Spacing", [wrapper]);
  }

  function makeInlineOrderCard(id) {
    if (!id.startsWith("inline.")) return null;
    const order = state.template.inlineOrder || [];
    const current = id.split(".")[1];
    const list = element("div", {className: "order-list"});
    order.forEach((name, index) => {
      const isCurrent = name === current || (current === "highlight" && name === "highlight");
      list.append(element("div", {className: `order-row${isCurrent ? " is-current" : ""}`}, [
        element("span", {className: "order-index", text: String(index + 1)}),
        element("span", {text: INLINE_ORDER_LABELS[name] || name}),
        element("button", {
          type: "button",
          className: "order-move",
          text: "↑",
          disabled: index === 0,
          dataset: {orderMove: "up", orderName: name},
          attrs: {"aria-label": `Move ${INLINE_ORDER_LABELS[name] || name} earlier`},
        }),
        element("button", {
          type: "button",
          className: "order-move",
          text: "↓",
          disabled: index === order.length - 1,
          dataset: {orderMove: "down", orderName: name},
          attrs: {"aria-label": `Move ${INLINE_ORDER_LABELS[name] || name} later`},
        }),
      ]));
    });
    return makeCard("Order of text formatting", [
      element("p", {className: "mode-help", text: "Applied first to last, inner to outer. Whatever sits last wraps everything else."}),
      list,
    ]);
  }

  function makeRichLinkImageOptions() {
    const options = richLinkImageOptionState(state.template.options);
    const images = element("label", {className: "image-option"}, [
      element("input", {type: "checkbox", name: "richLinkImages", checked: options.richLinkImages}),
      element("span", {}, [
        element("span", {text: "Convert image URL rich links to Markdown images"}),
        element("span", {className: "option-help", text: "Only applies to rich links whose URL ends in a common image extension."}),
      ]),
    ]);
    const caption = element("label", {className: "image-option"}, [
      element("input", {
        type: "checkbox",
        name: "richLinkImageCaption",
        checked: options.richLinkImageCaption === "followingItalicParagraph",
      }),
      element("span", {}, [
        element("span", {text: "Use the immediately following all-italic paragraph as image alt text"}),
        element("span", {className: "option-help", text: "This consumes the original paragraph. Alt text is not a visible caption."}),
      ]),
    ]);
    return makeCard("Image URL rich link", [images, caption]);
  }

  function fillRuleStatus(container, custom) {
    container.replaceChildren(
      element("span", {
        className: `rule-badge${custom ? " is-changed" : ""}`,
        text: custom ? "Changed from standard" : "Standard",
      }),
      ...(custom
        ? [element("button", {type: "button", className: "button button-quiet", text: "Reset this element", dataset: {action: "reset-rule"}})]
        : []),
      element("button", {type: "button", className: "text-button", text: "Copy rule JSON", dataset: {action: "copy-rule-json"}}),
    );
  }

  /* Typing must not re-render the editor under the caret, so the badge and its
     reset button are patched in place instead. */
  function updateRuleStatus() {
    const container = $(".rule-status");
    if (container) fillRuleStatus(container, isCustomRule(state.selected));
  }

  function renderRuleEditor() {
    const container = $("#rule-editor");
    if (!state.template) return;
    const id = state.selected;
    const rule = state.template.rules[id] || {mode: "plain"};
    const [label, glyph, description] = ruleMeta(id);
    const custom = isCustomRule(id);

    const head = element("div", {className: "rule-head"}, [
      element("span", {className: "rule-head-glyph", text: glyph, attrs: {"aria-hidden": "true"}}),
      element("div", {}, [
        element("h2", {text: label}),
        element("p", {text: description}),
        element("code", {className: "rule-id", text: id}),
      ]),
    ]);

    const status = element("div", {className: "rule-status"});
    fillRuleStatus(status, custom);

    const pieces = [
      head,
      status,
      makeTranslation(id, rule),
      makeModeGrid(rule),
      makeSyntaxCard(id, rule),
      makeJoinField(id, rule),
      id === "attachment.url.image" ? makeRichLinkImageOptions() : null,
      makeInlineOrderCard(id),
    ].filter(Boolean);

    container.replaceChildren(...pieces);
    updateResultBar();
  }

  function updateResultBar() {
    const bar = $("#result-bar");
    if (!state.template) return;
    const rule = state.template.rules[state.selected] || {mode: "plain"};
    $("#result-text").textContent = localRulePreview(state.selected, rule);
    bar.setAttribute("aria-hidden", "false");
  }

  function ruleForMode(mode, previous) {
    const next = {mode};
    if (previous.join) next.join = previous.join;
    if (mode === "wrap") {
      next.before = previous.before || "";
      next.after = previous.after || "";
    } else if (mode === "linePrefix" || mode === "pattern") {
      next.value = previous.value || "";
    }
    return next;
  }

  function updateRuleFromEditor(event) {
    if (!state.template) return;
    const target = event.target;
    const id = state.selected;
    const current = state.template.rules[id] || {mode: "plain"};

    if (target.name === "richLinkImages" || target.name === "richLinkImageCaption") {
      state.template.options = updateRichLinkImageOptions(state.template.options || {}, target.name, target.checked);
      changed();
      renderRuleEditor();
      return;
    }
    if (target.name === "join") {
      current.join = target.value;
      state.template.rules[id] = current;
      changed();
      return;
    }
    if (["before", "after", "value"].includes(target.name)) {
      current[target.name] = target.value;
      state.template.rules[id] = current;
      changed();
      const preview = $(".translation-output");
      if (preview) preview.textContent = localRulePreview(id, current);
      updateResultBar();
    }
  }

  function setRuleMode(mode) {
    const id = state.selected;
    const current = state.template.rules[id] || {mode: "plain"};
    if (current.mode === mode) return;
    state.template.rules[id] = ruleForMode(mode, current);
    changed();
    renderRuleEditor();
  }

  function moveInlineOrder(name, direction) {
    const order = [...(state.template.inlineOrder || [])];
    const index = order.indexOf(name);
    const target = direction === "up" ? index - 1 : index + 1;
    if (index < 0 || target < 0 || target >= order.length) return;
    order.splice(target, 0, order.splice(index, 1)[0]);
    state.template.inlineOrder = order;
    changed();
    renderRuleEditor();
  }

  function changed() {
    setDirty(true);
    renderElementList($("#element-search").value);
    renderSampleNote();
    updateRuleStatus();
    scheduleRender();
    updateArtifacts();
    if (state.outputTab === "json") renderJson();
    if (state.outputTab === "changes") renderChanges();
  }

  function displayValidation(error, target = $("#validation-summary")) {
    const errors = error?.payload?.errors;
    target.classList.add("is-error");
    target.textContent = Array.isArray(errors) && errors.length
      ? errors.map((item) => `${item.path}: ${item.message}`).join(" · ")
      : error.message || "Template validation failed.";
  }

  function updateOutputMeta() {
    const lines = state.lastProof ? state.lastProof.split("\n").length : 0;
    $("#output-meta-text").textContent = `${lines} lines · ${state.lastProof.length.toLocaleString()} characters`;
  }

  async function renderProof() {
    const sequence = ++state.renderSequence;
    setStatus("Rendering…");
    try {
      const result = await api("/api/render", {method: "POST", body: {template: state.template}});
      if (sequence !== state.renderSequence) return;
      state.lastProof = result.markdown || "";
      $("#markdown-output").textContent = state.lastProof || "(This template omits the entire sample.)";
      updateOutputMeta();
      const summary = $("#validation-summary");
      summary.classList.remove("is-error");
      summary.textContent = "Checked by NotesCTL.";
      setStatus("Up to date", "ok");
    } catch (error) {
      if (sequence !== state.renderSequence) return;
      displayValidation(error);
      setStatus("Needs attention", "error");
    }
  }

  function scheduleRender(immediate = false) {
    clearTimeout(state.renderTimer);
    state.renderTimer = setTimeout(renderProof, immediate ? 0 : 240);
  }

  /* --- Sample note ------------------------------------------------------ */

  function blockRuleId(block) {
    if (block.blockQuote) return "paragraph.quote";
    const style = String(block.style || "body");
    if (style === "checklist") {
      return block.checked ? "block.checklist.checked" : "block.checklist.unchecked";
    }
    const known = {
      title: "block.title", heading: "block.heading", subheading: "block.subheading",
      body: "block.body", bulleted: "block.bulleted", dashed: "block.dashed",
      numbered: "block.numbered", code: "block.code", monospaced: "block.code",
    };
    return known[style] || "block.body";
  }

  function runClassName(run) {
    const names = [];
    if (run.bold) names.push("run-bold");
    if (run.italic) names.push("run-italic");
    if (run.underlined) names.push("run-underline");
    if (run.strikethrough) names.push("run-strike");
    if (run.link) names.push("run-link");
    if (run.highlight) names.push("run-highlight");
    if (run.monospaced) names.push("run-code");
    return names.join(" ");
  }

  function runRuleId(run) {
    if (run.link) return "inline.link";
    if (run.highlight) return `inline.highlight.${String(run.highlight).toLocaleLowerCase()}`;
    if (run.bold) return "inline.bold";
    if (run.italic) return "inline.italic";
    if (run.underlined) return "inline.underline";
    if (run.strikethrough) return "inline.strikethrough";
    if (run.color) return "inline.color";
    return null;
  }

  function attachmentRuleId(attachment) {
    const kind = String(attachment?.kind || "other").toLocaleLowerCase();
    const uti = String(attachment?.uti || "").toLocaleLowerCase();
    if (kind === "drawing") return uti.includes("paper") ? "attachment.drawing.paper" : "attachment.drawing.classic";
    if (kind === "url") {
      const url = String(attachment?.url || "").toLocaleLowerCase();
      return /\.(png|jpe?g|gif|webp|heic|tiff?)(\?|#|$)/.test(url) ? "attachment.url.image" : "attachment.url";
    }
    const known = ["image", "table", "audio", "video", "pdf", "scan", "map"];
    return known.includes(kind) ? `attachment.${kind}` : "attachment.other";
  }

  function renderNoteBlock(block, note) {
    const ruleId = blockRuleId(block);
    const attachmentRun = (block.runs || []).find((run) => run.attachmentMarker);
    if (attachmentRun) {
      const attachment = (note.attachments || []).find(
        (item) => String(item.identifier) === String(attachmentRun.attachmentIdentifier),
      ) || {};
      const id = attachmentRuleId(attachment);
      const [label] = ruleMeta(id);
      return element("button", {
        type: "button",
        className: `note-block note-attachment${id === state.selected ? " is-active" : ""}`,
        dataset: {ruleId: id},
      }, [
        element("span", {className: "attachment-kind", text: label}),
        element("span", {text: attachment.title || attachment.filename || "Attachment"}),
      ]);
    }

    const classes = {
      "block.title": "note-title", "block.heading": "note-heading",
      "block.subheading": "note-subheading", "block.code": "note-code",
      "paragraph.quote": "note-quote",
    };
    const bullets = {
      "block.bulleted": "• ", "block.dashed": "– ", "block.numbered": "1. ",
      "block.checklist.checked": "☑ ", "block.checklist.unchecked": "☐ ",
    };
    const button = element("button", {
      type: "button",
      className: `note-block ${classes[ruleId] || (bullets[ruleId] ? "note-list" : "note-body")}${ruleId === state.selected ? " is-active" : ""}`,
      dataset: {ruleId},
    });
    if (bullets[ruleId]) button.append(element("span", {text: bullets[ruleId], attrs: {"aria-hidden": "true"}}));
    for (const run of block.runs || []) {
      const runId = runRuleId(run);
      button.append(element("span", {
        className: runClassName(run),
        text: run.text || "",
        dataset: runId ? {ruleId: runId} : {},
      }));
    }
    if (!(block.runs || []).length) button.append(element("span", {text: block.text || ""}));
    return button;
  }

  function renderSampleNote() {
    const container = $("#sample-note");
    if (!container) return;
    const note = state.sampleNote;
    if (!note) {
      container.replaceChildren(element("p", {className: "empty-search", text: "The sample note is unavailable."}));
      return;
    }
    const card = element("article", {className: "note-card"});
    card.append(element("p", {
      className: "note-meta",
      text: `${note.folder || "Notes"} · ${(note.tags || []).join(", ") || "no tags"}`,
    }));
    for (const block of note.blocks || []) card.append(renderNoteBlock(block, note));
    container.replaceChildren(card);
  }

  /* --- Output tabs ------------------------------------------------------ */

  function overrideTemplate() {
    const overrides = {};
    for (const id of changedRuleIds()) overrides[id] = state.template.rules[id];
    const payload = {
      schemaVersion: state.template.schemaVersion,
      name: state.template.name,
      extends: "standard-markdown",
      rules: overrides,
    };
    if (!same(state.template.inlineOrder, state.standard.inlineOrder)) {
      payload.inlineOrder = state.template.inlineOrder;
    }
    if (!same(state.template.options, state.standard.options)) {
      payload.options = state.template.options;
    }
    return payload;
  }

  function renderJson() {
    const source = $("#json-source");
    if (document.activeElement === source) return;
    const payload = state.jsonScope === "override" ? overrideTemplate() : state.template;
    source.value = state.jsonText = JSON.stringify(payload, null, 2);
    $("#json-scope-label").textContent = state.jsonScope === "override" ? "Show all 39" : "Show only changes";
  }

  function describeRule(rule) {
    if (!rule) return "—";
    if (rule.mode === "omit") return "removed";
    if (rule.mode === "plain") return "kept as-is";
    if (rule.mode === "wrap") return `wrap  before=${JSON.stringify(rule.before || "")}  after=${JSON.stringify(rule.after || "")}`;
    return `${rule.mode}  ${JSON.stringify(rule.value || "")}`;
  }

  function makeChangeEntry(title, id, standardText, yoursText, action) {
    return element("article", {className: "change-entry"}, [
      element("header", {}, [
        element("h4", {text: title}),
        element("code", {className: "change-id", text: id}),
        element("button", {type: "button", className: "text-button", text: "Reset", dataset: action}),
      ]),
      element("dl", {}, [
        element("div", {className: "change-row"}, [
          element("dt", {text: "Standard"}),
          element("dd", {text: standardText}),
        ]),
        element("div", {className: "change-row is-yours"}, [
          element("dt", {text: "Yours"}),
          element("dd", {text: yoursText}),
        ]),
      ]),
    ]);
  }

  function renderChanges() {
    const list = $("#changes-list");
    const entries = [];
    for (const id of changedRuleIds()) {
      const [label] = ruleMeta(id);
      entries.push(makeChangeEntry(
        label,
        id,
        describeRule(state.standard.rules[id]),
        describeRule(state.template.rules[id]),
        {action: "reset-rule-id", ruleId: id},
      ));
    }
    if (!same(state.template.inlineOrder, state.standard.inlineOrder)) {
      entries.push(makeChangeEntry(
        "Order of text formatting",
        "inlineOrder",
        (state.standard.inlineOrder || []).join(" → "),
        (state.template.inlineOrder || []).join(" → "),
        {action: "reset-inline-order"},
      ));
    }
    if (!entries.length) {
      list.replaceChildren(element("div", {className: "changes-empty"}, [
        element("h4", {text: "Nothing changed yet"}),
        element("p", {text: "Every element still exports the standard Markdown way. Pick an element on the left to change one."}),
      ]));
      return;
    }
    list.replaceChildren(...entries);
  }

  function switchOutputTab(name) {
    state.outputTab = name;
    const tabs = $$("[data-output]");
    const selectedTab = tabs.find((tab) => tab.dataset.output === name);
    setRovingTabSelection(tabs, selectedTab);
    for (const [tab, panel] of [["markdown", "#output-markdown"], ["json", "#output-json"], ["changes", "#output-changes"]]) {
      $(panel).classList.toggle("is-hidden", tab !== name);
    }
    if (name === "json") renderJson();
    if (name === "changes") renderChanges();
  }

  /* --- Palette ---------------------------------------------------------- */

  function renderPalette(query = "") {
    const needle = query.trim().toLocaleLowerCase();
    const results = $("#palette-results");
    const matches = [];
    for (const group of RULE_GROUPS) {
      for (const id of group.rules) {
        const [label, , description] = ruleMeta(id);
        const haystack = `${label} ${description} ${id} ${ruleSyntaxSummary(id)}`.toLocaleLowerCase();
        if (!needle || haystack.includes(needle)) matches.push({id, group: group.name, label});
      }
    }
    state.paletteMatches = matches;
    if (state.paletteIndex >= matches.length) state.paletteIndex = Math.max(0, matches.length - 1);

    const nodes = [];
    let lastGroup = null;
    matches.forEach((match, index) => {
      if (match.group !== lastGroup) {
        nodes.push(element("p", {className: "palette-group", text: match.group}));
        lastGroup = match.group;
      }
      nodes.push(element("button", {
        type: "button",
        className: `palette-item${index === state.paletteIndex ? " is-active" : ""}`,
        dataset: {ruleId: match.id},
        attrs: {role: "option", "aria-selected": index === state.paletteIndex ? "true" : "false"},
      }, [
        element("span", {}, [
          element("span", {text: match.label}),
          element("span", {className: "palette-syntax", text: ruleSyntaxSummary(match.id)}),
        ]),
        element("code", {className: "palette-id", text: match.id}),
      ]));
    });
    if (!matches.length) nodes.push(element("p", {className: "empty-search", text: "No elements match."}));
    results.replaceChildren(...nodes);
  }

  function openPalette() {
    state.paletteIndex = 0;
    $("#palette-input").value = "";
    renderPalette("");
    $("#palette-dialog").showModal();
    $("#palette-input").focus();
  }

  function selectRule(id, {fromPalette = false} = {}) {
    state.selected = id;
    renderElementList($("#element-search").value);
    renderRuleEditor();
    renderSampleNote();
    if (fromPalette) $("#palette-dialog").close();
    switchMobilePanel("rule");
    $("#rule-panel").scrollTop = 0;
    if (window.matchMedia?.("(max-width: 980px)").matches) {
      window.requestAnimationFrame(() => $("#rule-editor").focus());
    }
  }

  /* --- Save and artifacts ----------------------------------------------- */

  async function writeClipboard(text) {
    try {
      await navigator.clipboard.writeText(text);
    } catch (_error) {
      const fallback = element("textarea", {value: text, attrs: {"aria-hidden": "true"}});
      fallback.style.position = "fixed";
      fallback.style.opacity = "0";
      document.body.append(fallback);
      fallback.select();
      if (!document.execCommand("copy")) throw new Error("Clipboard access is unavailable.");
      fallback.remove();
    }
  }

  function slugify(value) {
    const slug = String(value || "")
      .normalize("NFKD").toLocaleLowerCase()
      .replace(/[^a-z0-9_-]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 64);
    return /^[a-z0-9]/.test(slug) ? slug : "notes-template";
  }

  function validSlug(value) {
    return /^[a-z0-9][a-z0-9_-]{0,63}$/.test(value);
  }

  function suggestedTemplateSlug() {
    return safeTemplateSlug(state.initialName, state.template.name);
  }

  function safeTemplateSlug(initialName, templateName) {
    const candidate = initialName || slugify(templateName);
    return candidate === RESERVED_TEMPLATE_SLUG ? CUSTOM_TEMPLATE_SLUG : candidate;
  }

  function resetReplaceState() {
    state.pendingReplaceSlug = null;
    const button = $("#save-template-button");
    if (button) {
      button.textContent = "Save template";
      button.classList.remove("is-replace");
    }
  }

  function heredocDelimiter(text) {
    let delimiter = "NOTESCTL_TEMPLATE_JSON";
    let suffix = 2;
    while (text.split("\n").includes(delimiter)) delimiter = `NOTESCTL_TEMPLATE_JSON_${suffix++}`;
    return delimiter;
  }

  function artifactText(kind = state.artifact) {
    const slug = $("#template-slug").value.trim() || suggestedTemplateSlug();
    const json = JSON.stringify(state.template, null, 2);
    if (kind === "export") {
      return `notesctl export --note <NOTE_ID> --template ${slug} --output export.md`;
    }
    if (kind === "agent") {
      const delimiter = heredocDelimiter(json).replace("JSON", "AGENT");
      return [
        `Save this exact NotesCTL Markdown template with the slug \`${slug}\`.`,
        `Validate it first, then run \`notesctl template save ${slug} --file -\`. Do not rewrite its JSON.`,
        "",
        delimiter,
        json,
        delimiter,
      ].join("\n");
    }
    const delimiter = heredocDelimiter(json);
    return `notesctl template save ${slug} --file - <<'${delimiter}'\n${json}\n${delimiter}`;
  }

  function updateArtifacts() {
    const output = $("#artifact-output");
    if (!output || !state.template) return;
    output.value = artifactText();
    $("#artifact-label").textContent = `${state.artifact === "command" ? "save command" : state.artifact === "agent" ? "agent prompt" : "export command"}`;
  }

  async function openFinish() {
    const finish = $("#finish-validation");
    finish.classList.remove("is-valid", "is-error");
    finish.textContent = "Checking the template…";
    resetReplaceState();
    const slug = suggestedTemplateSlug();
    $("#template-slug").value = slug;
    updateArtifacts();
    $("#finish-dialog").showModal();
    try {
      await api("/api/validate", {method: "POST", body: {template: state.template}});
      finish.classList.add("is-valid");
      finish.textContent = "Valid template. Ready to save.";
    } catch (error) {
      finish.classList.add("is-error");
      finish.textContent = error.message || "Template validation failed.";
    }
  }

  async function saveTemplate() {
    const slug = $("#template-slug").value.trim();
    const help = $("#slug-help");
    if (!validSlug(slug)) {
      help.textContent = "Use 1–64 lowercase letters, numbers, hyphens, or underscores; start with a letter or number.";
      $("#template-slug").focus();
      return;
    }
    const replacing = state.pendingReplaceSlug === slug;
    help.textContent = replacing
      ? `Replacing ${slug} in the local NotesCTL template library…`
      : "Saving to the local NotesCTL template library…";
    try {
      const body = buildSaveRequest(state.template, replacing);
      const result = await api(`/api/templates/${encodeURIComponent(slug)}`, {method: "PUT", body});
      state.initialName = slug;
      if (!state.savedTemplates.includes(slug)) state.savedTemplates = [...state.savedTemplates, slug].sort();
      renderTemplatePicker();
      history.replaceState(null, "", `${location.pathname}?${new URLSearchParams({template: slug})}`);
      resetReplaceState();
      setDirty(false);
      help.textContent = `${result.status === "updated" ? "Updated" : "Saved"} ${slug}.`;
      showToast(`Template ${result.status}.`);
      updateArtifacts();
    } catch (error) {
      if (!replacing && error?.payload?.code === "template_exists") {
        state.pendingReplaceSlug = slug;
        const button = $("#save-template-button");
        button.textContent = "Replace existing template";
        button.classList.add("is-replace");
        help.textContent = `${slug} already exists and was left unchanged. Click “Replace existing template” to overwrite it.`;
        button.focus();
      } else {
        help.textContent = error.message || "Could not save the template.";
      }
    }
  }

  function buildSaveRequest(template, replacing) {
    const body = {template};
    if (replacing) body.force = true;
    return body;
  }

  async function applyJson() {
    const errors = $("#json-errors");
    errors.textContent = "";
    const text = $("#json-source").value;
    let parsed;
    try {
      parsed = JSON.parse(text);
    } catch (error) {
      errors.textContent = `Invalid JSON: ${error.message}`;
      return;
    }
    try {
      const result = await api("/api/validate", {method: "POST", body: {template: parsed}});
      state.template = result.template;
      state.jsonText = text;
      $("#template-name").value = state.template.name || "Untitled Template";
      setDirty(true);
      renderElementList();
      renderRuleEditor();
      renderSampleNote();
      scheduleRender(true);
      showToast("JSON applied.");
    } catch (error) {
      const details = error?.payload?.errors;
      errors.textContent = Array.isArray(details)
        ? details.map((item) => `${item.path}: ${item.message}`).join("\n")
        : error.message;
    }
  }

  function downloadJson() {
    const text = $("#json-source").value;
    const blob = new Blob([text], {type: "application/json"});
    const url = URL.createObjectURL(blob);
    const anchor = element("a", {href: url, download: `${slugify(state.template.name)}.json`});
    document.body.append(anchor);
    anchor.click();
    anchor.remove();
    setTimeout(() => URL.revokeObjectURL(url), 0);
  }

  function resetRule(id = state.selected) {
    state.template.rules[id] = clone(state.standard.rules[id]);
    if (id === "attachment.url.image") {
      state.template.options = {
        ...state.template.options,
        ...richLinkImageOptionState(state.standard.options),
      };
    }
    changed();
    renderRuleEditor();
  }

  function resetInlineOrder() {
    state.template.inlineOrder = clone(state.standard.inlineOrder);
    changed();
    renderRuleEditor();
  }

  function resetTemplate() {
    const name = state.template.name || "Untitled Template";
    state.template = clone(state.standard);
    state.template.name = name;
    state.selected = "block.title";
    changed();
    renderRuleEditor();
    renderSampleNote();
    showToast("Standard template restored.");
  }

  function mobileTabIndexAfterKey(index, key, count) {
    if (!count) return index;
    if (key === "Home") return 0;
    if (key === "End") return count - 1;
    if (key === "ArrowRight") return (index + 1) % count;
    if (key === "ArrowLeft") return (index - 1 + count) % count;
    return index;
  }

  function setRovingTabSelection(tabs, selectedTab) {
    tabs.forEach((tab) => {
      const selected = tab === selectedTab;
      tab.setAttribute("aria-selected", String(selected));
      tab.tabIndex = selected ? 0 : -1;
    });
  }

  function moveRovingTab(event, tabs, activate) {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return false;
    const currentTab = event.target.closest?.('[role="tab"]') || event.target;
    const current = tabs.indexOf(currentTab);
    if (current < 0) return false;
    event.preventDefault();
    const next = tabs[mobileTabIndexAfterKey(current, event.key, tabs.length)];
    activate(next);
    next.focus();
    return true;
  }

  function syncWorkspacePanelSemantics(isMobile, panels = $$(".workspace > .panel")) {
    const desktopLabels = {
      elements: "Notes elements",
      rule: "Selected element",
      preview: "Preview",
    };
    panels.forEach((panel) => {
      const name = panel.dataset.panelName;
      panel.setAttribute("role", isMobile ? "tabpanel" : "region");
      if (isMobile) {
        panel.removeAttribute("aria-label");
        panel.setAttribute("aria-labelledby", `mobile-tab-${name}`);
      } else {
        panel.removeAttribute("aria-labelledby");
        panel.setAttribute("aria-label", desktopLabels[name]);
      }
    });
  }

  function switchMobilePanel(name) {
    const tabs = $$(".mobile-tab");
    const selectedTab = tabs.find((button) => button.dataset.panel === name);
    setRovingTabSelection(tabs, selectedTab);
    tabs.forEach((button) => button.classList.toggle("is-active", button === selectedTab));
    $$(".workspace > .panel").forEach((panel) => panel.classList.toggle("is-mobile-active", panel.dataset.panelName === name));
  }

  function switchArtifactTab(name) {
    state.artifact = name;
    const tabs = $$("[data-artifact]");
    const selectedTab = tabs.find((tab) => tab.dataset.artifact === name);
    setRovingTabSelection(tabs, selectedTab);
    $("#artifact-panel").setAttribute("aria-labelledby", selectedTab.id);
    updateArtifacts();
  }

  function showChanges() {
    switchOutputTab("changes");
    if (window.matchMedia?.("(max-width: 980px)").matches) switchMobilePanel("preview");
  }

  function bindEvents() {
    if (state.eventsBound) return;
    state.eventsBound = true;
    syncVisualViewportHeight();
    const mobileEditor = window.matchMedia?.("(max-width: 980px)");
    const syncPanelSemantics = () => syncWorkspacePanelSemantics(Boolean(mobileEditor?.matches));
    syncPanelSemantics();
    if (mobileEditor?.addEventListener) mobileEditor.addEventListener("change", syncPanelSemantics);
    else mobileEditor?.addListener?.(syncPanelSemantics);
    window.addEventListener("resize", syncVisualViewportHeight);
    window.visualViewport?.addEventListener("resize", syncVisualViewportHeight);
    window.visualViewport?.addEventListener("scroll", syncVisualViewportHeight);

    $("#element-groups").addEventListener("click", (event) => {
      const button = event.target.closest("[data-rule-id]");
      if (!button) return;
      selectRule(button.dataset.ruleId);
    });

    $("#sample-note").addEventListener("click", (event) => {
      const node = event.target.closest("[data-rule-id]");
      if (!node) return;
      event.stopPropagation();
      selectRule(node.dataset.ruleId);
    });

    $("#element-search").addEventListener("input", (event) => renderElementList(event.target.value));

    $$(".chip").forEach((chip) => chip.addEventListener("click", () => {
      state.filter = chip.dataset.filter;
      renderElementList($("#element-search").value);
    }));

    $("#rule-editor").addEventListener("input", updateRuleFromEditor);
    $("#rule-editor").addEventListener("change", updateRuleFromEditor);
    $("#rule-editor").addEventListener("focusin", (event) => {
      if (["before", "after", "value"].includes(event.target.name)) {
        state.lastSyntaxField = event.target.name;
      }
    });

    $("#rule-editor").addEventListener("click", (event) => {
      if (!state.template) return;
      const mode = event.target.closest("[data-mode]");
      if (mode) {
        setRuleMode(mode.dataset.mode);
        return;
      }
      const move = event.target.closest("[data-order-move]");
      if (move) {
        moveInlineOrder(move.dataset.orderName, move.dataset.orderMove);
        return;
      }
      const chip = event.target.closest("[data-placeholder]");
      if (chip) {
        const fieldName = preferredSyntaxField(state.template.rules[state.selected], state.lastSyntaxField);
        const field = fieldName ? $(`[name='${fieldName}']`, $("#rule-editor")) : null;
        if (!field) return;
        const token = `{{${chip.dataset.placeholder}}}`;
        const start = field.selectionStart ?? field.value.length;
        const end = field.selectionEnd ?? start;
        field.setRangeText(token, start, end, "end");
        field.dispatchEvent(new Event("input", {bubbles: true}));
        field.focus();
      }
    });

    $("#changes-list").addEventListener("click", (event) => {
      const reset = event.target.closest("[data-action='reset-rule-id']");
      if (reset) {
        resetRule(reset.dataset.ruleId);
        renderChanges();
      }
    });

    $("#palette-input").addEventListener("input", (event) => {
      state.paletteIndex = 0;
      renderPalette(event.target.value);
    });
    $("#palette-input").addEventListener("keydown", (event) => {
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        const delta = event.key === "ArrowDown" ? 1 : -1;
        const count = state.paletteMatches.length;
        if (!count) return;
        state.paletteIndex = (state.paletteIndex + delta + count) % count;
        renderPalette(event.target.value);
        $(".palette-item.is-active")?.scrollIntoView({block: "nearest"});
      } else if (event.key === "Enter") {
        event.preventDefault();
        const match = state.paletteMatches[state.paletteIndex];
        if (match) selectRule(match.id, {fromPalette: true});
      }
    });
    $("#palette-results").addEventListener("click", (event) => {
      const item = event.target.closest("[data-rule-id]");
      if (item) selectRule(item.dataset.ruleId, {fromPalette: true});
    });

    $("#template-name").addEventListener("input", (event) => {
      if (!state.template) return;
      state.template.name = event.target.value;
      changed();
    });

    $("#template-slug").addEventListener("input", () => {
      resetReplaceState();
      $("#slug-help").textContent = validSlug($("#template-slug").value.trim())
        ? "Ready to save."
        : "Lowercase letters, numbers, hyphens, and underscores.";
      updateArtifacts();
    });

    $$(".mobile-tab").forEach((button) => button.addEventListener("click", () => {
      if (!state.template) return;
      switchMobilePanel(button.dataset.panel);
    }));
    $(".mobile-tabs").addEventListener("keydown", (event) => {
      if (!state.template) return;
      moveRovingTab(event, $$(".mobile-tab"), (next) => switchMobilePanel(next.dataset.panel));
    });

    $("#skip-selected-element").addEventListener("click", (event) => {
      if (!state.template || !mobileEditor?.matches) return;
      event.preventDefault();
      switchMobilePanel("rule");
      history.replaceState(null, "", `${location.pathname}${location.search}#rule-editor`);
      window.requestAnimationFrame(() => {
        $("#rule-editor").focus();
        $("#rule-editor").scrollIntoView({block: "start"});
      });
    });

    $$("[data-output]").forEach((tab) => tab.addEventListener("click", () => {
      if (!state.template) return;
      switchOutputTab(tab.dataset.output);
    }));
    $(".output-tabs").addEventListener("keydown", (event) => {
      if (!state.template) return;
      moveRovingTab(event, $$("[data-output]"), (next) => switchOutputTab(next.dataset.output));
    });

    $$("[data-artifact]").forEach((button) => button.addEventListener("click", () => {
      switchArtifactTab(button.dataset.artifact);
    }));
    $(".artifact-tabs").addEventListener("keydown", (event) => {
      moveRovingTab(event, $$("[data-artifact]"), (next) => switchArtifactTab(next.dataset.artifact));
    });

    $("#template-select").addEventListener("change", (event) => openTemplate(event.target.value));

    $("#json-file").addEventListener("change", async (event) => {
      const file = event.target.files?.[0];
      if (!file) return;
      if (file.size > 256 * 1024) {
        $("#json-errors").textContent = "That file exceeds the 256 KiB template limit.";
        return;
      }
      $("#json-source").value = await file.text();
    });

    document.addEventListener("keydown", (event) => {
      const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(event.target.tagName);
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        if ($("#element-search").disabled) return;
        event.preventDefault();
        openPalette();
        return;
      }
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "s") {
        if ($("#element-search").disabled) return;
        event.preventDefault();
        openFinish();
        return;
      }
      if ((event.metaKey || event.ctrlKey) && ["1", "2", "3"].includes(event.key)) {
        if (!state.template) return;
        event.preventDefault();
        switchOutputTab(["markdown", "json", "changes"][Number(event.key) - 1]);
        return;
      }
      if (event.key === "/" && !typing) {
        if ($("#element-search").disabled) return;
        event.preventDefault();
        $("#element-search").focus();
      }
    });

    document.addEventListener("click", async (event) => {
      const action = event.target.closest("[data-action]")?.dataset.action;
      if (!action) return;
      if (action === "retry-bootstrap") await bootstrapEditor();
      else if (!state.template) return;
      else if (action === "open-palette") openPalette();
      else if (action === "close-palette") $("#palette-dialog").close();
      else if (action === "open-help") $("#help-dialog").showModal();
      else if (action === "open-finish") await openFinish();
      else if (action === "show-changes") showChanges();
      else if (action === "reset-template") $("#reset-dialog").showModal();
      else if (action === "confirm-reset-template") {
        resetTemplate();
        $("#reset-dialog").close();
      } else if (action === "reset-rule") resetRule();
      else if (action === "reset-inline-order") {
        resetInlineOrder();
        renderChanges();
      } else if (action === "copy-rule-json") {
        await writeClipboard(JSON.stringify(state.template.rules[state.selected], null, 2));
        showToast("Rule JSON copied.");
      } else if (action === "toggle-note") {
        state.noteCollapsed = !state.noteCollapsed;
        $(".note-pane").classList.toggle("is-collapsed", state.noteCollapsed);
        event.target.textContent = state.noteCollapsed ? "Show" : "Hide";
      } else if (action === "toggle-json-scope") {
        state.jsonScope = state.jsonScope === "override" ? "full" : "override";
        renderJson();
      } else if (action === "copy-output") {
        const text = state.outputTab === "json" ? $("#json-source").value : state.lastProof;
        await writeClipboard(text);
        showToast("Copied.");
      } else if (action === "choose-json") $("#json-file").click();
      else if (action === "download-json") downloadJson();
      else if (action === "apply-json") await applyJson();
      else if (action === "save-template") await saveTemplate();
      else if (action === "copy-artifact") {
        await writeClipboard($("#artifact-output").value);
        showToast("Copied.");
      } else if (action === "shutdown") {
        try {
          await clearTokenAfterSuccessfulShutdown(
            () => api("/api/shutdown", {method: "POST"}),
            location,
            window,
          );
        } catch (error) {
          // The always-on service is owned by the preference, not by this page.
          showToast(error.message || "The editor server could not be closed.");
          return;
        }
        state.token = "";
        setStatus("Editor server closed", "ok");
        showToast("The local editor server is closed.");
      }
    });

    window.addEventListener("beforeunload", (event) => {
      if (!hasUnsavedWork()) return;
      event.preventDefault();
      event.returnValue = "";
    });
  }

  async function initialize() {
    readToken();
    bindEvents();
    await bootstrapEditor();
  }

  if (typeof module === "object" && module.exports) {
    module.exports = {
      bootstrapEditor,
      bootstrapPath,
      buildSaveRequest,
      clearStoredToken,
      clearTokenAfterSuccessfulShutdown,
      clearTokenForLocation,
      compactChangedCount,
      deepMergeTemplate,
      isLoopbackHostname,
      isTransientBootstrapError,
      localRulePreview,
      mobileTabIndexAfterKey,
      moveRovingTab,
      isRuleCustomized,
      openTemplate,
      preferredSyntaxField,
      readTokenFromLocation,
      renderJson,
      richLinkImageOptionState,
      safeTemplateSlug,
      setEditorState,
      setRovingTabSelection,
      syncWorkspacePanelSemantics,
      syntaxFieldNames,
      tokenStorageForLocation,
      updateRichLinkImageOptions,
      visualViewportGeometry,
    };
  } else {
    initialize();
  }
})();
