"""Shared URL validation for note content and native write requests."""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

_LOCAL_OR_ACTIVE_SCHEMES = frozenset(
    {"about", "blob", "data", "file", "filesystem", "javascript"}
)
# Links written into notes may use only these schemes: the web, mail and phone,
# Notes, Mail messages (message:), and Reminders (x-apple-reminderkit:). Others,
# such as shortcuts://, smb://, or x-apple.systempreferences:, run or mount
# something on the Mac when the user clicks a link that looks harmless.
_NOTE_LINK_SCHEMES = frozenset(
    {
        "http", "https", "mailto", "tel", "applenotes", "notes", "mobilenotes", "notesctl",
        "message", "x-apple-reminderkit",
    }
)
# Names that resolve only on this Mac or its local networks.
_PRIVATE_NAME_SUFFIXES = (".local", ".localhost", ".ts.net", ".home.arpa", ".internal")
# A final label like "1" or "0x7f" makes the system resolver read the name as an IPv4 address.
_NUMERIC_LABEL = re.compile(r"(?:0x[0-9a-f]*|[0-9]+)", re.IGNORECASE)


def _is_private_host(host: str) -> bool:
    """True for hosts a rich-link download must not reach: IP literals and local names."""

    name = host.rstrip(".").casefold()
    if not name or "." not in name or "%" in name or name == "localhost":
        return True  # single-label names resolve through local search domains
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    if name.endswith(_PRIVATE_NAME_SUFFIXES):
        return True
    return bool(_NUMERIC_LABEL.fullmatch(name.rsplit(".", 1)[-1]))


def validate_note_url(value: str, *, rich: bool = False, label: str = "URL") -> str:
    """Return ``value`` when it may be written into a note, else raise ValueError.

    A rich link makes the Mac download the page to build its card, so it must
    also name a public host: no IP literal, localhost, or local-network name.
    A public name can still resolve to a private address; the MCP tools write
    rich links only when the mcp.rich-links preference is on.
    """

    if (
        not isinstance(value, str)
        or not value
        or "\0" in value
        or any(ch.isspace() for ch in value)
    ):
        raise ValueError(f"{label} must be a valid absolute non-local URL")
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
    except ValueError as exc:
        raise ValueError(f"{label} must be a valid absolute non-local URL") from exc
    scheme = parsed.scheme.casefold()
    if not scheme or scheme in _LOCAL_OR_ACTIVE_SCHEMES:
        raise ValueError(f"{label} must be a valid absolute non-local URL")
    if scheme not in _NOTE_LINK_SCHEMES:
        raise ValueError(
            f"{label} scheme {scheme}: is not allowed; use one of "
            + ", ".join(sorted(_NOTE_LINK_SCHEMES))
        )
    if rich and scheme not in {"http", "https"}:
        raise ValueError(f"{label} rich links require http or https")
    if scheme in {"http", "https"} and not parsed.netloc:
        raise ValueError(f"{label} must be a valid absolute non-local URL")
    if rich and _is_private_host(host or ""):
        raise ValueError(
            f"{label} rich links must name a public host, not an IP address or a local-network name"
        )
    return value
