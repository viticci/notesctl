"""MCP completion/complete for folder, account, and tag arguments."""

from __future__ import annotations

from typing import Any

from .jsonrpc import INVALID_PARAMS, JsonRpcError
from .results import RESOURCE_BYTE_LIMIT

_SUPPORTED_ARGUMENTS = frozenset({"folder", "account", "tag", "tags", "parent"})


def complete(
    params: dict[str, Any],
    *,
    executor,
) -> dict[str, Any]:
    ref = params.get("ref")
    argument = params.get("argument")
    if not isinstance(ref, dict) or not isinstance(argument, dict):
        raise JsonRpcError(INVALID_PARAMS, "completion/complete requires ref and argument objects")
    name = argument.get("name")
    value = argument.get("value")
    if not isinstance(name, str) or not isinstance(value, str):
        raise JsonRpcError(INVALID_PARAMS, "completion argument must include string name and value")
    if name not in _SUPPORTED_ARGUMENTS:
        return {"completion": {"values": [], "total": 0, "hasMore": False}}
    prefix = value.casefold()
    candidates = _candidates(name, executor)
    matched = [item for item in candidates if prefix in item.casefold()]
    trimmed = matched[:100]
    return {
        "completion": {
            "values": trimmed,
            "total": len(matched),
            "hasMore": len(matched) > len(trimmed),
        }
    }


def _candidates(name: str, executor) -> list[str]:
    # Only matching names leave the server, so read the whole list, not a tool-result-sized piece of it.
    if name in {"folder", "parent"}:
        payload = executor.run(["folders", "--tree"], tool="notesctl_folders", limit=RESOURCE_BYTE_LIMIT)
        return _collect(payload.get("result"), keys=("name", "identifier"))
    if name == "account":
        payload = executor.run(["accounts"], tool="notesctl_accounts", limit=RESOURCE_BYTE_LIMIT)
        return _collect(payload.get("result"), keys=("name", "identifier"))
    payload = executor.run(["tags"], tool="notesctl_tags", limit=RESOURCE_BYTE_LIMIT)
    return _collect(payload.get("result"), keys=("name", "tag", "displayName"))


def _collect(result: Any, *, keys: tuple[str, ...]) -> list[str]:
    """The named keys of each row and of each folder's children, not every other string in the rows."""

    values: list[str] = []
    seen: set[str] = set()

    def visit(rows: Any) -> None:
        if not isinstance(rows, list):
            return
        for row in rows:
            if not isinstance(row, dict):
                continue
            for key in keys:
                value = row.get(key)
                if isinstance(value, str) and value and value not in seen:
                    seen.add(value)
                    values.append(value)
            visit(row.get("children"))

    visit(result)
    return values
