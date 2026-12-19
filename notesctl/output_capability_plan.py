"""Plan caller-authorized output descriptors before Capability Host dispatch."""

from __future__ import annotations

import json
import os
import re
from pathlib import PurePosixPath
from typing import Any

from .host_capabilities import CAPABILITY_URI_PREFIX, CapabilityBundle
from .output_capabilities import (
    OUTPUT_CAPABILITY_PREFIX,
    authorize_output_directory,
    authorize_output_file,
    finalize_output_receipts,
    link_output_file_parent,
)


def _option(argv: list[str], name: str) -> tuple[int, str, bool] | None:
    for index, item in enumerate(argv):
        if item == name and index + 1 < len(argv):
            return index + 1, argv[index + 1], False
        if item.startswith(name + "="):
            return index, item.split("=", 1)[1], True
    return None


# Same placeholder syntax as template_render._TOKEN_RE.
_TEMPLATE_TOKEN = re.compile(r"\{\{\s*([A-Za-z][A-Za-z0-9]*)\s*\}\}")
_DEFAULT_ASSETS_DIRECTORY = "{{exportStem}}.assets"


def _hosted_template_assets_directory(
    argv: list[str],
    bundle: CapabilityBundle,
) -> str | None:
    """Read ``assets.directory`` from the template this caller hands the host.

    ``_run_in_host`` always passes the template as a capability by now. Argv
    that still names a template some other way yields None.
    """

    from .template_schema import validate_template
    from .template_codec import MAX_TEMPLATE_BYTES

    found = _option(argv, "--template-file")
    if found is None or not found[1].startswith(CAPABILITY_URI_PREFIX):
        return None
    descriptor = bundle.descriptors.get(found[1].removeprefix(CAPABILITY_URI_PREFIX))
    if descriptor is None:
        return None
    payload = os.pread(descriptor, MAX_TEMPLATE_BYTES + 1, 0)
    template = validate_template(json.loads(payload.decode("utf-8")))
    return str(template.get("assets", {}).get("directory") or _DEFAULT_ASSETS_DIRECTORY)


def _fixed_asset_components(pattern: str, export_stem: str) -> tuple[str, ...]:
    """Return the leading folders of an asset path that need no note metadata.

    The renderer fills ``{{exportStem}}`` from the output name, which this
    caller knows; any other placeholder depends on the note, so the fixed part
    stops there.
    """

    if pattern.startswith("~"):
        return ()
    fixed: list[str] = []
    for part in pattern.split("/"):
        if any(match.group(1) != "exportStem" for match in _TEMPLATE_TOKEN.finditer(part)):
            break
        fixed.append(_TEMPLATE_TOKEN.sub(lambda _match: export_stem, part))
    return PurePosixPath("/".join(fixed)).parts if fixed else ()


def _existing_prefix(parent: str, components: tuple[str, ...]) -> tuple[str, ...]:
    """Return the leading ``components`` that already exist below ``parent``."""

    existing: list[str] = []
    current = parent
    for component in components:
        current = os.path.join(current, component)
        try:
            os.lstat(current)
        except FileNotFoundError:
            break
        existing.append(component)
    return tuple(existing)


def _replace(argv: list[str], name: str, replacement: str) -> None:
    found = _option(argv, name)
    if found is None:
        return
    index, _value, inline = found
    argv[index] = f"{name}={replacement}" if inline else replacement


def validate_hosted_output_arguments(args: Any) -> None:
    """Reject every raw output path before protected command dispatch."""

    values = {
        "attachments --export-dir": getattr(args, "export_dir", None),
        "paper --png": getattr(args, "png_out", None),
        "export --output": getattr(args, "output", None),
        "export --assets-dir": getattr(args, "assets_dir", None),
    }
    for label, value in values.items():
        if value is not None and (
            not isinstance(value, str)
            or not value.startswith(OUTPUT_CAPABILITY_PREFIX)
        ):
            raise ValueError(
                f"hosted {label} requires a caller-provided output capability"
            )
    templated = bool(
        getattr(args, "template", None) or getattr(args, "template_file", None)
    )
    sidecar_html = bool(getattr(args, "no_embed_assets", False))
    if (templated or sidecar_html) and getattr(args, "output", None) is not None and getattr(
        args, "assets_dir", None
    ) is None:
        raise ValueError(
            "hosted export output requires an asset directory capability"
        )


def plan_output_destinations(
    argv: list[str],
    args: Any,
    bundle: CapabilityBundle,
) -> list[str]:
    """Replace caller output paths with opaque descriptor-backed destinations."""

    try:
        return _plan_output_destinations(argv, args, bundle)
    except BaseException:
        finalize_output_receipts(bundle.output_receipts, success=False)
        bundle.close()
        raise


def _plan_output_destinations(
    argv: list[str],
    args: Any,
    bundle: CapabilityBundle,
) -> list[str]:

    rewritten = list(argv)
    command = getattr(args, "command", None)
    if command == "attachments":
        found = _option(rewritten, "--export-dir")
        if found is not None:
            token, _display = authorize_output_directory(bundle, found[1], create=True)
            _replace(rewritten, "--export-dir", token)
        return rewritten

    if command == "paper":
        found = _option(rewritten, "--png")
        if found is not None:
            token, _display = authorize_output_file(
                bundle,
                found[1],
                create_parents=True,
            )
            _replace(rewritten, "--png", token)
        return rewritten

    if command != "export":
        return rewritten

    output = _option(rewritten, "--output")
    assets = _option(rewritten, "--assets-dir")
    templated = bool(getattr(args, "template", None) or getattr(args, "template_file", None))
    sidecar_html = bool(getattr(args, "no_embed_assets", False))
    output_display: str | None = None
    if output is not None:
        output_token, output_display = authorize_output_file(
            bundle,
            output[1],
            create_parents=templated,
            substitute=True,
        )
        _replace(rewritten, "--output", output_token)

    if assets is not None:
        assets_token, _display = authorize_output_directory(
            bundle,
            assets[1],
            create=True,
        )
        _replace(rewritten, "--assets-dir", assets_token)
    elif (templated or sidecar_html) and output_display is not None:
        # Templates may derive asset subdirectories from note metadata, while
        # HTML derives exactly <output-stem>.assets. This caller opens the
        # deepest folder of that path that already exists, resolved like the
        # exact file's parent (it may be an alias such as /tmp), so macOS
        # checks the caller's permissions on every existing folder, not the
        # host's. The host walks only the rest with dir_fd operations: folders
        # that did not exist yet, or that come from note metadata. It never
        # resolves the display path.
        parent = os.path.dirname(output_display) or os.curdir
        export_stem = PurePosixPath(output_display).stem
        pattern = (
            _hosted_template_assets_directory(rewritten, bundle)
            if templated
            else f"{export_stem}.assets"
        )
        fixed = _fixed_asset_components(pattern, export_stem) if pattern else ()
        base = _existing_prefix(parent, fixed)
        tree_token, _display = authorize_output_directory(
            bundle,
            os.path.join(parent, *base),
            create=False,
            tree=True,
            resolve=True,
            base="/".join(base),
        )
        if not base:
            link_output_file_parent(bundle, output_token, tree_token)
        rewritten.extend(["--assets-dir", tree_token])
    return rewritten
