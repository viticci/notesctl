"""Open caller-selected CLI inputs before protected host dispatch."""

from __future__ import annotations

import errno
import json
import os
import stat
import sys
import tempfile
from typing import Any

from .host_capabilities import CAPABILITY_URI_PREFIX, CapabilityBundle
from .input_io import load_user_json, read_bounded_utf8_stream
from .pasteboard_client import read_pasteboard
from .template_schema import STANDARD_TEMPLATE_NAME, standard_template, validate_template
from .template_store import MAX_TEMPLATE_BYTES, TemplateStore

MAX_JSON_INPUT_BYTES = 1_048_576


def _open_regular_input(path: str) -> int:
    expanded = os.path.abspath(os.path.expanduser(path))
    try:
        metadata = os.lstat(expanded)
    except OSError as exc:
        raise ValueError(f"could not inspect input file {path!r}: {exc}") from exc
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise ValueError(f"input file {path!r} must be a regular non-symlink file")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        descriptor = os.open(expanded, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(
                f"input file {path!r} must be a regular non-symlink file"
            ) from exc
        raise ValueError(f"could not open input file {path!r}: {exc}") from exc
    opened = os.fstat(descriptor)
    if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (
        metadata.st_dev,
        metadata.st_ino,
    ):
        os.close(descriptor)
        raise ValueError(f"input file {path!r} changed or is not a regular file")
    return descriptor


def _add_path(bundle: CapabilityBundle, path: str) -> str:
    descriptor = _open_regular_input(path)
    try:
        opaque = bundle.add(descriptor, kind="file", access="read")
    finally:
        os.close(descriptor)
    return f"{CAPABILITY_URI_PREFIX}{opaque}"


def _add_bytes(bundle: CapabilityBundle, data: bytes) -> str:
    descriptor, temporary = tempfile.mkstemp(prefix="notesctl-pasteboard-")
    try:
        os.unlink(temporary)
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(descriptor, view[written:])
        os.lseek(descriptor, 0, os.SEEK_SET)
        opaque = bundle.add(descriptor, kind="file", access="read")
    finally:
        os.close(descriptor)
    return f"{CAPABILITY_URI_PREFIX}{opaque}"


def _add_template_bytes(bundle: CapabilityBundle, data: bytes) -> str:
    """Materialize inert template JSON without attachment-path rewriting."""

    if len(data) > MAX_TEMPLATE_BYTES:
        raise ValueError(
            f"template exceeds the {MAX_TEMPLATE_BYTES}-byte input limit"
        )
    descriptor, temporary = tempfile.mkstemp(prefix="notesctl-template-", suffix=".json")
    try:
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(descriptor, view[written:])
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = -1
        descriptor = _open_regular_input(temporary)
        os.unlink(temporary)
        temporary = ""
        opaque = bundle.add(descriptor, kind="file", access="read")
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if temporary:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
    return f"{CAPABILITY_URI_PREFIX}{opaque}"


def _named_template_capability(
    bundle: CapabilityBundle,
    name: str,
) -> str:
    """Resolve and validate one named template entirely in the caller."""

    source = standard_template() if name == STANDARD_TEMPLATE_NAME else TemplateStore().load(name)
    normalized = validate_template(source)
    # The saved slug is the stable CLI identity even when portable JSON omits
    # its optional display name.
    normalized["name"] = name
    payload = json.dumps(
        normalized,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return _add_template_bytes(bundle, payload)


def _rewrite_nested(
    value: Any, bundle: CapabilityBundle, cache: list[Any] | None = None
) -> Any:
    if isinstance(value, list):
        return [_rewrite_nested(item, bundle, cache) for item in value]
    if not isinstance(value, dict):
        return value
    rewritten = {
        key: _rewrite_nested(item, bundle, cache) for key, item in value.items()
    }
    if rewritten.get("type") == "attachment" and rewritten.get("pasteboard") is True:
        if rewritten.get("file") is not None or rewritten.get("filePath") is not None:
            # Refuse like direct mode, before the clipboard is read. Replacing
            # the named file would hide the conflict from the host.
            raise ValueError(
                "attachment block requires exactly one of non-empty 'file' or "
                "'pasteboard': true"
            )
        rewritten.pop("pasteboard", None)
        frozen = cache if cache is not None else []
        if not frozen:
            frozen.append(read_pasteboard())
        item = frozen[0]
        token = (
            _add_path(bundle, item.file_path)
            if item.file_path
            else _add_bytes(bundle, item.data or b"")
        )
        # The helper derives the UTI from the staged file and refuses any other
        # requested UTI. Pasteboard types such as public.file-url never match,
        # so only a UTI the caller wrote in the block is forwarded.
        rewritten.update({"file": token, "filename": item.filename})
        return rewritten
    if rewritten.get("type") == "attachment" and isinstance(rewritten.get("file"), str):
        source = rewritten["file"]
        rewritten["file"] = _add_path(bundle, source)
        rewritten.setdefault(
            "filename", os.path.basename(os.path.expanduser(source)) or "attachment"
        )
    return rewritten


def _reject_edit_pasteboard(value: Any) -> None:
    """Reject edit pasteboard blocks before creating any input capability."""

    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            stack.extend(item)
            continue
        if not isinstance(item, dict):
            continue
        if item.get("type") == "attachment" and item.get("pasteboard") is True:
            raise ValueError(
                "edit attachment blocks do not support pasteboard input"
            )
        stack.extend(item.values())


def _materialize_json_capability(
    text: str,
    bundle: CapabilityBundle,
    *,
    label: str,
    cache: list[Any] | None = None,
    reject_edit_pasteboard: bool = False,
) -> str:
    value = load_user_json(text, label=label)
    if reject_edit_pasteboard:
        _reject_edit_pasteboard(value)
    value = _rewrite_nested(value, bundle, cache)
    payload = json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    if len(payload) > MAX_JSON_INPUT_BYTES:
        raise ValueError(
            f"{label} exceeds the {MAX_JSON_INPUT_BYTES}-byte limit after normalization"
        )
    descriptor, temporary = tempfile.mkstemp(prefix="notesctl-input-", suffix=".json")
    try:
        os.unlink(temporary)
        view = memoryview(payload)
        written = 0
        while written < len(view):
            written += os.write(descriptor, view[written:])
        os.lseek(descriptor, 0, os.SEEK_SET)
        opaque = bundle.add(descriptor, kind="file", access="read")
    finally:
        os.close(descriptor)
    return f"{CAPABILITY_URI_PREFIX}{opaque}"


def _option(argv: list[str], name: str) -> tuple[int, str, bool] | None:
    for index, item in enumerate(argv):
        if item == name and index + 1 < len(argv):
            return index + 1, argv[index + 1], False
        if item.startswith(name + "="):
            return index, item.split("=", 1)[1], True
    return None


def _replace(argv: list[str], name: str, replacement: str) -> None:
    found = _option(argv, name)
    if found is None:
        return
    index, _value, inline = found
    argv[index] = f"{name}={replacement}" if inline else replacement


def _replace_option(
    argv: list[str],
    old_name: str,
    new_name: str,
    replacement: str,
) -> None:
    found = _option(argv, old_name)
    if found is None:
        return
    index, _value, inline = found
    if inline:
        argv[index] = f"{new_name}={replacement}"
    else:
        argv[index - 1 : index + 1] = [new_name, replacement]


def _remove_all_options(argv: list[str], name: str) -> list[str]:
    """Remove every exact spelling of one value-taking long option."""

    rewritten: list[str] = []
    skip_value = False
    for item in argv:
        if skip_value:
            skip_value = False
            continue
        if item == name:
            skip_value = True
            continue
        if item.startswith(name + "="):
            continue
        rewritten.append(item)
    return rewritten


def plan_explicit_input_files(
    argv: list[str], args: Any
) -> tuple[list[str], CapabilityBundle]:
    """Replace every explicit caller file with an opaque request capability."""

    rewritten = list(argv)
    bundle = CapabilityBundle()
    command = getattr(args, "command", None)
    pasteboard_cache: list[Any] = []
    try:
        json_file_options: tuple[str, ...] = ()
        if command == "compose":
            json_file_options = ("--file",)
        elif command == "edit":
            json_file_options = ("--file", "--blocks-file")
        for option in json_file_options:
            found = _option(rewritten, option)
            if found is None or found[1] == "-":
                continue
            descriptor = _open_regular_input(found[1])
            try:
                data = bytearray()
                while True:
                    chunk = os.read(descriptor, 65536)
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > MAX_JSON_INPUT_BYTES:
                        raise ValueError(
                            f"{command} {option} input exceeds the "
                            f"{MAX_JSON_INPUT_BYTES}-byte limit"
                        )
            finally:
                os.close(descriptor)
            try:
                text = bytes(data).decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError(f"{option} input must be UTF-8") from exc
            token = _materialize_json_capability(
                text,
                bundle,
                label=f"{command} {option} input",
                cache=pasteboard_cache,
                reject_edit_pasteboard=command == "edit",
            )
            _replace(rewritten, option, token)

        for option in ("--blocks", "--operations"):
            found = _option(rewritten, option)
            if found is None:
                continue
            value = load_user_json(found[1], label=option)
            if command == "edit":
                _reject_edit_pasteboard(value)
            value = _rewrite_nested(value, bundle, pasteboard_cache)
            _replace(
                rewritten,
                option,
                json.dumps(
                    value, ensure_ascii=False, separators=(",", ":"), allow_nan=False
                ),
            )

        consumes_document_stdin = False
        if command == "compose":
            consumes_document_stdin = (
                _option(rewritten, "--file") is None
                and _option(rewritten, "--blocks") is None
            )
        elif command == "edit":
            consumes_document_stdin = (
                _option(rewritten, "--file") is None
                and _option(rewritten, "--operations") is None
                and _option(rewritten, "--blocks-file") is None
                and not any(
                    getattr(args, name, None) is not None
                    for name in (
                        "old",
                        "new",
                        "file",
                        "operations",
                        "insert_after",
                        "insert_after_style",
                        "blocks",
                        "blocks_file",
                    )
                )
            )
        if consumes_document_stdin and not sys.stdin.isatty():
            stdin_text = read_bounded_utf8_stream(
                sys.stdin,
                label=f"{command} stdin input",
                max_bytes=MAX_JSON_INPUT_BYTES,
            )
            token = _materialize_json_capability(
                stdin_text,
                bundle,
                label=f"{command} stdin input",
                cache=pasteboard_cache,
                reject_edit_pasteboard=command == "edit",
            )
            rewritten.extend(["--file", token])

        direct_options = {
            "import-markdown": ("--file",),
            "paper": ("--from-svg", "--drawing-json"),
        }.get(command, ())
        for option in direct_options:
            found = _option(rewritten, option)
            if found is not None and found[1] != "-":
                logical_path = found[1]
                _replace(rewritten, option, _add_path(bundle, found[1]))
                if command == "attach" and _option(rewritten, "--filename") is None:
                    rewritten.extend(
                        [
                            "--filename",
                            os.path.basename(os.path.expanduser(logical_path))
                            or "attachment",
                        ]
                    )
        if command == "attach":
            file_sources = [
                item.split("=", 1)[1]
                if item.startswith("--file=")
                else rewritten[index + 1]
                for index, item in enumerate(rewritten)
                if item.startswith("--file=")
                or (item == "--file" and index + 1 < len(rewritten))
            ]
            if file_sources and getattr(args, "from_pasteboard", False):
                raise ValueError(
                    "attach requires exactly one source: --file or --from-pasteboard"
                )
            if file_sources:
                logical_path = file_sources[-1]
                token = _add_path(bundle, logical_path)
                rewritten = _remove_all_options(rewritten, "--file")
                command_index = rewritten.index("attach")
                rewritten[command_index + 1 : command_index + 1] = [
                    "--file",
                    token,
                ]
                if _option(rewritten, "--filename") is None:
                    rewritten.extend(
                        [
                            "--filename",
                            os.path.basename(os.path.expanduser(logical_path))
                            or "attachment",
                        ]
                    )
        if command == "export":
            named_template = _option(rewritten, "--template")
            template_file = _option(rewritten, "--template-file")
            if named_template is not None:
                token = _named_template_capability(bundle, named_template[1])
                _replace_option(
                    rewritten,
                    "--template",
                    "--template-file",
                    token,
                )
            elif template_file is not None and template_file[1] == "-":
                template_text = read_bounded_utf8_stream(
                    sys.stdin,
                    label="template",
                    max_bytes=MAX_TEMPLATE_BYTES,
                )
                # Validate in the caller as well as the consumer, then hand the
                # host only normalized inert JSON. Do not traverse template
                # keys with the compose attachment rewriter.
                normalized = validate_template(
                    load_user_json(template_text, label="template")
                )
                _replace(
                    rewritten,
                    "--template-file",
                    _add_template_bytes(
                        bundle,
                        json.dumps(
                            normalized,
                            ensure_ascii=False,
                            separators=(",", ":"),
                            allow_nan=False,
                        ).encode("utf-8"),
                    ),
                )
            elif template_file is not None:
                _replace(
                    rewritten,
                    "--template-file",
                    _add_path(bundle, template_file[1]),
                )
        if command == "attach" and getattr(args, "from_pasteboard", False):
            if not pasteboard_cache:
                pasteboard_cache.append(read_pasteboard())
            item = pasteboard_cache[0]
            token = (
                _add_path(bundle, item.file_path)
                if item.file_path
                else _add_bytes(bundle, item.data or b"")
            )
            rewritten = [
                item
                for item in rewritten
                if not (
                    item.startswith("--")
                    and "--from-pasteboard".startswith(item)
                )
            ]
            rewritten.extend(["--file", token])
            if _option(rewritten, "--filename") is None:
                rewritten.extend(["--filename", item.filename])
            # Forward only an explicit --uti. The helper derives the type from
            # the staged file, and a pasteboard type (public.file-url,
            # public.utf8-plain-text) would not match it.
        return rewritten, bundle
    except BaseException:
        bundle.close()
        raise
