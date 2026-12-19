"""Dual-era negotiation: legacy initialize, modern per-request _meta, and the result envelopes."""

from __future__ import annotations

import base64
import struct

from notesctl.mcp.jsonrpc import INVALID_PARAMS, METHOD_NOT_FOUND, UNSUPPORTED_PROTOCOL_VERSION
from notesctl.mcp.protocol import BATCH_LEGACY_VERSIONS, LEGACY_VERSIONS, LIST_TTL_MS, MODERN_VERSION, PROTOCOL_VERSION_META, SERVER_INFO, SERVER_INFO_WITH_ICON
from notesctl.mcp.server import Dispatcher


def initialize(version: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}},
    }


def modern(method: str, params: dict | None = None, *, version: str = MODERN_VERSION, capabilities: dict | None = None) -> dict:
    body = dict(params or {})
    meta = {PROTOCOL_VERSION_META: version}
    if capabilities is not None:
        meta["io.modelcontextprotocol/clientCapabilities"] = capabilities
    body["_meta"] = meta
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": body}


def test_initialize_negotiates_every_legacy_version_and_falls_back_to_the_latest() -> None:
    dispatcher = Dispatcher()
    for version in LEGACY_VERSIONS:
        result = dispatcher.handle(initialize(version))["result"]
        assert result["protocolVersion"] == version
        # An icon breaks clients built before 2025-11-25 defined it.
        assert result["serverInfo"] == (SERVER_INFO_WITH_ICON if version == "2025-11-25" else SERVER_INFO)
        assert "tasks" not in result["capabilities"]
        assert "resultType" not in result and "_meta" not in result
    assert dispatcher.handle(initialize("1900-01-01"))["result"]["protocolVersion"] == "2025-11-25"


def test_modern_discover_and_results_carry_the_2026_fields() -> None:
    dispatcher = Dispatcher()
    discover = dispatcher.handle(modern("server/discover", capabilities={}))["result"]
    assert discover["supportedVersions"] == [MODERN_VERSION]
    assert discover["resultType"] == "complete"
    assert discover["ttlMs"] == LIST_TTL_MS and discover["cacheScope"] == "public"
    identity = discover["_meta"]["io.modelcontextprotocol/serverInfo"]
    assert (identity["name"], identity["title"], identity["websiteUrl"]) == ("notesctl", "NotesCTL Apple Notes", "https://github.com/viticci/notesctl")
    (icon,) = identity["icons"]
    png = base64.b64decode(icon["src"].removeprefix("data:image/png;base64,"))
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and struct.unpack(">II", png[16:24]) == (64, 64)
    assert (icon["mimeType"], icon["sizes"]) == ("image/png", ["64x64"])
    listed = dispatcher.handle(modern("tools/list", capabilities={}))["result"]
    assert "icons" not in listed["_meta"]["io.modelcontextprotocol/serverInfo"], "only the handshake carries the icon"
    assert listed["ttlMs"] == LIST_TTL_MS
    pong = dispatcher.handle(modern("ping", capabilities={}))["result"]
    assert pong["resultType"] == "complete" and "ttlMs" not in pong
    # Every 2026-07-28 read result is cacheable; a widget or note read must not be reused.
    read = dispatcher.handle(modern("resources/read", {"uri": "ui://notesctl/widget-v1.html"}, capabilities={}))["result"]
    assert read["ttlMs"] == 0 and read["cacheScope"] == "private"
    legacy = Dispatcher()
    legacy.handle(initialize("2025-11-25"))
    legacy_read = legacy.handle({"jsonrpc": "2.0", "id": 2, "method": "resources/read", "params": {"uri": "ui://notesctl/widget-v1.html"}})["result"]
    assert "ttlMs" not in legacy_read and "cacheScope" not in legacy_read


def test_modern_era_errors() -> None:
    dispatcher = Dispatcher()
    bare = dispatcher.handle({"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {}})
    assert bare["error"]["code"] == METHOD_NOT_FOUND  # a legacy-era request; dual-era clients fall back to initialize
    partial = dispatcher.handle(modern("server/discover"))
    assert partial["error"]["code"] == INVALID_PARAMS
    assert partial["error"]["data"]["supported"] == [MODERN_VERSION]
    wrong = dispatcher.handle(modern("tools/list", version="1900-01-01", capabilities={}))
    assert wrong["error"]["code"] == UNSUPPORTED_PROTOCOL_VERSION
    assert wrong["error"]["data"] == {"supported": [MODERN_VERSION], "requested": "1900-01-01"}
    legacy_init = dispatcher.handle(modern("initialize", {"protocolVersion": MODERN_VERSION}, capabilities={}))
    assert legacy_init["error"]["code"] == METHOD_NOT_FOUND
    assert legacy_init["error"]["data"]["supported"] == [MODERN_VERSION]


def test_unsupported_methods_are_method_not_found() -> None:
    dispatcher = Dispatcher()
    dispatcher.handle(initialize("2025-06-18"))
    for method in ("tasks/get", "tasks/list", "tasks/cancel", "tasks/update", "logging/setLevel", "nope/nope"):
        response = dispatcher.handle({"jsonrpc": "2.0", "id": 2, "method": method, "params": {}})
        assert response["error"]["code"] == METHOD_NOT_FOUND, method


def test_notifications_and_invalid_requests() -> None:
    dispatcher = Dispatcher()
    assert dispatcher.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert dispatcher.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 9}}) is None
    assert dispatcher.handle({"jsonrpc": "2.0", "method": "nope"}) is None  # unknown notification: silence
    assert dispatcher.handle({"id": 1, "method": "ping"})["error"]["code"] == -32600
    assert dispatcher.handle({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": [1]})["error"]["code"] == -32600
    assert dispatcher.handle("junk")["error"]["code"] == -32600


def test_batches_only_for_early_legacy_versions() -> None:
    assert BATCH_LEGACY_VERSIONS == frozenset({"2025-03-26", "2024-11-05"})
    early = Dispatcher()
    early.handle(initialize("2025-03-26"))
    assert early.batch_allowed([{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
    late = Dispatcher()
    late.handle(initialize("2025-06-18"))
    assert not late.batch_allowed([{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
    assert Dispatcher().batch_allowed([initialize("2024-11-05")])
