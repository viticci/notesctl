from __future__ import annotations

import json

import pytest

from notesctl.mcp.jsonrpc import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    JsonRpcError,
    encode,
    error_response,
    is_notification,
    parse_line,
    result_response,
    validate_request,
)


def test_encode_is_compact_and_single_line() -> None:
    text = encode({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}})
    assert "\n" not in text
    assert json.loads(text)["result"]["ok"] is True


def test_parse_line_rejects_garbage() -> None:
    with pytest.raises(JsonRpcError) as caught:
        parse_line("{not json")
    assert caught.value.code == PARSE_ERROR


def test_parse_line_accepts_batches() -> None:
    payload = parse_line('[{"jsonrpc":"2.0","id":1,"method":"ping"}]')
    assert isinstance(payload, list)
    assert payload[0]["method"] == "ping"


@pytest.mark.parametrize("line", ["[" * 1100 + "0" + "]" * 1100, "NaN", "Infinity", "1e999", "9" * 5000],
                         ids=["deep", "nan", "infinity", "overflow", "huge-integer"])
def test_malformed_numbers_and_deep_json_are_protocol_errors(line):
    with pytest.raises(JsonRpcError) as caught:
        parse_line(line)
    assert caught.value.code == PARSE_ERROR


@pytest.mark.parametrize("request_id", [True, [], {}, float("inf"), float("nan")])
def test_invalid_request_ids_are_not_echoed(request_id):
    with pytest.raises(JsonRpcError) as caught:
        validate_request({"jsonrpc": "2.0", "id": request_id, "method": "ping"})
    assert caught.value.code == INVALID_REQUEST
    assert caught.value.request_id is None


def test_escaped_surrogate_cannot_break_response_encoding():
    message = parse_line('{"jsonrpc":"2.0","id":"\\ud800","method":"ping"}')
    data = encode(result_response(message["id"], {})).encode("utf-8")
    assert json.loads(data)["id"] == message["id"]


def test_validate_request_requires_jsonrpc_and_method() -> None:
    with pytest.raises(JsonRpcError) as caught:
        validate_request({"id": 1, "method": "ping"})
    assert caught.value.code == INVALID_REQUEST
    with pytest.raises(JsonRpcError) as caught:
        validate_request({"jsonrpc": "2.0", "id": 1, "method": ""})
    assert caught.value.code == INVALID_REQUEST


def test_notifications_have_no_id() -> None:
    message = validate_request(
        {"jsonrpc": "2.0", "method": "notifications/initialized"}
    )
    assert is_notification(message)


def test_result_and_error_shapes() -> None:
    assert result_response(7, {"ok": True}) == {
        "jsonrpc": "2.0",
        "id": 7,
        "result": {"ok": True},
    }
    error = error_response(7, METHOD_NOT_FOUND)
    assert error["error"]["code"] == METHOD_NOT_FOUND
    assert error["id"] == 7
    assert INVALID_PARAMS == -32602
    assert INTERNAL_ERROR == -32603


def test_explicit_null_id_is_a_request_not_a_notification() -> None:
    assert is_notification({"jsonrpc": "2.0", "method": "ping"}) is True
    assert is_notification({"jsonrpc": "2.0", "id": None, "method": "ping"}) is False
    assert is_notification({"jsonrpc": "2.0", "id": 0, "method": "ping"}) is False
