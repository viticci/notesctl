"""Stable, self-healing paragraph links for Apple Notes.

Apple Notes exposes ``paragraphID`` deep links, but ordinary body paragraphs
lose their private paragraph UUID whenever Notes rewrites the paragraph style.
This module keeps a small local anchor registry and repairs those UUIDs on
demand.  It deliberately knows nothing about Reminders, Safari, or any other
place where a stable ``notesctl://`` URL may be stored.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from .paragraph_link_core import (
    MAX_ANCHORS,
    NATIVE_SCHEMA_VERSION,
    SCHEMA_VERSION,
    ParagraphLinkError,
    _validated_anchor_record,
    canonical_uuid,
    direct_url,  # noqa: F401 - compatibility re-export
    load_bounded_json,
    normalize_text,  # noqa: F401 - compatibility re-export
    parse_anchor_ref,
    stable_url,  # noqa: F401 - compatibility re-export
)


MAX_REGISTRY_BYTES = 4 * 1024 * 1024
HEALED_OPEN_SETTLE_SECONDS = 2.5


class ParagraphLinkBusyError(ParagraphLinkError):
    """A paragraph anchor already has an in-flight operation."""


def default_registry_path() -> Path:
    override = os.environ.get("NOTESCTL_PARAGRAPH_LINK_STORE")
    if override:
        return Path(override).expanduser()
    return (
        Path.home()
        / "Library"
        / "Application Support"
        / "NotesCTL"
        / "paragraph-links.json"
    )


class AnchorStore:
    def __init__(self, path: Path | None = None):
        self.path = Path(path or default_registry_path()).expanduser()

    def _ensure_parent(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            self.path.parent.chmod(0o700)
        except OSError:
            pass

    @contextmanager
    def _registry_lock(self):
        self._ensure_parent()
        lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _operation_lock_path(self, anchor_id: str) -> Path:
        return self.path.parent / f"paragraph-link-{anchor_id}.lock"

    @contextmanager
    def operation_lock(self, anchor_id: str, *, wait: bool = True):
        anchor = canonical_uuid(anchor_id, label="anchor ID")
        self._ensure_parent()
        lock_path = self._operation_lock_path(anchor)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            flags = fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB
            try:
                fcntl.flock(fd, flags)
            except BlockingIOError as exc:
                raise ParagraphLinkBusyError(
                    f"paragraph anchor operation is already in progress: {anchor}"
                ) from exc
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)

    def _read_unlocked(self) -> dict:
        try:
            size = self.path.stat().st_size
        except FileNotFoundError:
            return {"version": SCHEMA_VERSION, "anchors": {}}
        except OSError as exc:
            raise ParagraphLinkError(f"could not inspect paragraph-link registry: {exc}") from exc
        if size > MAX_REGISTRY_BYTES:
            raise ParagraphLinkError("paragraph-link registry exceeds its safety limit")
        try:
            payload = load_bounded_json(
                self.path.read_text(encoding="utf-8"),
                label="paragraph-link registry",
            )
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise ParagraphLinkError(f"paragraph-link registry is invalid: {exc}") from exc
        if not isinstance(payload, dict) or payload.get("version") != SCHEMA_VERSION:
            raise ParagraphLinkError("unsupported paragraph-link registry version")
        anchors = payload.get("anchors")
        if not isinstance(anchors, dict) or len(anchors) > MAX_ANCHORS:
            raise ParagraphLinkError("paragraph-link registry has an invalid anchors table")
        validated: dict[str, dict] = {}
        for anchor_key, record in anchors.items():
            key, normalized = _validated_anchor_record(anchor_key, record)
            if key in validated:
                raise ParagraphLinkError(
                    f"paragraph-link registry contains duplicate anchor {key}"
                )
            validated[key] = normalized
        return {**payload, "anchors": validated}

    def _write_unlocked(self, payload: dict) -> None:
        encoded = (json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode(
            "utf-8"
        )
        if len(encoded) > MAX_REGISTRY_BYTES:
            raise ParagraphLinkError("paragraph-link registry exceeds its safety limit")
        self._ensure_parent()
        fd, temporary = tempfile.mkstemp(
            prefix=".paragraph-links.", suffix=".tmp", dir=self.path.parent
        )
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        except Exception:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise

    def list(self) -> list[dict]:
        with self._registry_lock():
            anchors = self._read_unlocked()["anchors"]
            return [dict(value) for _, value in sorted(anchors.items())]

    def get(self, anchor_ref: str) -> dict:
        anchor_id = parse_anchor_ref(anchor_ref)
        with self._registry_lock():
            record = self._read_unlocked()["anchors"].get(anchor_id)
        if not isinstance(record, dict):
            raise ParagraphLinkError(f"paragraph anchor not found: {anchor_id}")
        return dict(record)

    def save(self, record: dict) -> None:
        anchor_id = canonical_uuid(record.get("id"), label="anchor ID")
        _, normalized = _validated_anchor_record(anchor_id, record)
        with self._registry_lock():
            payload = self._read_unlocked()
            anchors = payload["anchors"]
            if anchor_id not in anchors and len(anchors) >= MAX_ANCHORS:
                raise ParagraphLinkError("paragraph-link registry has reached its anchor limit")
            anchors[anchor_id] = normalized
            self._write_unlocked(payload)

    def delete(self, anchor_ref: str) -> dict:
        anchor_id = parse_anchor_ref(anchor_ref)
        with self._registry_lock():
            payload = self._read_unlocked()
            record = payload["anchors"].pop(anchor_id, None)
            if not isinstance(record, dict):
                raise ParagraphLinkError(f"paragraph anchor not found: {anchor_id}")
            self._write_unlocked(payload)
        self._operation_lock_path(anchor_id).unlink(missing_ok=True)
        return record


def open_url(url: str) -> None:
    """Hand one URL to macOS, raising a user-facing error if it cannot open."""
    try:
        proc = subprocess.run(
            ["/usr/bin/open", url], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ParagraphLinkError(f"could not open Notes paragraph link: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "open failed").strip()
        raise ParagraphLinkError(f"could not open Notes paragraph link: {detail}")


def heal_anchor(
    store: AnchorStore,
    anchor_ref: str,
    transact: Callable[[dict], dict],
    *,
    settle_seconds: float = 0.0,
    wait: bool = True,
) -> dict:
    """Resolve one anchor against its note and save the repaired record.

    The registry stays with the caller: ``transact`` sends the heal request to
    the code that can read Notes (the Capability Host, or the private helper in
    a source checkout) and returns its ``record`` and ``result``.
    """
    anchor_id = parse_anchor_ref(anchor_ref)
    if not 0 <= settle_seconds <= 10:
        raise ParagraphLinkError("settle_seconds must be between 0 and 10")
    # Check the anchor exists before taking its lock: the lock is a file, and
    # the resolver passes any well-formed UUID a request names.
    store.get(anchor_id)
    with store.operation_lock(anchor_id, wait=wait):
        transaction = transact(
            {
                "schemaVersion": NATIVE_SCHEMA_VERSION,
                "action": "heal",
                "anchor": store.get(anchor_id),
                "settleSeconds": settle_seconds,
            }
        )
        record = transaction.get("record")
        result = transaction.get("result")
        if not isinstance(record, dict) or not isinstance(result, dict):
            raise ParagraphLinkError(
                "Capability Host returned an invalid paragraph-link transaction"
            )
        store.save(record)
        return result


def open_healed(payload: dict) -> dict:
    """Open the paragraph a heal result points at."""
    if payload.get("healed"):
        # Notes observes private Core Data writes asynchronously. Opening the
        # note first gives its in-memory model a chance to ingest the new
        # paragraph UUID before the section-targeted URL is delivered.
        open_url(f"applenotes://showNote?identifier={payload['noteIdentifier']}")
        time.sleep(HEALED_OPEN_SETTLE_SECONDS)
    open_url(payload["directUrl"])
    return {**payload, "status": "opened", "launched": True}
