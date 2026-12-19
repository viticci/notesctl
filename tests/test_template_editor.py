import http.client
import json
import re
import socket
import shutil
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from notesctl import template_editor
from notesctl.template_editor import STATIC_FILES, TOKEN_HEADER, create_editor_server
from notesctl.template_schema import RULE_IDS
from notesctl.template_store import TemplateStore


_UNSET = object()


def template(description=None):
    value = {
        "schemaVersion": 1,
        "extends": "standard-markdown",
        "rules": {
            "inline.highlight.blue": {
                "mode": "wrap",
                "before": "[info_box]",
                "after": "[/info_box]",
            }
        },
    }
    if description is not None:
        value["description"] = description
    return value


@pytest.fixture
def editor_server(tmp_path):
    server = create_editor_server(
        store=TemplateStore(tmp_path / "templates"),
        token="test-secret-token",
        idle_timeout=0,
    )
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def request(server, method, path, *, payload=_UNSET, token=True, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=2)
    request_headers = dict(headers or {})
    if token:
        request_headers[TOKEN_HEADER] = server.editor_token
    body = None
    if payload is not _UNSET:
        body = json.dumps(payload).encode()
        request_headers["Content-Type"] = "application/json"
    conn.request(method, path, body=body, headers=request_headers)
    response = conn.getresponse()
    data = response.read()
    result = (response.status, dict(response.getheaders()), data)
    conn.close()
    return result


def decode(data):
    return json.loads(data.decode())


def javascript_function_body(source, name):
    match = re.search(rf"(?:async\s+)?function\s+{re.escape(name)}\s*\(", source)
    assert match, f"missing JavaScript function: {name}"
    opening = source.index("{", match.end())
    depth = 1
    for index in range(opening + 1, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[opening + 1 : index]
    raise AssertionError(f"unterminated JavaScript function: {name}")


def test_server_binds_loopback_and_token_stays_in_fragment(editor_server):
    assert editor_server.server_address[0] == "127.0.0.1"
    assert "#token=test-secret-token" in editor_server.editor_url
    assert "test-secret-token" not in editor_server.editor_url.split("#", 1)[0]


def test_server_startup_never_depends_on_reverse_dns(tmp_path, monkeypatch):
    def fail_reverse_lookup(_host):
        raise AssertionError("the loopback editor must not perform reverse DNS")

    monkeypatch.setattr(socket, "getfqdn", fail_reverse_lookup)
    server = create_editor_server(
        store=TemplateStore(tmp_path / "templates"),
        token="dns-free-token",
        idle_timeout=0,
    )
    try:
        assert server.server_name == "127.0.0.1"
        assert server.server_port > 0
    finally:
        server.server_close()


def test_static_index_has_security_headers_and_no_cors(editor_server):
    status, headers, body = request(editor_server, "GET", "/", token=False)
    assert status == 200
    assert b"<!doctype html" in body.lower()
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Referrer-Policy"] == "no-referrer"
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert "Access-Control-Allow-Origin" not in headers


def test_editor_bounds_unauthenticated_workers_and_rejects_saturation(
    tmp_path,
    monkeypatch,
):
    release = threading.Event()
    all_started = threading.Event()
    started = 0
    started_lock = threading.Lock()
    original = template_editor.TemplateEditorHandler._serve_static

    def blocking_static(handler):
        nonlocal started
        with started_lock:
            started += 1
            if started == 2:
                all_started.set()
        assert release.wait(timeout=2)
        original(handler)

    monkeypatch.setattr(
        template_editor.TemplateEditorHandler,
        "_serve_static",
        blocking_static,
    )
    server = create_editor_server(
        store=TemplateStore(tmp_path / "templates"),
        token="test-secret-token",
        idle_timeout=0,
        max_workers=2,
    )
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    results = []

    def static_request():
        results.append(request(server, "GET", "/", token=False)[0])

    workers = [threading.Thread(target=static_request) for _ in range(2)]
    for worker in workers:
        worker.start()
    try:
        assert all_started.wait(timeout=1)
        status, _, body = request(server, "GET", "/", token=False)
        assert status == 503
        assert decode(body)["code"] == "server_busy"
        assert started == 2
    finally:
        release.set()
        for worker in workers:
            worker.join(timeout=2)
        server.shutdown()
        server.server_close()
    assert results == [200, 200]


def test_editor_expires_unauthenticated_incomplete_headers(tmp_path):
    server = create_editor_server(
        store=TemplateStore(tmp_path / "templates"),
        token="test-secret-token",
        idle_timeout=0,
        max_workers=1,
        request_io_deadline=0.1,
    )
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    slow = socket.create_connection(("127.0.0.1", server.server_port), timeout=1)
    try:
        slow.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1")
        time.sleep(0.2)
        assert request(server, "GET", "/health", token=False)[0] == 200
    finally:
        slow.close()
        server.shutdown()
        server.server_close()


def test_editor_expires_incomplete_authenticated_body(tmp_path):
    server = create_editor_server(
        store=TemplateStore(tmp_path / "templates"),
        token="test-secret-token",
        idle_timeout=0,
        max_workers=1,
        request_io_deadline=0.1,
    )
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    slow = socket.create_connection(("127.0.0.1", server.server_port), timeout=1)
    headers = (
        "POST /api/validate HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{server.server_port}\r\n"
        f"{TOKEN_HEADER}: test-secret-token\r\n"
        "Content-Type: application/json\r\n"
        "Content-Length: 100\r\n\r\n"
    ).encode("ascii")
    try:
        slow.sendall(headers + b"{")
        time.sleep(0.2)
        assert request(server, "GET", "/health", token=False)[0] == 200
    finally:
        slow.close()
        server.shutdown()
        server.server_close()


def test_editor_assets_are_complete_local_and_cover_every_rule():
    asset_dir = Path(__file__).parents[1] / "notesctl" / "template_editor_assets"
    mapped_files = {filename for filename, _content_type in STATIC_FILES.values()}
    assert mapped_files == {"index.html", "style.css", "app.js"}
    for filename in mapped_files:
        assert (asset_dir / filename).is_file()

    html = (asset_dir / "index.html").read_text(encoding="utf-8")
    script = (asset_dir / "app.js").read_text(encoding="utf-8")
    stylesheet = (asset_dir / "style.css").read_text(encoding="utf-8")

    assert '<script src="app.js" defer></script>' in html
    assert '<link rel="stylesheet" href="style.css">' in html
    assert "viewport-fit=cover" in html

    # The Content Security Policy allows neither inline script/style nor any
    # remote origin, so the shipped assets must not need them.
    assert "innerHTML" not in script
    assert "eval(" not in script
    assert "<style" not in html
    assert 'style="' not in html
    # No remote origin may be fetched. An inline SVG namespace is an
    # identifier, not a request, so only real resource references are checked.
    for reference in re.findall(r'(?:src|href)="([^"]*)"', html):
        assert reference.startswith(("style.css", "app.js", "data:", "#")), reference
    assert "url(" not in stylesheet
    assert "@import" not in stylesheet

    # Controls stay disabled until the template actually loads.
    disabled = html.count("data-requires-workbench disabled")
    assert disabled >= 14
    assert html.count("data-requires-workbench") == disabled
    mobile_tabs = re.findall(r'<button[^>]*class="mobile-tab[^"]*"[^>]*>', html)
    assert len(mobile_tabs) == 3
    assert all("data-requires-workbench disabled" in tab for tab in mobile_tabs)
    assert "setWorkbenchControlsEnabled(true)" in script
    assert "$$('[data-requires-workbench]')" in script

    assert 'pattern="[a-z0-9][a-z0-9_\\-]*"' in html
    assert 'id="save-template-button"' in html

    # Token lifecycle, reconnection, and the guarded replace flow.
    assert "historyLike.replaceState" in script
    assert "BOOTSTRAP_RETRY_DELAYS = [0, 250, 750, 1500]" in script
    assert 'dataset: {action: "retry-bootstrap"}' in script
    assert 'action === "retry-bootstrap"' in script
    assert "pendingReplaceSlug" in script
    assert "if (replacing) body.force = true" in script
    assert "already exists and was left unchanged" in script
    assert 'CUSTOM_TEMPLATE_SLUG = "custom-markdown"' in script
    assert 'window.addEventListener("beforeunload"' in script
    assert "if (!hasUnsavedWork()) return" in script

    # iPad: the software keyboard shrinks the app instead of breaking it.
    assert "syncVisualViewportHeight" in script
    assert 'window.visualViewport?.addEventListener("resize"' in script
    assert 'window.visualViewport?.addEventListener("scroll"' in script
    assert 'active.scrollIntoView({block: "nearest", inline: "nearest"})' in script

    # Placeholder insertion and the rich-link image contract.
    assert "syntaxFieldNames" in script and "lastSyntaxField" in script
    assert 'substitute(rule.before || "", context)' in script
    assert '"attachment.url.image"' in script
    assert "Image URL rich link" in script
    assert "Convert image URL rich links to Markdown images" in script
    assert "Use the immediately following all-italic paragraph as image alt text" in script
    assert "consumes the original paragraph" in script
    assert "Alt text is not a visible caption" in script
    assert 'name: "richLinkImages"' in script
    assert 'name: "richLinkImageCaption"' in script
    assert 'next.richLinkImageCaption = "none"' in script
    assert 'if (checked) next.richLinkImages = true' in script

    assert 'id="reset-dialog"' in html
    assert 'data-action="confirm-reset-template"' in html
    assert '$("#reset-dialog").showModal()' in script
    assert "resetTemplate();" in script and '$("#reset-dialog").close()' in script

    assert all(f'"{rule_id}"' in script for rule_id in RULE_IDS)


def _run_editor_token_test(script):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is unavailable")
    app = Path(__file__).parents[1] / "notesctl" / "template_editor_assets" / "app.js"
    result = subprocess.run(
        [node, "-e", script, str(app)],
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.fail("The token helper test failed", pytrace=False)
    if result.stdout or result.stderr:
        pytest.fail("The token helper test wrote unexpected output", pytrace=False)


def test_tab_helpers_and_responsive_panel_semantics_are_complete():
    _run_editor_token_test(
        r"""
const editor = require(process.argv[1]);
const assert = require("node:assert/strict");
const makeTab = () => {
  const attributes = new Map();
  return {
    tabIndex: 0,
    focused: false,
    setAttribute: (name, value) => attributes.set(name, String(value)),
    getAttribute: (name) => attributes.get(name),
    closest() { return this; },
    focus() { this.focused = true; },
  };
};
const tabs = [makeTab(), makeTab(), makeTab()];
editor.setRovingTabSelection(tabs, tabs[1]);
assert.deepEqual(tabs.map((tab) => tab.tabIndex), [-1, 0, -1]);
assert.deepEqual(tabs.map((tab) => tab.getAttribute("aria-selected")), ["false", "true", "false"]);

let prevented = false;
let activated = null;
const moved = editor.moveRovingTab(
  {key: "End", target: tabs[1], preventDefault: () => { prevented = true; }},
  tabs,
  (tab) => { activated = tab; },
);
assert.equal(moved, true);
assert.equal(prevented, true);
assert.equal(activated, tabs[2]);
assert.equal(tabs[2].focused, true);
assert.equal(editor.moveRovingTab({key: "Enter", target: tabs[2]}, tabs, () => {}), false);

const makePanel = (name) => {
  const attributes = new Map();
  return {
    dataset: {panelName: name},
    setAttribute: (key, value) => attributes.set(key, String(value)),
    removeAttribute: (key) => attributes.delete(key),
    getAttribute: (key) => attributes.get(key),
  };
};
const panels = [makePanel("elements"), makePanel("rule"), makePanel("preview")];
editor.syncWorkspacePanelSemantics(true, panels);
assert.deepEqual(panels.map((panel) => panel.getAttribute("role")), ["tabpanel", "tabpanel", "tabpanel"]);
assert.deepEqual(
  panels.map((panel) => panel.getAttribute("aria-labelledby")),
  ["mobile-tab-elements", "mobile-tab-rule", "mobile-tab-preview"],
);
editor.syncWorkspacePanelSemantics(false, panels);
assert.deepEqual(panels.map((panel) => panel.getAttribute("role")), ["region", "region", "region"]);
assert.deepEqual(
  panels.map((panel) => panel.getAttribute("aria-label")),
  ["Notes elements", "Selected element", "Preview"],
);
"""
    )


def test_editor_selects_local_storage_only_for_secure_remote_origins():
    _run_editor_token_test(
        r"""
const editor = require(process.argv[1]);
const check = (condition, message) => { if (!condition) throw new Error(message); };
const localStorage = {};
const sessionStorage = {};
const stores = {localStorage, sessionStorage};

check(
  editor.tokenStorageForLocation(
    {protocol: "https:", hostname: "mac.example.ts.net"},
    stores,
  ) === localStorage,
  "secure remote origins must select persistent storage",
);
for (const location of [
  {protocol: "http:", hostname: "127.0.0.1"},
  {protocol: "https:", hostname: "localhost"},
  {protocol: "https:", hostname: "[::1]"},
  {protocol: "http:", hostname: "mac.example.ts.net"},
]) {
  check(
    editor.tokenStorageForLocation(location, stores) === sessionStorage,
    "loopback and insecure origins must select tab storage",
  );
}
"""
    )


def test_fresh_secure_fragment_replaces_stale_local_storage_and_recovers_in_a_fresh_tab():
    _run_editor_token_test(
        r"""
const editor = require(process.argv[1]);
const check = (condition, message) => { if (!condition) throw new Error(message); };
const memoryStorage = () => {
  const values = new Map();
  return {
    getItem: (key) => values.has(key) ? values.get(key) : null,
    setItem: (key, value) => values.set(key, String(value)),
    removeItem: (key) => values.delete(key),
  };
};
const key = ["notesctl", "editor", "token"].join(".");
const staleCapability = ["stale", "editor", "capability"].join("-");
const capability = ["fresh", "editor", "capability"].join("-");
const localStorage = memoryStorage();
localStorage.setItem(key, staleCapability);
const firstTab = {localStorage, sessionStorage: memoryStorage()};
const secureLocation = {
  protocol: "https:",
  hostname: "mac.example.ts.net",
  hash: `#token=${encodeURIComponent(capability)}`,
  pathname: "/",
  search: "",
};
const retainedHistoryCalls = [];
const retainedHistory = {replaceState: (...args) => retainedHistoryCalls.push(args)};
const received = editor.readTokenFromLocation(
  secureLocation,
  retainedHistory,
  editor.tokenStorageForLocation(secureLocation, firstTab),
  false,
);
check(received === capability, "the fragment capability was not accepted");
check(localStorage.getItem(key) === capability, "the fresh fragment was not persisted");
check(secureLocation.hash.length > 0, "the fragment was cleared before bootstrap");
check(retainedHistoryCalls.length === 0, "the fragment was cleared before bootstrap");

const freshTab = {localStorage, sessionStorage: memoryStorage()};
const bareLocation = {...secureLocation, hash: ""};
const recovered = editor.readTokenFromLocation(
  bareLocation,
  retainedHistory,
  editor.tokenStorageForLocation(bareLocation, freshTab),
  false,
);
check(recovered === capability, "a fresh secure tab did not recover its capability");
"""
    )


def test_bootstrap_clears_the_fragment_only_inside_successful_apply():
    app = Path(__file__).parents[1] / "notesctl" / "template_editor_assets" / "app.js"
    source = app.read_text(encoding="utf-8")
    clear_call = "clearLocationFragment(location, history);"

    assert source.count(clear_call) == 1
    assert clear_call in javascript_function_body(source, "applyBootstrap")
    assert clear_call not in javascript_function_body(source, "displayBootstrapError")
    bootstrap_body = javascript_function_body(source, "bootstrapEditor")
    assert clear_call not in bootstrap_body
    assert "displayBootstrapError(lastError)" in bootstrap_body


def test_loopback_editor_keeps_existing_same_tab_reload_behavior():
    _run_editor_token_test(
        r"""
const editor = require(process.argv[1]);
const check = (condition, message) => { if (!condition) throw new Error(message); };
const values = new Map();
const sessionStorage = {
  getItem: (key) => values.has(key) ? values.get(key) : null,
  setItem: (key, value) => values.set(key, String(value)),
  removeItem: (key) => values.delete(key),
};
const stores = {localStorage: {}, sessionStorage};
const capability = ["same", "tab", "capability"].join("-");
const tokenizedLocation = {
  protocol: "http:",
  hostname: "127.0.0.1",
  hash: `#token=${encodeURIComponent(capability)}`,
  pathname: "/",
  search: "?template=test",
};
const historyCalls = [];
const history = {replaceState: (...args) => historyCalls.push(args)};
const storage = editor.tokenStorageForLocation(tokenizedLocation, stores);
const first = editor.readTokenFromLocation(tokenizedLocation, history, storage, false);
check(first === capability, "the loopback fragment was not accepted");
check(historyCalls.length === 0, "the loopback fragment was cleared before bootstrap");

const reloadedLocation = {...tokenizedLocation, hash: ""};
const reload = editor.readTokenFromLocation(reloadedLocation, history, storage);
check(reload === capability, "same-tab reload did not recover its capability");
check(historyCalls.length === 0, "a bare reload changed browser history");
"""
    )


def test_editor_accepts_a_fragment_when_selected_storage_is_disabled():
    _run_editor_token_test(
        r"""
const editor = require(process.argv[1]);
const check = (condition, message) => { if (!condition) throw new Error(message); };
const capability = ["fresh", "fragment", "capability"].join("-");
const disabledStores = {
  get localStorage() { throw new Error("storage disabled"); },
  sessionStorage: null,
};
const location = {
  protocol: "https:",
  hostname: "mac.example.ts.net",
  hash: `#token=${encodeURIComponent(capability)}`,
  pathname: "/",
  search: "",
};
const storage = editor.tokenStorageForLocation(location, disabledStores);
const received = editor.readTokenFromLocation(
  location,
  {replaceState: () => {}},
  storage,
  false,
);
check(storage === null, "disabled storage must fail closed");
check(received === capability, "disabled storage rejected a fresh fragment");
"""
    )


def test_successful_shutdown_clears_only_the_selected_token_store():
    _run_editor_token_test(
        r"""
const editor = require(process.argv[1]);
const check = (condition, message) => { if (!condition) throw new Error(message); };
const key = ["notesctl", "editor", "token"].join(".");
const memoryStorage = () => {
  const values = new Map([[key, "stored-capability"]]);
  return {
    getItem: (name) => values.has(name) ? values.get(name) : null,
    removeItem: (name) => values.delete(name),
  };
};
void (async () => {
  const secureStores = {localStorage: memoryStorage(), sessionStorage: memoryStorage()};
  await editor.clearTokenAfterSuccessfulShutdown(
    async () => {},
    {protocol: "https:", hostname: "mac.example.ts.net"},
    secureStores,
  );
  check(secureStores.localStorage.getItem(key) === null, "secure shutdown retained local storage");
  check(secureStores.sessionStorage.getItem(key) !== null, "secure shutdown cleared tab storage");

  const loopbackStores = {localStorage: memoryStorage(), sessionStorage: memoryStorage()};
  await editor.clearTokenAfterSuccessfulShutdown(
    async () => {},
    {protocol: "http:", hostname: "127.0.0.1"},
    loopbackStores,
  );
  check(loopbackStores.localStorage.getItem(key) !== null, "loopback shutdown cleared local storage");
  check(loopbackStores.sessionStorage.getItem(key) === null, "loopback shutdown retained tab storage");
})().catch(() => { process.exitCode = 1; });
"""
    )

    app = Path(__file__).parents[1] / "notesctl" / "template_editor_assets" / "app.js"
    source = app.read_text(encoding="utf-8")
    shutdown_handler = source[
        source.index('} else if (action === "shutdown")') :
        source.index('window.addEventListener("beforeunload"')
    ]
    assert "clearTokenAfterSuccessfulShutdown" in shutdown_handler
    assert "clearTokenForLocation" not in shutdown_handler


def test_failed_bootstrap_and_managed_shutdown_retain_fragment_and_storage():
    _run_editor_token_test(
        r"""
const editor = require(process.argv[1]);
const check = (condition, message) => { if (!condition) throw new Error(message); };
const key = ["notesctl", "editor", "token"].join(".");
const capability = ["retained", "editor", "capability"].join("-");
const values = new Map();
const localStorage = {
  getItem: (name) => values.has(name) ? values.get(name) : null,
  setItem: (name, value) => values.set(name, String(value)),
  removeItem: (name) => values.delete(name),
};
const stores = {localStorage, sessionStorage: null};
const location = {
  protocol: "https:",
  hostname: "mac.example.ts.net",
  hash: `#token=${encodeURIComponent(capability)}`,
  pathname: "/",
  search: "",
};
const historyCalls = [];
const history = {replaceState: (...args) => historyCalls.push(args)};
const received = editor.readTokenFromLocation(location, history, localStorage, false);
check(received === capability, "failed bootstrap did not retain the in-memory capability");
check(location.hash.length > 0, "failed bootstrap cleared the fragment");
check(localStorage.getItem(key) === capability, "failed bootstrap cleared persistent storage");
check(historyCalls.length === 0, "failed bootstrap rewrote browser history");

void (async () => {
  let managedFailure = false;
  try {
    await editor.clearTokenAfterSuccessfulShutdown(
      async () => {
        const error = new Error("managed service");
        error.status = 409;
        throw error;
      },
      location,
      stores,
    );
  } catch (error) {
    managedFailure = error.status === 409;
  }
  check(managedFailure, "managed shutdown rejection was swallowed");
  check(location.hash.length > 0, "managed shutdown cleared the fragment");
  check(localStorage.getItem(key) === capability, "managed shutdown cleared persistent storage");
})().catch(() => { process.exitCode = 1; });
"""
    )


def test_editor_javascript_behavior_helpers_without_browser_dependencies():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is unavailable")
    app = Path(__file__).parents[1] / "notesctl" / "template_editor_assets" / "app.js"
    script = r"""
const assert = require("node:assert/strict");
const editor = require(process.argv[1]);

assert.equal(
  editor.localRulePreview("block.body", {
    mode: "wrap",
    before: "{{title}}: ",
    after: " ({{uuid}})",
  }),
  "Template Preview: A body paragraph (SAMPLE-NOTE-UUID)",
);
assert.equal(
  editor.localRulePreview("inline.highlight.blue", {
    mode: "wrap",
    before: "[info_box]",
    after: "[/info_box]",
  }),
  "[info_box]Important context[/info_box]",
);
assert.equal(
  editor.localRulePreview("attachment.url.image", {
    mode: "pattern",
    value: "![{{alt}}]({{url}})",
  }),
  "![Left: ChatGPT Work.](https://cdn.example.com/images/template-preview.png)",
);
assert.deepEqual(editor.syntaxFieldNames({mode: "wrap"}), ["before", "after"]);
assert.deepEqual(editor.syntaxFieldNames({mode: "pattern"}), ["value"]);
assert.deepEqual(editor.syntaxFieldNames({mode: "plain"}), []);
assert.equal(editor.preferredSyntaxField({mode: "wrap"}, "after"), "after");
assert.equal(editor.preferredSyntaxField({mode: "wrap"}, "value"), "before");
assert.equal(editor.preferredSyntaxField({mode: "omit"}, "value"), null);
assert.equal(editor.safeTemplateSlug(null, "standard-markdown"), "custom-markdown");
assert.equal(editor.safeTemplateSlug("standard-markdown", "Ignored"), "custom-markdown");
assert.equal(editor.safeTemplateSlug(null, "My Template"), "my-template");

const standard = {
  schemaVersion: 1,
  options: {
    titleFallback: true,
    richLinkImages: false,
    richLinkImageCaption: "none",
  },
  assets: {mode: "copy"},
  rules: {
    "attachment.url.image": {mode: "pattern", value: "![{{alt}}]({{url}})"},
  },
};
const incoming = {
  options: {
    richLinkImages: true,
    richLinkImageCaption: "followingItalicParagraph",
  },
};
const merged = editor.deepMergeTemplate(standard, incoming);
assert.deepEqual(merged.options, {
  titleFallback: true,
  richLinkImages: true,
  richLinkImageCaption: "followingItalicParagraph",
});
assert.deepEqual(standard.options, {
  titleFallback: true,
  richLinkImages: false,
  richLinkImageCaption: "none",
});

assert.deepEqual(editor.richLinkImageOptionState({}), {
  richLinkImages: false,
  richLinkImageCaption: "none",
});
assert.deepEqual(
  editor.updateRichLinkImageOptions(standard.options, "richLinkImageCaption", true),
  {
    titleFallback: true,
    richLinkImages: true,
    richLinkImageCaption: "followingItalicParagraph",
  },
);
assert.deepEqual(
  editor.updateRichLinkImageOptions(merged.options, "richLinkImages", false),
  {
    titleFallback: true,
    richLinkImages: false,
    richLinkImageCaption: "none",
  },
);
assert.equal(editor.isRuleCustomized(standard, standard, "attachment.url.image"), false);
assert.equal(editor.isRuleCustomized(merged, standard, "attachment.url.image"), true);
assert.equal(editor.isTransientBootstrapError(new TypeError("offline")), true);
assert.equal(editor.isTransientBootstrapError({status: 503}), true);
assert.equal(editor.isTransientBootstrapError({status: 401}), false);
assert.equal(editor.isTransientBootstrapError({status: 422}), false);
assert.deepEqual(
  editor.visualViewportGeometry({scale: 1, height: 299.6, offsetTop: 80.4}, 700),
  {height: 300, offsetTop: 80},
);
assert.deepEqual(editor.visualViewportGeometry(null, 568), {height: 568, offsetTop: 0});
assert.equal(editor.visualViewportGeometry({scale: 2, height: 150, offsetTop: 120}, 568), null);

const template = {schemaVersion: 1};
assert.deepEqual(editor.buildSaveRequest(template, false), {template});
assert.deepEqual(editor.buildSaveRequest(template, true), {template, force: true});
"""
    result = subprocess.run(
        [node, "-e", script, str(app)],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_api_requires_token_and_rejects_host_and_origin(editor_server):
    status, _, body = request(editor_server, "GET", "/api/templates", token=False)
    assert status == 401
    assert decode(body)["code"] == "unauthorized"

    status, _, body = request(
        editor_server,
        "GET",
        "/api/templates",
        headers={"Host": "attacker.test", TOKEN_HEADER: editor_server.editor_token},
        token=False,
    )
    assert status == 403
    assert decode(body)["code"] == "invalid_host"

    status, _, body = request(
        editor_server,
        "GET",
        "/api/templates",
        headers={"Origin": "https://attacker.test"},
    )
    assert status == 403
    assert decode(body)["code"] == "invalid_origin"


def test_a_non_ascii_token_is_refused_with_401(editor_server):
    status, _, body = request(
        editor_server,
        "GET",
        "/api/templates",
        headers={TOKEN_HEADER: "caf\u00e9"},
        token=False,
    )
    assert status == 401
    assert decode(body)["code"] == "unauthorized"


def test_rejected_requests_do_not_extend_idle_lifetime(editor_server):
    previous_activity = time.monotonic()
    editor_server.last_activity = previous_activity
    status, _, _ = request(editor_server, "GET", "/api/templates", token=False)
    assert status == 401
    assert editor_server.last_activity == previous_activity

    status, _, _ = request(editor_server, "GET", "/api/templates")
    assert status == 200
    assert editor_server.last_activity > previous_activity


def test_validate_save_list_get_delete_api(editor_server):
    status, _, body = request(editor_server, "POST", "/api/validate", payload={"template": template()})
    assert status == 200
    validated = decode(body)
    assert validated["valid"] is True
    assert validated["template"]["rules"]["inline.bold"]["mode"] == "wrap"

    status, _, body = request(editor_server, "PUT", "/api/templates/macstories", payload={"template": template()})
    assert status == 200
    assert decode(body)["status"] == "created"

    status, _, body = request(editor_server, "GET", "/api/templates")
    assert status == 200
    assert [item["name"] for item in decode(body)["templates"]] == ["macstories"]

    status, _, body = request(editor_server, "GET", "/api/templates/macstories")
    assert status == 200
    assert decode(body)["template"] == template()

    status, _, body = request(editor_server, "DELETE", "/api/templates/macstories")
    assert status == 200
    assert decode(body)["status"] == "deleted"


def test_put_collision_requires_explicit_boolean_force_and_preserves_existing(editor_server):
    first = template("first")
    second = template("second")
    status, _, _ = request(
        editor_server,
        "PUT",
        "/api/templates/collision",
        payload={"template": first},
    )
    assert status == 200

    status, _, body = request(
        editor_server,
        "PUT",
        "/api/templates/collision",
        payload={"template": second},
    )
    assert status == 409
    assert decode(body)["code"] == "template_exists"
    assert editor_server.template_store.load("collision") == first

    status, _, body = request(
        editor_server,
        "PUT",
        "/api/templates/collision",
        payload={"template": second, "force": "true"},
    )
    assert status == 400
    assert decode(body)["code"] == "invalid_request"
    assert editor_server.template_store.load("collision") == first

    unwrapped_force = {**second, "force": True}
    status, _, body = request(
        editor_server,
        "PUT",
        "/api/templates/collision",
        payload=unwrapped_force,
    )
    assert status == 422
    assert decode(body)["code"] == "invalid_template"
    assert editor_server.template_store.load("collision") == first

    status, _, body = request(
        editor_server,
        "PUT",
        "/api/templates/collision",
        payload={"template": second, "force": True},
    )
    assert status == 200
    assert decode(body)["status"] == "updated"
    assert editor_server.template_store.load("collision") == second


def test_editor_api_rejects_reserved_builtin_mutations(editor_server):
    status, _, body = request(
        editor_server,
        "PUT",
        "/api/templates/standard-markdown",
        payload={"template": template(), "force": True},
    )
    assert status == 400
    assert decode(body)["code"] == "reserved_template_name"

    status, _, body = request(editor_server, "DELETE", "/api/templates/standard-markdown")
    assert status == 400
    assert decode(body)["code"] == "reserved_template_name"


@pytest.mark.parametrize("endpoint", ["/api/validate", "/api/render"])
def test_validation_errors_are_structured(editor_server, endpoint):
    bad = {"schemaVersion": 1, "rules": {"bad.rule": {"mode": "plain"}}}
    status, _, body = request(editor_server, "POST", endpoint, payload=bad)
    assert status == 422
    payload = decode(body)
    assert payload["code"] == "invalid_template"
    assert payload["errors"] == [{"path": "$.rules.bad.rule", "message": "unknown rule id"}]


def test_valid_json_null_gets_a_validation_response_instead_of_hanging(editor_server):
    status, _, body = request(editor_server, "POST", "/api/validate", payload=None)
    assert status == 422
    assert decode(body)["errors"] == [{"path": "$", "message": "must be a JSON object"}]

    status, _, body = request(editor_server, "PUT", "/api/templates/null-template", payload=None)
    assert status == 422
    assert decode(body)["code"] == "invalid_template"


def test_payload_cap_is_checked_before_body_read(editor_server):
    status, _, body = request(
        editor_server,
        "POST",
        "/api/validate",
        headers={"Content-Type": "application/json", "Content-Length": str(300_000)},
    )
    assert status == 413
    assert decode(body)["code"] == "payload_too_large"


def test_deep_json_body_returns_a_bounded_client_error(editor_server):
    body = ("[" * 10_000 + "null" + "]" * 10_000).encode()
    connection = http.client.HTTPConnection(
        "127.0.0.1",
        editor_server.server_port,
        timeout=2,
    )
    connection.request(
        "POST",
        "/api/validate",
        body=body,
        headers={
            TOKEN_HEADER: editor_server.editor_token,
            "Content-Type": "application/json",
        },
    )
    response = connection.getresponse()
    payload = decode(response.read())
    connection.close()

    assert response.status == 422
    assert payload == {
        "status": "error",
        "code": "invalid_template",
        "message": "Template is invalid",
        "errors": [
            {"path": "$", "message": "must not exceed 64 levels of JSON nesting"}
        ],
    }


def test_bootstrap_returns_editor_contract(editor_server, monkeypatch):
    module = types.ModuleType("notesctl.template_render")
    module.render_sample_template = lambda value: {"markdown": "# Sample\n", "template": value["name"]}
    monkeypatch.setitem(sys.modules, "notesctl.template_render", module)
    status, _, body = request(editor_server, "GET", "/api/bootstrap")
    assert status == 200
    payload = decode(body)
    assert payload["standardTemplate"]["schemaVersion"] == 1
    assert payload["sample"]["markdown"] == "# Sample\n"
    assert payload["templates"] == []
    assert payload["initialName"] is None


def test_bootstrap_opens_the_saved_template_named_in_the_request(editor_server):
    editor_server.template_store.save("editorial", template("Mine"))

    status, _, body = request(editor_server, "GET", "/api/bootstrap?template=editorial")
    payload = decode(body)
    assert status == 200
    assert payload["initialName"] == "editorial"
    assert payload["template"]["description"] == "Mine"

    editor_server.initial_name = "editorial"
    payload = decode(request(editor_server, "GET", "/api/bootstrap?template=standard-markdown")[2])
    assert payload["initialName"] is None
    assert payload["template"] == payload["standardTemplate"]

    for name in ("missing", "../secret"):
        status, _, _ = request(editor_server, "GET", f"/api/bootstrap?template={name}")
        assert 400 <= status < 500


def test_unknown_static_path_cannot_read_files(editor_server):
    status, _, body = request(editor_server, "GET", "/../../etc/passwd", token=False)
    assert status == 404
    assert decode(body)["code"] == "not_found"


def test_shutdown_endpoint_stops_server(editor_server):
    status, _, body = request(editor_server, "POST", "/api/shutdown")
    assert status == 200
    assert decode(body)["shutdown"] is True
    assert editor_server.closed_by_api is True


# --- Tailnet exposure -------------------------------------------------------

TAILNET_ORIGIN = "https://mac.example.ts.net:9392"


@pytest.fixture
def tailnet_editor_server(tmp_path):
    server = create_editor_server(
        store=TemplateStore(tmp_path / "templates"),
        token="test-secret-token",
        idle_timeout=0,
        public_origin=TAILNET_ORIGIN,
    )
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_published_editor_still_binds_only_loopback(tailnet_editor_server):
    assert tailnet_editor_server.server_address[0] == "127.0.0.1"


def test_tailnet_url_is_preferred_and_keeps_the_token_in_the_fragment(tailnet_editor_server):
    assert tailnet_editor_server.tailnet_url.startswith(TAILNET_ORIGIN + "/")
    assert tailnet_editor_server.editor_url == tailnet_editor_server.tailnet_url
    assert tailnet_editor_server.local_url.startswith("http://127.0.0.1:")
    assert "test-secret-token" not in tailnet_editor_server.tailnet_url.split("#", 1)[0]


def test_loopback_only_editor_has_no_tailnet_url(editor_server):
    assert editor_server.tailnet_url is None
    assert editor_server.editor_url == editor_server.local_url


def test_api_accepts_the_published_tailnet_host_and_origin(tailnet_editor_server):
    status, _, body = request(
        tailnet_editor_server,
        "GET",
        "/api/templates",
        headers={"Host": "mac.example.ts.net:9392", "Origin": TAILNET_ORIGIN},
        token=True,
    )
    assert status == 200
    assert decode(body)["status"] == "ok"


def test_editor_published_on_port_443_accepts_the_browser_default_port_origin(tmp_path):
    # tailnet.base_url always spells the port, but a browser drops :443 from
    # both Host and Origin, and every save or preview carries that Origin.
    server = create_editor_server(
        store=TemplateStore(tmp_path / "templates"),
        token="test-secret-token",
        idle_timeout=0,
        public_origin="https://mac.example.ts.net:443",
    )
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        status, _, body = request(
            server,
            "PUT",
            "/api/templates/from-ipad",
            payload={"template": template()},
            headers={"Host": "mac.example.ts.net", "Origin": "https://mac.example.ts.net"},
        )
        assert status == 200, body
        assert decode(body)["status"] == "created"

        status, _, body = request(
            server,
            "GET",
            "/api/templates",
            headers={"Host": "mac.example.ts.net", "Origin": "https://attacker.test"},
        )
        assert status == 403
        assert decode(body)["code"] == "invalid_origin"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_published_editor_still_serves_its_own_loopback_origin(tailnet_editor_server):
    status, _, _ = request(tailnet_editor_server, "GET", "/api/templates")
    assert status == 200


@pytest.mark.parametrize(
    "host",
    ["attacker.test", "mac.example.ts.net:9999", "mac.example.ts.net.evil.test:9392", ""],
)
def test_published_editor_rejects_every_other_host(tailnet_editor_server, host):
    status, _, body = request(
        tailnet_editor_server,
        "GET",
        "/api/templates",
        headers={"Host": host, TOKEN_HEADER: tailnet_editor_server.editor_token},
        token=False,
    )
    assert status == 403
    assert decode(body)["code"] == "invalid_host"


def test_published_editor_rejects_a_foreign_origin(tailnet_editor_server):
    status, _, body = request(
        tailnet_editor_server,
        "GET",
        "/api/templates",
        headers={"Host": "mac.example.ts.net:9392", "Origin": "https://attacker.test"},
    )
    assert status == 403
    assert decode(body)["code"] == "invalid_origin"


def test_the_token_is_still_required_over_the_tailnet(tailnet_editor_server):
    status, _, body = request(
        tailnet_editor_server,
        "GET",
        "/api/templates",
        headers={"Host": "mac.example.ts.net:9392", "Origin": TAILNET_ORIGIN},
        token=False,
    )
    assert status == 401
    assert decode(body)["code"] == "unauthorized"

    status, _, body = request(
        tailnet_editor_server,
        "PUT",
        "/api/templates/from-ipad",
        payload={"template": template()},
        headers={"Host": "mac.example.ts.net:9392", TOKEN_HEADER: "wrong-token"},
        token=False,
    )
    assert status == 401


@pytest.mark.parametrize(
    "origin",
    ["http://mac.example.ts.net:9392", "mac.example.ts.net", "https://mac.example.ts.net/editor", ""],
)
def test_a_public_origin_must_be_a_bare_https_origin(tmp_path, origin):
    with pytest.raises(ValueError, match="public origin"):
        create_editor_server(
            store=TemplateStore(tmp_path / "templates"),
            token="test-secret-token",
            idle_timeout=0,
            public_origin=origin,
        )


def test_health_needs_no_token_and_does_not_extend_the_idle_lifetime(editor_server):
    previous_activity = time.monotonic()
    editor_server.last_activity = previous_activity

    status, _, body = request(editor_server, "GET", "/health", token=False)

    assert status == 200
    assert decode(body)["status"] == "ok"
    assert editor_server.last_activity == previous_activity


def test_health_is_refused_from_a_foreign_host(editor_server):
    status, _, body = request(
        editor_server, "GET", "/health", headers={"Host": "attacker.test"}, token=False
    )
    assert status == 403
    assert decode(body)["code"] == "invalid_host"


def test_health_never_reveals_templates(editor_server):
    request(editor_server, "PUT", "/api/templates/private-name", payload={"template": template()})

    _, _, body = request(editor_server, "GET", "/health", token=False)

    assert b"private-name" not in body


# --- The service's stored token ---------------------------------------------


@pytest.fixture
def editor_support(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTESCTL_EDITOR_SUPPORT_DIR", str(tmp_path / "support"))
    return tmp_path / "support"


def test_service_token_is_created_private_and_reused(editor_support):
    token = template_editor.service_token()

    assert len(token) >= 32
    assert template_editor.token_path().stat().st_mode & 0o777 == 0o600
    assert template_editor.service_token() == token


def test_service_token_survives_a_restart_so_saved_urls_keep_working(editor_support):
    first = template_editor.service_token()
    second = template_editor.service_token()
    assert first == second
    assert template_editor.rotate_service_token() != first


@pytest.mark.parametrize("mode", [0o644, 0o660, 0o606])
def test_a_readable_token_is_treated_as_compromised_and_rotated(editor_support, mode):
    original = template_editor.service_token()
    template_editor.token_path().chmod(mode)

    replacement = template_editor.service_token()

    assert replacement != original
    assert template_editor.token_path().stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("content", ["", "   \n", "short"])
def test_an_unusable_stored_token_is_replaced(editor_support, content):
    template_editor.service_token()
    template_editor.token_path().write_text(content, encoding="utf-8")
    template_editor.token_path().chmod(0o600)

    assert len(template_editor.service_token()) >= 32


def test_reading_without_creating_reports_a_missing_token(editor_support):
    assert template_editor.service_token(create=False) is None
    assert not template_editor.token_path().exists()


def test_the_support_dir_follows_a_pinned_marker(tmp_path, monkeypatch):
    monkeypatch.delenv("NOTESCTL_EDITOR_SUPPORT_DIR", raising=False)
    monkeypatch.setenv("NOTESCTL_EDITOR_ACTIVE_MARKER", str(tmp_path / "prefix/editor-active"))

    assert template_editor.token_path() == tmp_path / "prefix/editor-token"


# --- Publishing a single foreground run --------------------------------------


@pytest.fixture
def fake_tailnet(monkeypatch):
    from notesctl import tailnet

    published = []
    monkeypatch.setattr(
        tailnet,
        "tailscale_status",
        lambda: {"installed": True, "ready": True, "dnsName": "mac.example.ts.net"},
    )
    monkeypatch.setattr(
        tailnet, "publish", lambda *, https_port, target: published.append(("publish", https_port, target))
    )
    monkeypatch.setattr(tailnet, "withdraw", lambda *, https_port: published.append(("withdraw", https_port)))
    return published


def _stop_immediately(monkeypatch, error=KeyboardInterrupt):
    def serve_forever(self, poll_interval=0.1):
        raise error()

    monkeypatch.setattr(template_editor.TemplateEditorServer, "serve_forever", serve_forever)


def test_a_published_run_withdraws_its_route_on_exit(tmp_path, monkeypatch, capsys, fake_tailnet):
    _stop_immediately(monkeypatch)

    assert template_editor.run_editor(
        store=TemplateStore(tmp_path / "templates"),
        open_browser=False,
        json_output=True,
        tailnet_port=9392,
    ) == 0

    startup = json.loads(capsys.readouterr().out)
    assert startup["tailnetUrl"].startswith("https://mac.example.ts.net:9392/#token=")
    assert startup["localUrl"].startswith("http://127.0.0.1:")
    assert fake_tailnet == [
        ("publish", 9392, f"http://127.0.0.1:{startup['port']}"),
        ("withdraw", 9392),
    ]


def test_a_crash_after_publishing_still_withdraws(tmp_path, monkeypatch, fake_tailnet):
    _stop_immediately(monkeypatch, error=OSError)

    with pytest.raises(OSError):
        template_editor.run_editor(
            store=TemplateStore(tmp_path / "templates"),
            open_browser=False,
            json_output=True,
            tailnet_port=9392,
        )

    assert ("withdraw", 9392) in fake_tailnet


def test_a_foreground_editor_is_never_published_on_443(tmp_path, fake_tailnet):
    from notesctl import tailnet

    with pytest.raises(tailnet.TailnetError, match="443"):
        template_editor.run_editor(store=TemplateStore(tmp_path / "templates"), open_browser=False, tailnet_port=443)
    assert fake_tailnet == []


def test_a_failed_publish_leaves_no_route_behind(tmp_path, monkeypatch, fake_tailnet):
    from notesctl import tailnet

    def refuse(**_kwargs):
        raise tailnet.TailnetError("port 9392 already serves something else")

    monkeypatch.setattr(tailnet, "publish", refuse)
    _stop_immediately(monkeypatch)

    with pytest.raises(tailnet.TailnetError):
        template_editor.run_editor(
            store=TemplateStore(tmp_path / "templates"),
            open_browser=False,
            json_output=True,
            tailnet_port=9392,
        )

    assert fake_tailnet == []


def test_publishing_needs_a_ready_tailscale(tmp_path, monkeypatch, fake_tailnet):
    from notesctl import tailnet

    monkeypatch.setattr(tailnet, "tailscale_status", lambda: {"installed": True, "ready": False})

    with pytest.raises(tailnet.TailnetError, match="not ready"):
        template_editor.run_editor(
            store=TemplateStore(tmp_path / "templates"),
            open_browser=False,
            json_output=True,
            tailnet_port=9392,
        )

    assert fake_tailnet == []


def test_an_unpublished_run_touches_tailscale_not_at_all(tmp_path, monkeypatch, fake_tailnet):
    _stop_immediately(monkeypatch)

    template_editor.run_editor(
        store=TemplateStore(tmp_path / "templates"),
        open_browser=False,
        json_output=True,
    )

    assert fake_tailnet == []


def test_the_browser_always_opens_the_loopback_url(tmp_path, monkeypatch, fake_tailnet):
    opened = []
    monkeypatch.setattr(template_editor.webbrowser, "open", lambda url: opened.append(url) or True)
    _stop_immediately(monkeypatch)

    template_editor.run_editor(
        store=TemplateStore(tmp_path / "templates"),
        open_browser=True,
        json_output=True,
        tailnet_port=9392,
    )

    assert opened and opened[0].startswith("http://127.0.0.1:")


def test_termination_signals_stop_the_editor_like_control_c():
    import os
    import signal

    original = signal.getsignal(signal.SIGTERM)

    with template_editor._interrupt_on_termination():
        assert signal.getsignal(signal.SIGTERM) is not original
        with pytest.raises(KeyboardInterrupt):
            os.kill(os.getpid(), signal.SIGTERM)

    assert signal.getsignal(signal.SIGTERM) is original
    assert signal.getsignal(signal.SIGHUP) is not None


# --- Service-mode lifecycle regressions -------------------------------------


def test_the_always_on_service_refuses_to_shut_itself_down(tmp_path):
    """BaseServer.shutdown() deadlocks without serve_forever, and launchd would
    restart the service anyway, so the web UI must not pretend it worked."""

    server = create_editor_server(
        store=TemplateStore(tmp_path / "templates"),
        token="test-secret-token",
        idle_timeout=0,
    )
    server.allow_shutdown = False
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        status, _, body = request(server, "POST", "/api/shutdown")
        assert status == 409
        payload = decode(body)
        assert payload["code"] == "service_managed"
        assert "tailnet.auto-serve false" in payload["message"]
        assert server.closed_by_api is False
        # Still serving.
        assert request(server, "GET", "/api/templates")[0] == 200
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize("path", ["/health", "/nope", "/api/../etc"])
def test_head_requests_cannot_hold_an_idle_editor_open(editor_server, path):
    previous_activity = time.monotonic()
    editor_server.last_activity = previous_activity

    request(editor_server, "HEAD", path, token=False)

    assert editor_server.last_activity == previous_activity


def test_head_health_answers_without_a_token(editor_server):
    status, _, _ = request(editor_server, "HEAD", "/health", token=False)
    assert status == 200


def test_an_unknown_path_is_not_activity(editor_server):
    previous_activity = time.monotonic()
    editor_server.last_activity = previous_activity

    status, _, _ = request(editor_server, "GET", "/not-a-route", token=False)

    assert status == 404
    assert editor_server.last_activity == previous_activity


def test_serving_a_real_asset_is_activity(editor_server):
    editor_server.last_activity = time.monotonic() - 5

    status, _, _ = request(editor_server, "GET", "/app.js", token=False)

    assert status == 200
    assert editor_server.last_activity > time.monotonic() - 1


def test_the_service_keeps_looking_for_a_tailnet_origin(monkeypatch, tmp_path):
    """launchd starts the service at login, which can be before Tailscale is
    up. Without this the Host check rejects every tailnet request forever."""

    from notesctl import template_editor as editor

    monkeypatch.setenv("NOTESCTL_EDITOR_SUPPORT_DIR", str(tmp_path / "support"))
    marker = tmp_path / "support" / "editor-active"
    monkeypatch.setenv("NOTESCTL_EDITOR_ACTIVE_MARKER", str(marker))
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("active\n", encoding="utf-8")

    monkeypatch.setattr(editor, "ORIGIN_RETRY_SECONDS", 0)
    ready = {"value": False}
    monkeypatch.setattr(
        editor,
        "resolve_public_origin",
        lambda: "https://mac.example.ts.net:9392" if ready["value"] else None,
    )

    created = {}
    real_create = editor.create_editor_server

    def capture(**kwargs):
        server = real_create(**kwargs)
        created["server"] = server
        return server

    monkeypatch.setattr(editor, "create_editor_server", capture)

    def stop_after_tailscale_arrives():
        time.sleep(0.15)
        ready["value"] = True
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if created.get("server") and created["server"].public_origin:
                break
            time.sleep(0.02)
        marker.unlink()

    watcher = threading.Thread(target=stop_after_tailscale_arrives, daemon=True)
    watcher.start()
    editor.run_service(port=0)
    watcher.join(timeout=5)

    server = created["server"]
    assert server.public_origin == "https://mac.example.ts.net:9392"
    assert "mac.example.ts.net:9392" in server.allowed_hosts()
    assert server.allow_shutdown is False


def test_the_template_menu_asks_about_json_that_was_typed_but_not_applied():
    """Also covers a run whose own template was deleted: the page opens the default."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is unavailable")
    app = Path(__file__).parents[1] / "notesctl" / "template_editor_assets" / "app.js"
    script = r"""
const assert = require("node:assert/strict");
const fake = () => new Proxy({value: "", dataset: {}, classList: {toggle() {}, add() {}, remove() {}}}, {
  get: (target, key) => key in target ? target[key] : () => fake(),
});
const nodes = new Map();
const node = (selector) => nodes.get(selector) || nodes.set(selector, fake()).get(selector);
const questions = [];
const requests = [];
const template = {name: "Default", assets: {}, options: {}, inlineOrder: [], rules: {}};
const reply = (status, payload) => ({ok: status === 200, status, json: async () => payload});
Object.assign(globalThis, {
  document: {querySelector: node, querySelectorAll: () => [], createElement: fake, body: fake(), activeElement: null},
  window: {confirm: (question) => { questions.push(question); return false; }},
  location: {protocol: "http:", hostname: "127.0.0.1", pathname: "/", search: "?template=gone", hash: "#token=secret"},
  history: {replaceState: (_state, _title, url) => { location.search = new URL(url, "http://127.0.0.1").search; }},
  fetch: async (path) => {
    requests.push(path);
    if (path === "/api/render") return reply(200, {markdown: ""});
    if (path !== "/api/bootstrap?template=standard-markdown") return reply(404, {code: "template_not_found"});
    return reply(200, {template, standardTemplate: template, templates: [{name: "mine"}], initialName: null});
  },
});
const editor = require(process.argv[1]);
(async () => {
  await editor.bootstrapEditor();
  assert.deepEqual(requests.slice(0, 2), ["/api/bootstrap?template=gone", "/api/bootstrap?template=standard-markdown"]);

  editor.renderJson();
  node("#json-source").value += " ";
  editor.openTemplate("mine");
  assert.deepEqual(questions, ["Open mine and lose your unsaved changes?"]);
  assert.equal(location.search, "?template=standard-markdown");

  editor.renderJson();
  editor.openTemplate("mine");
  assert.equal(questions.length, 1);
  assert.equal(location.search, "template=mine");
  process.exit(0);
})().catch((error) => { console.error(error); process.exit(1); });
"""
    result = subprocess.run([node, "-e", script, str(app)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_the_editor_restarts_on_its_port_right_after_serving_a_page(tmp_path):
    """An update stops the editor service and starts it again on the same port."""
    server = create_editor_server(store=TemplateStore(tmp_path))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
            client.sendall(f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode())
            while client.recv(65536):
                pass
        with pytest.raises(OSError):
            create_editor_server(port=port, store=TemplateStore(tmp_path))
    finally:
        server.shutdown()
        thread.join()
        server.server_close()

    create_editor_server(port=port, store=TemplateStore(tmp_path)).server_close()
