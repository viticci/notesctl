"""A stand-in notesctl-private for MCP tests: logs each request and answers from a scenario.

It speaks the helper's one-JSON-request-on-stdin protocol. FAKE_PRIVATE_LOG
receives one JSON line per request. FAKE_PRIVATE_SCENARIO maps
"<action>:<identifier>:<plan|apply>", "<action>:<identifier>", "<action>:<plan|apply>",
or "<action>" (most specific first) to a canned response; a response with
"crash": true prints nothing and exits 1, as a helper that died mid-write would.
Anything unscripted gets a plausible verified success.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys

from notesctl.protocol_contract import PRIVATE_PROTOCOL_VERSION, REQUIRED_PRIVATE_ACTIONS


def _default(request: dict) -> dict:
    action = request.get("action")
    identifier = request.get("identifier") or "NEW-NOTE"
    if action == "protocol_version":
        return {"status": "ok", "protocolVersion": PRIVATE_PROTOCOL_VERSION, "supportedActions": sorted(REQUIRED_PRIVATE_ACTIONS)}
    if action == "add_attachment":
        with open(request["filePath"], "rb") as handle:
            data = handle.read()
        return {
            "status": "updated" if request.get("identifier") else "created",
            "created": not request.get("identifier"),
            "identifier": identifier,
            "attachmentIdentifier": "ATTACHMENT-1",
            "typeUTI": request.get("uti") or "public.data",
            "filename": request.get("filename", ""),
            "fileSize": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "glyphCount": 1,
            "assetPaths": ["/Users/someone/Library/Group Containers/group.com.apple.notes/Media/x"],
        }
    if action == "compose_note" and request.get("dryRun"):
        planned = {"status": "planned", "dryRun": True, "identifier": identifier, "revisionBefore": "sha256:" + "a" * 64}
        if request.get("preserveAttachments"):
            planned.update(preserveAttachments=True, attachmentSnapshotDigest="sha256:" + "b" * 64, preservedAttachmentCount=2)
        return planned
    if action == "compose_note":
        return {"status": "updated", "identifier": identifier, "blocksApplied": len(request.get("blocks", [])),
                "warnings": [], "fileAttachmentsVerified": 0, "revisionBefore": request.get("ifRevision")}
    if action in {"move_note", "delete_note"} and request.get("dryRun"):
        return {"status": "planned", "dryRun": True, "identifier": identifier, "revisionBefore": f"rev-{identifier}",
                "folderIdentifier": request.get("ifFolderIdentifier") or "folder-Notes"}
    if action in {"move_note", "delete_note"}:
        return {"status": "updated", "identifier": identifier, "persisted": True, "locationVerified": True,
                "attachmentsPreserved": True, "committed": True}
    return {"status": "ok"}


def main() -> int:
    request = json.loads(sys.stdin.read())
    with open(os.environ["FAKE_PRIVATE_LOG"], "a", encoding="utf-8") as log:
        log.write(json.dumps(request) + "\n")
    scenario = json.loads(os.environ.get("FAKE_PRIVATE_SCENARIO") or "{}")
    action, identifier = request.get("action"), request.get("identifier")
    phase = "plan" if request.get("dryRun") else "apply"
    keys = (f"{action}:{identifier}:{phase}", f"{action}:{identifier}", f"{action}:{phase}", str(action))
    response = next((scenario[key] for key in keys if key in scenario), None) or _default(request)
    if response.get("crash"):
        return 1
    print(json.dumps(response))
    return 1 if response.get("status") == "error" else 0


if __name__ == "__main__":
    sys.exit(main())
