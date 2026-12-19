from __future__ import annotations

import errno
import json
import hashlib
import os
import sys
from argparse import Namespace
from pathlib import Path
from urllib.parse import unquote

import pytest

from notesctl import output_capabilities as output_capabilities_mod
from notesctl.host_capabilities import CapabilityBundle, CapabilityError
from notesctl.output_capabilities import (
    HOST_ACTIVE_ENV,
    OUTPUT_CAPABILITY_ENV,
    OutputExistsError,
    OutputTransformationTooLarge,
    authorize_output_directory,
    authorize_output_file,
    finalize_output_receipts,
    output_environment,
    project_output_receipt_size,
    resolve_output_directory,
    resolve_output_file,
    substitute_output_receipts,
    validate_output_metadata,
)
from notesctl.output_capability_plan import plan_output_destinations


def _activate(bundle: CapabilityBundle, monkeypatch) -> None:
    validated = validate_output_metadata(bundle.output_metadata, bundle)
    monkeypatch.setenv(OUTPUT_CAPABILITY_ENV, output_environment(validated))
    monkeypatch.setenv(HOST_ACTIVE_ENV, "1")


@pytest.mark.parametrize("kind", ["regular", "symlink", "fifo"])
def test_hosted_exact_output_rejects_every_existing_destination(tmp_path, kind):
    target = tmp_path / "target"
    if kind == "regular":
        target.write_bytes(b"keep")
    elif kind == "symlink":
        real = tmp_path / "real"
        real.write_bytes(b"keep")
        target.symlink_to(real)
    else:
        os.mkfifo(target)
    bundle = CapabilityBundle()
    try:
        with pytest.raises(OutputExistsError, match="choose a new path") as error:
            authorize_output_file(bundle, str(target), create_parents=False)
        assert error.value.code == "output_exists"
        assert bundle.output_receipts == []
    finally:
        bundle.close()


def test_exact_output_staging_is_unlinked_before_host_write_and_publication(
    tmp_path,
    monkeypatch,
):
    target = tmp_path / "result.md"
    bundle = CapabilityBundle()
    token, _display = authorize_output_file(
        bundle,
        str(target),
        create_parents=False,
        substitute=True,
    )
    assert not list(tmp_path.glob(".notesctl-output-*"))
    _activate(bundle, monkeypatch)
    output = resolve_output_file(token)
    assert output is not None
    try:
        output.write_text(f"published {output.display_path}")
    finally:
        output.close()

    receipt = bundle.output_receipts[0]
    assert "stagingPath" not in receipt
    assert "stagingName" not in receipt
    assert not list(tmp_path.glob(".notesctl-output-*"))
    real_rewrite = output_capabilities_mod._rewrite_staged_text

    def verify_descriptor_only_rewrite(item, receipts):
        assert os.pread(item["stagingFd"], 128, 0).startswith(b"published ")
        assert not list(tmp_path.glob(".notesctl-output-*"))
        return real_rewrite(item, receipts)

    monkeypatch.setattr(
        output_capabilities_mod,
        "_rewrite_staged_text",
        verify_descriptor_only_rewrite,
    )
    finalize_output_receipts(bundle.output_receipts, success=True)
    bundle.close()

    assert target.read_text() == f"published {target}"
    assert not list(tmp_path.glob(".notesctl-output-*"))


@pytest.mark.parametrize("mutation", ["identity", "access", "kind"])
def test_output_file_claim_requires_exact_identity_type_and_write_access(
    tmp_path, mutation
):
    target = tmp_path / "result"
    bundle = CapabilityBundle()
    authorize_output_file(bundle, str(target), create_parents=False)
    claim = bundle.output_metadata[0]
    if mutation == "identity":
        claim["inode"] += 1
    elif mutation == "access":
        transport = next(item for item in bundle.metadata if item["id"] == claim["id"])
        transport["access"] = "read"
    else:
        claim["kind"] = "directory"
    try:
        with pytest.raises(CapabilityError):
            validate_output_metadata(bundle.output_metadata, bundle)
    finally:
        bundle.close()


def test_directory_proof_is_consumed_before_descriptor_is_exposed(
    tmp_path, monkeypatch
):
    destination = tmp_path / "assets"
    bundle = CapabilityBundle()
    token, _display = authorize_output_directory(bundle, str(destination))
    proof = destination / bundle.output_metadata[0]["proofName"]
    assert proof.is_file()

    _activate(bundle, monkeypatch)
    assert not proof.exists()
    output = resolve_output_directory(token)
    assert output is not None
    try:
        written = output.write_file("one.txt", content=b"one")
        assert str(destination) not in written
        assert substitute_output_receipts(
            written.encode(), bundle.output_receipts
        ).decode() == str(destination / "one.txt")
    finally:
        output.close()
        bundle.close()
    assert (destination / "one.txt").read_bytes() == b"one"


def test_json_output_substitution_cannot_change_structure_or_cascade():
    first_placeholder = "/__notesctl_output__/first"
    second_placeholder = "/__notesctl_output__/second"
    hostile_path = (
        '/tmp/evil\" , \"injected\": true, \"x\":\"\\\n\t雪/'
        + second_placeholder
    )
    receipts = [
        {
            "id": "first",
            "displayPath": hostile_path,
            "placeholder": first_placeholder,
        },
        {
            "id": "second",
            "displayPath": "/tmp/second",
            "placeholder": second_placeholder,
        },
    ]
    original = {
        "status": "ok",
        "output": first_placeholder,
        "nested": [
            {"asset": first_placeholder + "/asset.png"},
            {"object": {first_placeholder: first_placeholder}},
            "prefix:" + second_placeholder + ":suffix",
            "/__notesctl_output__/firsx",
        ],
        first_placeholder: "schema-key",
    }

    rewritten = json.loads(
        substitute_output_receipts(
            json.dumps(original, ensure_ascii=False).encode(),
            receipts,
            json_mode=True,
        )
    )

    assert set(rewritten) == {"status", "output", "nested", first_placeholder}
    assert "injected" not in rewritten
    assert rewritten["output"] == hostile_path
    assert rewritten["nested"] == [
        {"asset": hostile_path + "/asset.png"},
        {"object": {first_placeholder: hostile_path}},
        "prefix:/tmp/second:suffix",
        "/__notesctl_output__/firsx",
    ]
    assert rewritten[first_placeholder] == "schema-key"
    assert second_placeholder in rewritten["output"]


@pytest.mark.parametrize(
    "payload",
    [
        b'{"output":',
        b'{"output":"\xff"}',
        b'{"output":"/__notesctl_output__/one","value":NaN}',
        b'{"output":"/__notesctl_output__/one","value":Infinity}',
        b'{"output":"/__notesctl_output__/one","value":-Infinity}',
    ],
)
def test_json_output_substitution_fails_closed_on_malformed_payload(payload):
    with pytest.raises(CapabilityError, match="not valid JSON"):
        substitute_output_receipts(
            payload,
            [{"id": "one", "displayPath": "/tmp/result"}],
            json_mode=True,
        )


def test_json_output_budget_includes_escaping_and_structural_overhead(monkeypatch):
    placeholder = "/__notesctl_output__/one"
    receipts = [
        {
            "id": "one",
            "displayPath": '/tmp/quote"\\\n\t雪',
            "placeholder": placeholder,
        }
    ]
    payload = json.dumps(
        {"output": placeholder, "nested": [[placeholder], {"path": placeholder}]},
        separators=(",", ":"),
    ).encode()
    transformed = substitute_output_receipts(payload, receipts, json_mode=True)
    assert project_output_receipt_size(payload, receipts, json_mode=True) == len(
        transformed
    )

    monkeypatch.setattr(
        json,
        "JSONEncoder",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("serialization started before the budget check")
        ),
    )
    with pytest.raises(OutputTransformationTooLarge):
        substitute_output_receipts(
            payload,
            receipts,
            json_mode=True,
            max_bytes=len(transformed) - 1,
        )


def test_plain_output_substitution_is_simultaneous_and_budgeted():
    first = "/__notesctl_output__/first"
    second = "/__notesctl_output__/second"
    receipts = [
        {"id": "first", "displayPath": "/tmp/" + second, "placeholder": first},
        {"id": "second", "displayPath": "/tmp/second", "placeholder": second},
    ]
    expected = ("/tmp/" + second + " /tmp/second").encode()

    assert project_output_receipt_size(f"{first} {second}".encode(), receipts) == len(
        expected
    )
    assert substitute_output_receipts(f"{first} {second}".encode(), receipts) == expected
    with pytest.raises(OutputTransformationTooLarge):
        substitute_output_receipts(
            f"{first} {second}".encode(),
            receipts,
            max_bytes=len(expected) - 1,
        )


def test_empty_json_output_stream_remains_empty_at_zero_budget():
    assert substitute_output_receipts(b"", [], json_mode=True, max_bytes=0) == b""


def test_directory_output_rejects_traversal_and_disambiguates_same_run_names(
    tmp_path, monkeypatch
):
    destination = tmp_path / "assets"
    bundle = CapabilityBundle()
    token, _display = authorize_output_directory(bundle, str(destination))
    _activate(bundle, monkeypatch)
    output = resolve_output_directory(token)
    assert output is not None
    try:
        with pytest.raises(CapabilityError, match="safe path component"):
            output.write_file("../escape", content=b"bad")
        first = output.write_file("same.txt", content=b"first")
        second = output.write_file("same.txt", content=b"second")
    finally:
        output.close()
        bundle.close()
    assert substitute_output_receipts(first.encode(), bundle.output_receipts).decode() == str(
        destination / "same.txt"
    )
    assert substitute_output_receipts(second.encode(), bundle.output_receipts).decode() == str(
        destination / "same-2.txt"
    )
    assert not (tmp_path / "escape").exists()


@pytest.mark.parametrize("kind", ["regular", "symlink", "fifo"])
def test_hosted_directory_fixed_name_rejects_every_existing_destination(
    tmp_path, monkeypatch, kind
):
    destination = tmp_path / "assets"
    destination.mkdir()
    target = destination / "asset.bin"
    if kind == "regular":
        target.write_bytes(b"keep")
    elif kind == "symlink":
        outside = tmp_path / "outside"
        outside.write_bytes(b"keep")
        target.symlink_to(outside)
    else:
        os.mkfifo(target)
    bundle = CapabilityBundle()
    token, _display = authorize_output_directory(bundle, str(destination))
    _activate(bundle, monkeypatch)
    output = resolve_output_directory(token)
    assert output is not None
    try:
        with pytest.raises(OutputExistsError) as error:
            output.write_file("asset.bin", content=b"replace", reserve=False)
        assert error.value.code == "output_exists"
    finally:
        output.close()
        bundle.close()
    if kind == "regular":
        assert target.read_bytes() == b"keep"
    elif kind == "symlink":
        assert outside.read_bytes() == b"keep"


def test_partial_directory_write_leaves_only_visible_directory_residue(
    tmp_path, monkeypatch
):
    class ExplodingSource:
        calls = 0

        def read(self, _size=-1):
            self.calls += 1
            if self.calls == 1:
                return b"partial"
            raise OSError("source failed")

    destination = tmp_path / "assets"
    bundle = CapabilityBundle()
    token, _display = authorize_output_directory(bundle, str(destination))
    _activate(bundle, monkeypatch)
    output = resolve_output_directory(token)
    assert output is not None
    try:
        with pytest.raises(OSError, match="source failed"):
            output.write_file("asset.bin", source=ExplodingSource())
    finally:
        output.close()
        bundle.close()
        finalize_output_receipts(bundle.output_receipts, success=False)
    assert destination.is_dir()
    assert list(destination.iterdir()) == []
    assert not list(destination.glob(".notesctl-output-*"))


def test_raw_hosted_output_paths_are_rejected_before_open(tmp_path, monkeypatch):
    monkeypatch.setenv(HOST_ACTIVE_ENV, "1")
    monkeypatch.setenv(OUTPUT_CAPABILITY_ENV, "{}")
    with pytest.raises(CapabilityError, match="caller-provided output capability"):
        resolve_output_file(str(tmp_path / "raw.md"))
    with pytest.raises(CapabilityError, match="caller-provided output capability"):
        resolve_output_directory(str(tmp_path / "raw-assets"))


def test_failed_created_exact_output_cleanup_is_identity_guarded(tmp_path):
    target = tmp_path / "created"
    bundle = CapabilityBundle()
    authorize_output_file(bundle, str(target), create_parents=False)
    receipts = [dict(bundle.output_receipts[0])]
    bundle.close()
    finalize_output_receipts(receipts, success=False)
    assert not target.exists()

    bundle = CapabilityBundle()
    authorize_output_file(bundle, str(target), create_parents=False)
    receipts = [dict(bundle.output_receipts[0])]
    bundle.close()
    target.write_bytes(b"replacement")
    finalize_output_receipts(receipts, success=False)
    assert target.read_bytes() == b"replacement"


def test_exact_output_publication_records_the_cloned_inode(tmp_path, monkeypatch):
    target = tmp_path / "created.md"
    bundle = CapabilityBundle()
    token, _display = authorize_output_file(
        bundle,
        str(target),
        create_parents=False,
        substitute=True,
    )
    _activate(bundle, monkeypatch)
    output = resolve_output_file(token)
    assert output is not None
    try:
        output.write_text(f"asset: {output.display_path}/asset.png")
    finally:
        output.close()
    staged_identity = (
        bundle.output_receipts[0]["stagingDevice"],
        bundle.output_receipts[0]["stagingInode"],
    )
    assert not target.exists()
    finalize_output_receipts(bundle.output_receipts, success=True)
    bundle.close()
    published_identity = (target.stat().st_dev, target.stat().st_ino)
    assert published_identity != staged_identity
    assert published_identity == (
        bundle.output_receipts[0]["publishedDevice"],
        bundle.output_receipts[0]["publishedInode"],
    )
    assert target.read_text() == f"asset: {target}/asset.png"


def test_success_preserves_caller_created_empty_output_directory(tmp_path):
    destination = tmp_path / "nested" / "assets"
    bundle = CapabilityBundle()
    authorize_output_directory(bundle, str(destination), create=True)
    validate_output_metadata(bundle.output_metadata, bundle)
    finalize_output_receipts(bundle.output_receipts, success=True)
    bundle.close()
    assert destination.is_dir()


def test_hosted_directory_creation_resolves_symlinked_existing_ancestor(tmp_path):
    real_parent = tmp_path / "real"
    real_parent.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real_parent, target_is_directory=True)
    destination = alias / "nested" / "assets"
    bundle = CapabilityBundle()
    _token, display = authorize_output_directory(bundle, str(destination), create=True)
    validate_output_metadata(bundle.output_metadata, bundle)
    finalize_output_receipts(bundle.output_receipts, success=True)
    bundle.close()

    assert display == str(destination)
    assert (real_parent / "nested" / "assets").is_dir()


def test_hosted_directory_rejects_symlink_destination(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    destination = tmp_path / "assets"
    destination.symlink_to(real, target_is_directory=True)
    bundle = CapabilityBundle()
    try:
        with pytest.raises(ValueError, match="non-symlink directory"):
            authorize_output_directory(bundle, str(destination), create=True)
    finally:
        bundle.close()


@pytest.fixture
def portable_publication(monkeypatch):
    """Publish by exclusive copy where fclonefileat is unavailable (Linux CI)."""

    if sys.platform == "darwin":
        return

    def publish(source_fd, directory_fd, destination):
        descriptor = os.open(
            destination,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=directory_fd,
        )
        try:
            offset = 0
            while chunk := os.pread(source_fd, 65536, offset):
                os.write(descriptor, chunk)
                offset += len(chunk)
            info = os.fstat(descriptor)
        finally:
            os.close(descriptor)
        return info.st_dev, info.st_ino

    monkeypatch.setattr(output_capabilities_mod, "_clone_file_no_replace", publish)


@pytest.mark.parametrize("create_parents", [False, True])
def test_hosted_exact_output_resolves_a_symlinked_parent(
    tmp_path, monkeypatch, portable_publication, create_parents
):
    # macOS spells /tmp and $TMPDIR through /private aliases.
    real = tmp_path / "private_tmp"
    real.mkdir()
    alias = tmp_path / "tmp"
    alias.symlink_to(real, target_is_directory=True)
    parent = alias / "new" if create_parents else alias
    target = parent / "note.md"
    bundle = CapabilityBundle()
    token, display = authorize_output_file(
        bundle,
        str(target),
        create_parents=create_parents,
        substitute=True,
    )
    receipt = bundle.output_receipts[0]
    assert display == receipt["displayPath"] == str(target)
    assert receipt["parentPath"] == os.path.realpath(parent)
    _activate(bundle, monkeypatch)
    output = resolve_output_file(token)
    assert output is not None
    try:
        output.write_text(f"published {output.display_path}")
    finally:
        output.close()

    finalize_output_receipts(bundle.output_receipts, success=True)
    bundle.close()

    published = Path(os.path.realpath(parent)) / "note.md"
    assert published.read_text() == f"published {target}"
    assert alias.is_symlink()


def test_hosted_templated_output_tree_resolves_a_symlinked_parent(
    tmp_path, monkeypatch, portable_publication
):
    real = tmp_path / "private_tmp"
    real.mkdir()
    alias = tmp_path / "tmp"
    alias.symlink_to(real, target_is_directory=True)
    target = alias / "note.md"
    bundle = CapabilityBundle()
    rewritten = plan_output_destinations(
        ["export", "--note", "42", "--template", "editorial", "--output", str(target)],
        Namespace(command="export", template="editorial", template_file=None),
        bundle,
    )
    output_token = rewritten[rewritten.index("--output") + 1]
    directory = bundle.output_receipts[1]
    assert bundle.output_metadata[1]["tree"] is True
    assert directory["displayPath"] == str(alias)
    assert directory["directoryPath"] == str(real)
    assert not any("directoryPath" in item for item in bundle.output_metadata)
    _activate(bundle, monkeypatch)
    output = resolve_output_file(output_token)
    assert output is not None
    try:
        output.write_text(f"asset: {output.display_path}.assets/one.png")
    finally:
        output.close()

    finalize_output_receipts(bundle.output_receipts, success=True)
    bundle.close()

    assert (real / "note.md").read_text() == f"asset: {target}.assets/one.png"


def test_hosted_exact_output_under_symlinked_parent_refuses_symlink_name(tmp_path):
    real = tmp_path / "private_tmp"
    real.mkdir()
    alias = tmp_path / "tmp"
    alias.symlink_to(real, target_is_directory=True)
    outside = tmp_path / "outside.md"
    (real / "note.md").symlink_to(outside)
    bundle = CapabilityBundle()
    try:
        with pytest.raises(OutputExistsError, match="choose a new path"):
            authorize_output_file(
                bundle,
                str(alias / "note.md"),
                create_parents=True,
                substitute=True,
            )
        assert bundle.output_receipts == []
    finally:
        bundle.close()
    assert not outside.exists()
    assert (real / "note.md").is_symlink()


def test_output_parent_creation_failure_is_a_clean_error(tmp_path, monkeypatch):
    real_mkdir = os.mkdir

    def refuse_owned_directories(path, mode=0o777, *, dir_fd=None):
        if dir_fd is None:
            return real_mkdir(path, mode)
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), path)

    monkeypatch.setattr(output_capabilities_mod.os, "mkdir", refuse_owned_directories)
    target = tmp_path / "locked" / "drawing.png"
    bundle = CapabilityBundle()
    try:
        with pytest.raises(ValueError, match="could not create output directory") as error:
            authorize_output_file(bundle, str(target), create_parents=True)
        assert str(target.parent) in str(error.value)
        assert bundle.output_receipts == []
    finally:
        bundle.close()
    assert not target.parent.exists()


def test_templated_output_authorizes_exact_file_and_implicit_assets_tree(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    bundle = CapabilityBundle()
    rewritten = plan_output_destinations(
        ["export", "--note", "42", "--template", "editorial", "--output", "nested/note.md"],
        Namespace(command="export", template="editorial", template_file=None),
        bundle,
    )
    try:
        output_index = rewritten.index("--output") + 1
        assets_index = rewritten.index("--assets-dir") + 1
        assert rewritten[output_index].startswith("notesctl-output-capability:")
        assert rewritten[assets_index].startswith("notesctl-output-capability:")
        assert bundle.output_receipts[0]["displayPath"] == str(
            tmp_path / "nested/note.md"
        )
        directory = bundle.output_receipts[1]
        assert directory["displayPath"] == str(tmp_path / "nested")
        assert bundle.output_metadata[1]["tree"] is True
        assert all(
            "displayPath" not in item and "createdPaths" not in item
            for item in bundle.output_metadata
        )
    finally:
        finalize_output_receipts(bundle.output_receipts, success=False)
        bundle.close()


def test_implicit_assets_directory_keeps_exact_output_stem_and_client_paths(
    tmp_path, monkeypatch
):
    from notesctl.template_render import render_template_export
    from tests.test_template_render import StubStore, note, template

    source = tmp_path / "source.png"
    source.write_bytes(b"png")
    attachment = {
        "id": 11,
        "identifier": "IMAGE",
        "kind": "image",
        "uti": "public.png",
        "filename": "source.png",
        "paths": [str(source)],
    }
    blocks = [
        {
            "style": "body",
            "text": "\ufffc",
            "runs": [
                {
                    "text": "[attachment]",
                    "attachmentMarker": True,
                    "attachmentIdentifier": "IMAGE",
                    "attachmentUti": "public.png",
                }
            ],
        }
    ]
    destination = tmp_path / "my export.md"
    bundle = CapabilityBundle()
    rewritten = plan_output_destinations(
        [
            "export",
            "--note",
            "42",
            "--template",
            "editorial",
            "--output",
            str(destination),
        ],
        Namespace(command="export", template="editorial", template_file=None),
        bundle,
    )
    _activate(bundle, monkeypatch)
    output_token = rewritten[rewritten.index("--output") + 1]
    assets_token = rewritten[rewritten.index("--assets-dir") + 1]
    result = render_template_export(
        StubStore(),
        [note(blocks=blocks, attachments=[attachment])],
        template(),
        output_path=output_token,
        assets_dir=assets_token,
    )
    assert "my%20export.assets/source-" in result["markdown"]
    assert str(tmp_path) not in json.dumps(result)

    finalize_output_receipts(bundle.output_receipts, success=True)
    rendered_result = json.loads(
        substitute_output_receipts(
            json.dumps(result).encode(),
            bundle.output_receipts,
        )
    )
    bundle.close()
    copied = Path(rendered_result["assets"][0])
    assert copied.parent == tmp_path / "my export.assets"
    assert copied.read_bytes() == b"png"
    assert destination.read_text() == rendered_result["markdown"]
    assert "/__notesctl_output__/" not in destination.read_text()


def test_explicit_assets_directory_keeps_relative_client_paths(
    tmp_path, monkeypatch
):
    from notesctl.template_render import render_template_export
    from tests.test_template_render import StubStore, note, template

    source = tmp_path / "source.png"
    source.write_bytes(b"png")
    attachment = {
        "id": 11,
        "identifier": "IMAGE",
        "kind": "image",
        "uti": "public.png",
        "filename": "source.png",
        "paths": [str(source)],
    }
    blocks = [
        {
            "style": "body",
            "text": "\ufffc",
            "runs": [
                {
                    "text": "[attachment]",
                    "attachmentMarker": True,
                    "attachmentIdentifier": "IMAGE",
                    "attachmentUti": "public.png",
                }
            ],
        }
    ]
    destination = tmp_path / "published" / "my export.md"
    assets = tmp_path / "published" / "assets (QA)"
    bundle = CapabilityBundle()
    rewritten = plan_output_destinations(
        [
            "export",
            "--note",
            "42",
            "--template",
            "editorial",
            "--output",
            str(destination),
            "--assets-dir",
            str(assets),
        ],
        Namespace(command="export", template="editorial", template_file=None),
        bundle,
    )
    _activate(bundle, monkeypatch)
    output_token = rewritten[rewritten.index("--output") + 1]
    assets_token = rewritten[rewritten.index("--assets-dir") + 1]
    result = render_template_export(
        StubStore(),
        [note(blocks=blocks, attachments=[attachment])],
        template(),
        output_path=output_token,
        assets_dir=assets_token,
    )
    assert str(tmp_path) not in json.dumps(result)

    rendered_result = json.loads(
        substitute_output_receipts(
            json.dumps(result).encode(),
            bundle.output_receipts,
        )
    )
    receipt_ids = [item["id"] for item in bundle.output_receipts]
    finalize_output_receipts(bundle.output_receipts, success=True)
    bundle.close()

    copied = Path(rendered_result["assets"][0])
    markdown = destination.read_text()
    link = markdown.split("](", 1)[1].split(")", 1)[0]
    assert rendered_result["output"] == str(destination)
    assert copied.is_absolute()
    assert copied.parent == assets
    assert copied.read_bytes() == b"png"
    assert "assets%20%28QA%29/source-" in markdown
    assert (destination.parent / unquote(link)).resolve() == copied.resolve()
    assert (destination.parent / unquote(link)).is_file()
    assert markdown == rendered_result["markdown"]
    assert "/__notesctl_output__/" not in markdown
    assert all(capability_id not in markdown for capability_id in receipt_ids)
    assert all(
        capability_id not in json.dumps(rendered_result)
        for capability_id in receipt_ids
    )


@pytest.mark.parametrize("explicit_assets", [False, True])
def test_hosted_absolute_asset_links_are_percent_encoded_like_direct_mode(
    tmp_path, monkeypatch, explicit_assets
):
    from urllib.parse import quote

    from notesctl.template_render import render_template_export
    from tests.test_template_render import StubStore, note, template

    source = tmp_path / "source.png"
    source.write_bytes(b"png")
    attachment = {
        "id": 11,
        "identifier": "IMAGE",
        "kind": "image",
        "uti": "public.png",
        "filename": "source.png",
        "paths": [str(source)],
    }
    folder = tmp_path / "Mobile Documents" / "Export (QA)"
    folder.mkdir(parents=True)
    destination = folder / "notes.md"
    argv = ["export", "--note", "42", "--template", "editorial", "--output", str(destination)]
    if explicit_assets:
        argv += ["--assets-dir", str(folder / "assets")]
    bundle = CapabilityBundle()
    rewritten = plan_output_destinations(
        argv,
        Namespace(command="export", template="editorial", template_file=None),
        bundle,
    )
    _activate(bundle, monkeypatch)
    result = render_template_export(
        StubStore(),
        [note(blocks=[], attachments=[attachment])],
        template(assets={"mode": "copy", "pathStyle": "absolute"}),
        output_path=rewritten[rewritten.index("--output") + 1],
        assets_dir=rewritten[rewritten.index("--assets-dir") + 1],
    )
    rendered_result = json.loads(
        substitute_output_receipts(json.dumps(result).encode(), bundle.output_receipts)
    )
    finalize_output_receipts(bundle.output_receipts, success=True)
    bundle.close()

    copied = Path(rendered_result["assets"][0])
    link = destination.read_text().split("](", 1)[1].split(")", 1)[0]
    assert copied.read_bytes() == b"png"
    # Direct mode renders absolute asset paths with this exact quoting.
    assert link == quote(str(copied), safe="/._~-:")
    assert Path(unquote(link)) == copied


def test_hosted_template_fixed_asset_collision_returns_output_exists(
    tmp_path,
    monkeypatch,
):
    from notesctl.template_render import render_template_export
    from tests.test_template_render import StubStore, note, template

    source = tmp_path / "source.png"
    source.write_bytes(b"new")
    attachment = {
        "id": 11,
        "identifier": "IMAGE",
        "kind": "image",
        "uti": "public.png",
        "filename": "source.png",
        "paths": [str(source)],
    }
    destination = tmp_path / "collision.md"
    assets = tmp_path / "collision.assets"
    assets.mkdir()
    digest = hashlib.sha256(b"NOTE-1|IMAGE|11|source.png").hexdigest()[:8]
    existing = assets / f"source-{digest}.png"
    existing.write_bytes(b"existing")
    bundle = CapabilityBundle()
    rewritten = plan_output_destinations(
        [
            "export",
            "--note",
            "42",
            "--template",
            "editorial",
            "--output",
            str(destination),
        ],
        Namespace(command="export", template="editorial", template_file=None),
        bundle,
    )
    _activate(bundle, monkeypatch)
    output_token = rewritten[rewritten.index("--output") + 1]
    assets_token = rewritten[rewritten.index("--assets-dir") + 1]
    try:
        with pytest.raises(OutputExistsError) as error:
            render_template_export(
                StubStore(),
                [note(blocks=[], attachments=[attachment])],
                template(),
                output_path=output_token,
                assets_dir=assets_token,
            )
        assert error.value.code == "output_exists"
    finally:
        finalize_output_receipts(bundle.output_receipts, success=False)
        bundle.close()

    assert existing.read_bytes() == b"existing"
    assert not destination.exists()


def test_nonembedded_html_authorizes_exact_output_and_default_sidecar_tree(
    tmp_path,
    monkeypatch,
):
    monkeypatch.chdir(tmp_path)
    bundle = CapabilityBundle()
    rewritten = plan_output_destinations(
        [
            "export",
            "--note",
            "42",
            "--export-format",
            "html",
            "--no-embed-assets",
            "--output",
            "my export.html",
        ],
        Namespace(
            command="export",
            template=None,
            template_file=None,
            no_embed_assets=True,
        ),
        bundle,
    )
    try:
        output_token = rewritten[rewritten.index("--output") + 1]
        assets_token = rewritten[rewritten.index("--assets-dir") + 1]
        assert output_token.startswith("notesctl-output-capability:")
        assert assets_token.startswith("notesctl-output-capability:")
        assert bundle.output_receipts[0]["displayPath"] == str(
            tmp_path / "my export.html"
        )
        assert bundle.output_receipts[1]["displayPath"] == str(tmp_path)
        assert bundle.output_metadata[1]["tree"] is True
        assert bundle.output_metadata[0]["parentId"] == bundle.output_metadata[1]["id"]
    finally:
        finalize_output_receipts(bundle.output_receipts, success=False)
        bundle.close()


def test_hosted_default_html_sidecar_preserves_literal_dot_slash_and_asset_link(
    tmp_path,
    monkeypatch,
    capsys,
):
    from notesctl import cli

    source = tmp_path / "photo.png"
    source.write_bytes(b"photo")
    note = {
        "id": 42,
        "title": "Hosted",
        "blocks": [
            {"style": "body", "text": "Run ./install.sh and ./script/check"},
            _hosted_html_marker("PHOTO", "public.png"),
        ],
        "attachments": [
            {
                "id": 1,
                "identifier": "PHOTO",
                "kind": "image",
                "uti": "public.png",
                "filename": source.name,
                "assetPaths": [str(source)],
                "paths": [str(source)],
            }
        ],
    }

    class Store:
        def get_note(self, _identifier):
            return note

    destination = tmp_path / "guide.html"
    original_argv = [
        "--json",
        "export",
        "--note",
        "42",
        "--export-format",
        "html",
        "--no-embed-assets",
        "--output",
        str(destination),
    ]
    bundle = CapabilityBundle()
    rewritten = plan_output_destinations(
        original_argv,
        Namespace(
            command="export",
            template=None,
            template_file=None,
            no_embed_assets=True,
        ),
        bundle,
    )
    receipt_ids = [item["id"] for item in bundle.output_receipts]
    finalized = False
    try:
        _activate(bundle, monkeypatch)
        args = cli.build_parser().parse_args(rewritten)
        cli._prepare_export_template(args)
        assert cli.run_export(Store(), args) == 0
        transformed_receipt = json.loads(
            substitute_output_receipts(
                capsys.readouterr().out.encode(),
                bundle.output_receipts,
                json_mode=True,
            )
        )
        finalize_output_receipts(bundle.output_receipts, success=True)
        finalized = True
    finally:
        if not finalized:
            finalize_output_receipts(bundle.output_receipts, success=False)
        bundle.close()

    rendered = destination.read_text()
    assert transformed_receipt["output"] == str(destination)
    assert "Run ./install.sh and ./script/check" in rendered
    assert 'src="guide.assets/photo.png"' in rendered
    assert (tmp_path / "guide.assets" / "photo.png").read_bytes() == b"photo"
    assert "/__notesctl_output__/" not in rendered
    assert ".notesctl-output-" not in rendered
    assert all(capability_id not in rendered for capability_id in receipt_ids)


def test_hosted_html_output_race_preserves_winner_and_inspectable_sidecar_residue(
    tmp_path,
    monkeypatch,
):
    from notesctl import cli

    source = tmp_path / "photo.png"
    source.write_bytes(b"new-photo")
    destination = tmp_path / "guide.html"
    sidecar = tmp_path / "guide.assets"
    sidecar.mkdir()
    existing_asset = sidecar / "photo.png"
    existing_asset.write_bytes(b"pre-existing")
    note = {
        "id": 42,
        "title": "Hosted",
        "blocks": [_hosted_html_marker("PHOTO", "public.png")],
        "attachments": [
            {
                "id": 1,
                "identifier": "PHOTO",
                "kind": "image",
                "uti": "public.png",
                "filename": source.name,
                "assetPaths": [str(source)],
                "paths": [str(source)],
            }
        ],
    }

    class Store:
        def get_note(self, _identifier):
            return note

    argv = [
        "export",
        "--note",
        "42",
        "--export-format",
        "html",
        "--no-embed-assets",
        "--output",
        str(destination),
    ]
    bundle = CapabilityBundle()
    rewritten = plan_output_destinations(
        argv,
        Namespace(
            command="export",
            template=None,
            template_file=None,
            no_embed_assets=True,
        ),
        bundle,
    )
    _activate(bundle, monkeypatch)
    args = cli.build_parser().parse_args(rewritten)
    cli._prepare_export_template(args)
    assert cli.run_export(Store(), args) == 0

    transaction_asset = sidecar / "photo-2.png"
    assert transaction_asset.read_bytes() == b"new-photo"
    destination.write_bytes(b"concurrent-winner")
    with pytest.raises(OutputExistsError) as error:
        finalize_output_receipts(bundle.output_receipts, success=True)
    assert error.value.code == "output_exists"

    assert destination.read_bytes() == b"concurrent-winner"
    assert existing_asset.read_bytes() == b"pre-existing"
    assert transaction_asset.read_bytes() == b"new-photo"
    assert sorted(path.name for path in sidecar.iterdir()) == [
        "photo-2.png",
        "photo.png",
    ]
    assert not list(tmp_path.glob(".notesctl-output-*"))
    assert not list(tmp_path.glob(".notesctl-output-journal-*"))
    assert not list(tmp_path.glob(".notesctl-write-proof-*"))
    finalize_output_receipts(bundle.output_receipts, success=False)
    bundle.close()


def _hosted_html_marker(identifier: str, uti: str) -> dict:
    return {
        "style": "body",
        "text": "\ufffc",
        "runs": [
            {
                "text": "[attachment]",
                "attachmentMarker": True,
                "attachmentIdentifier": identifier,
                "attachmentUti": uti,
            }
        ],
    }


def test_hosted_nonembedded_html_materializes_explicit_sidecar_without_leaks(
    tmp_path,
    monkeypatch,
    capsys,
):
    from notesctl import cli
    from notesctl import html_export as html_export_mod
    from notesctl import pencilkit

    published = tmp_path / "published"
    published.mkdir()
    notes_root = tmp_path / "Library" / "Group Containers" / "Notes"
    notes_root.mkdir(parents=True)
    photo = notes_root / "photo one.png"
    preview = notes_root / "Card Preview.png"
    photo.write_bytes(b"photo")
    preview.write_bytes(b"preview")
    note = {
        "id": 42,
        "title": "Hosted",
        "blocks": [
            _hosted_html_marker("PHOTO", "public.png"),
            _hosted_html_marker("DRAWING", "com.apple.drawing.2"),
            _hosted_html_marker("CARD", "public.url"),
        ],
        "attachments": [
            {
                "id": 1,
                "identifier": "PHOTO",
                "kind": "image",
                "uti": "public.png",
                "filename": photo.name,
                "assetPaths": [str(photo)],
                "paths": [str(photo)],
            },
            {
                "id": 2,
                "identifier": "DRAWING",
                "kind": "drawing",
                "uti": "com.apple.drawing.2",
                "filename": "Sketch",
                "assetPaths": [],
                "paths": [],
            },
            {
                "id": 3,
                "identifier": "CARD",
                "kind": "url",
                "uti": "public.url",
                "title": "Card",
                "url": "https://example.com/card",
                "assetPaths": [],
                "paths": [str(preview)],
                "previewPath": str(preview),
            },
        ],
    }

    class Store:
        def get_note(self, _identifier):
            return note

        def attachment_mergeable_data(self, _attachment_id):
            return b"drawing"

    monkeypatch.setattr(pencilkit, "decode_blob", lambda _blob: {})
    monkeypatch.setattr(
        html_export_mod,
        "drawing_to_svg",
        lambda _drawing: '<svg xmlns="http://www.w3.org/2000/svg"><path/></svg>',
    )
    destination = published / "my export.html"
    assets = published / "assets (QA)"
    original_argv = [
        "--json",
        "export",
        "--note",
        "42",
        "--export-format",
        "html",
        "--no-embed-assets",
        "--output",
        str(destination),
        "--assets-dir",
        str(assets),
    ]
    bundle = CapabilityBundle()
    rewritten = plan_output_destinations(
        original_argv,
        Namespace(
            command="export",
            template=None,
            template_file=None,
            no_embed_assets=True,
        ),
        bundle,
    )
    receipt_ids = [item["id"] for item in bundle.output_receipts]
    try:
        _activate(bundle, monkeypatch)
        args = cli.build_parser().parse_args(rewritten)
        cli._prepare_export_template(args)
        assert cli.run_export(Store(), args) == 0
        transformed_receipt = json.loads(
            substitute_output_receipts(
                capsys.readouterr().out.encode(),
                bundle.output_receipts,
                json_mode=True,
            )
        )
        finalize_output_receipts(bundle.output_receipts, success=True)
    finally:
        bundle.close()

    rendered = destination.read_text()
    assert transformed_receipt == {
        "format": "html",
        "count": 1,
        "output": str(destination),
    }
    assert 'src="assets%20%28QA%29/photo%20one.png"' in rendered
    assert 'src="assets%20%28QA%29/Sketch.svg"' in rendered
    assert 'src="assets%20%28QA%29/Card%20Preview.png"' in rendered
    assert (assets / "photo one.png").read_bytes() == b"photo"
    assert (assets / "Sketch.svg").read_text().startswith("<svg")
    assert (assets / "Card Preview.png").read_bytes() == b"preview"
    assert str(notes_root) not in rendered
    assert "file:" not in rendered
    assert "/__notesctl_output__/" not in rendered
    assert all(capability_id not in rendered for capability_id in receipt_ids)
    assert all(
        capability_id not in json.dumps(transformed_receipt)
        for capability_id in receipt_ids
    )


def test_hosted_html_output_failure_leaves_inspectable_sidecar_residue(
    tmp_path,
    monkeypatch,
):
    from notesctl import cli

    source = tmp_path / "photo.png"
    source.write_bytes(b"photo")
    destination = tmp_path / "failed.html"
    note = {
        "id": 42,
        "title": "Failure",
        "blocks": [_hosted_html_marker("PHOTO", "public.png")],
        "attachments": [
            {
                "id": 1,
                "identifier": "PHOTO",
                "kind": "image",
                "uti": "public.png",
                "filename": source.name,
                "assetPaths": [str(source)],
                "paths": [str(source)],
            }
        ],
    }

    class Store:
        def get_note(self, _identifier):
            return note

    original_argv = [
        "export",
        "--note",
        "42",
        "--export-format",
        "html",
        "--no-embed-assets",
        "--output",
        str(destination),
    ]
    bundle = CapabilityBundle()
    rewritten = plan_output_destinations(
        original_argv,
        Namespace(
            command="export",
            template=None,
            template_file=None,
            no_embed_assets=True,
        ),
        bundle,
    )
    try:
        _activate(bundle, monkeypatch)
        args = cli.build_parser().parse_args(rewritten)
        cli._prepare_export_template(args)
        monkeypatch.setattr(
            cli,
            "write_output_text",
            lambda *_args: (_ for _ in ()).throw(OSError("output failed")),
        )
        with pytest.raises(OSError, match="output failed"):
            cli.run_export(Store(), args)
        finalize_output_receipts(bundle.output_receipts, success=False)
    finally:
        bundle.close()

    assert not destination.exists()
    sidecar = tmp_path / "failed.assets"
    assert sidecar.is_dir()
    assert (sidecar / "photo.png").read_bytes() == b"photo"
    assert not list(tmp_path.glob(".notesctl-output-*"))
    assert not list(tmp_path.glob(".notesctl-write-proof-*"))


def test_output_environment_rejects_fd_identity_mismatch(tmp_path, monkeypatch):
    first = tmp_path / "first"
    second = tmp_path / "second"
    bundle = CapabilityBundle()
    token, _display = authorize_output_file(bundle, str(first), create_parents=False)
    validated = validate_output_metadata(bundle.output_metadata, bundle)
    mapping = json.loads(output_environment(validated))
    claim = mapping[token.split(":", 1)[1]]
    replacement_fd = os.open(second, os.O_WRONLY | os.O_CREAT)
    claim["fd"] = replacement_fd
    monkeypatch.setenv(OUTPUT_CAPABILITY_ENV, json.dumps(mapping))
    monkeypatch.setenv(HOST_ACTIVE_ENV, "1")
    try:
        with pytest.raises(CapabilityError, match="identity"):
            resolve_output_file(token)
    finally:
        os.close(replacement_fd)
        bundle.close()


def test_failure_ignores_malformed_journal_tail_and_leaves_visible_residue(
    tmp_path,
    monkeypatch,
):
    destination = tmp_path / "assets"
    bundle = CapabilityBundle()
    token, _display = authorize_output_directory(bundle, str(destination))
    receipt = bundle.output_receipts[0]
    _activate(bundle, monkeypatch)
    output = resolve_output_directory(token)
    assert output is not None
    try:
        output.write_file("created.bin", content=b"transaction", reserve=False)
    finally:
        output.close()

    os.lseek(receipt["journalFd"], 0, os.SEEK_END)
    os.write(receipt["journalFd"], b"{partial")
    os.fsync(receipt["journalFd"])
    finalize_output_receipts(bundle.output_receipts, success=False)
    bundle.close()

    assert destination.is_dir()
    assert (destination / "created.bin").read_bytes() == b"transaction"


def test_success_rejects_partial_journal_tail_without_deleting_visible_residue(
    tmp_path,
    monkeypatch,
):
    destination = tmp_path / "assets"
    bundle = CapabilityBundle()
    token, _display = authorize_output_directory(bundle, str(destination))
    receipt = bundle.output_receipts[0]
    _activate(bundle, monkeypatch)
    output = resolve_output_directory(token)
    assert output is not None
    try:
        output.write_file("created.bin", content=b"transaction", reserve=False)
    finally:
        output.close()

    os.lseek(receipt["journalFd"], 0, os.SEEK_END)
    os.write(receipt["journalFd"], b"{partial")
    os.fsync(receipt["journalFd"])
    with pytest.raises(CapabilityError, match="journal is malformed"):
        finalize_output_receipts(bundle.output_receipts, success=True)
    bundle.close()

    assert destination.is_dir()
    assert (destination / "created.bin").read_bytes() == b"transaction"


def test_unlinked_journal_descriptor_ignores_recreated_corrupt_path(
    tmp_path,
    monkeypatch,
):
    destination = tmp_path / "assets"
    bundle = CapabilityBundle()
    token, _display = authorize_output_directory(bundle, str(destination))
    journal_name = bundle.output_metadata[0]["journalName"]
    journal_path = destination / journal_name
    _activate(bundle, monkeypatch)
    assert not journal_path.exists()
    journal_path.write_bytes(b"attacker replacement")

    output = resolve_output_directory(token)
    assert output is not None
    try:
        output.write_file("created.bin", content=b"transaction", reserve=False)
    finally:
        output.close()
    finalize_output_receipts(bundle.output_receipts, success=False)
    bundle.close()

    assert journal_path.read_bytes() == b"attacker replacement"
    assert (destination / "created.bin").read_bytes() == b"transaction"


def test_second_exact_output_receipt_is_rejected_without_creating_artifacts(
    tmp_path,
):
    first = tmp_path / "first.md"
    second = tmp_path / "second.md"
    bundle = CapabilityBundle()
    authorize_output_file(
        bundle,
        str(first),
        create_parents=False,
    )
    with pytest.raises(CapabilityError, match="only one exact output file"):
        authorize_output_file(
            bundle,
            str(second),
            create_parents=False,
        )

    assert len(bundle.output_receipts) == 1
    assert not first.exists()
    assert not second.exists()
    assert not list(tmp_path.glob(".notesctl-output-*"))
    finalize_output_receipts(bundle.output_receipts, success=False)
    bundle.close()


def test_post_clone_concurrent_winner_is_never_removed(tmp_path, monkeypatch):
    destination = tmp_path / "result.md"
    bundle = CapabilityBundle()
    token, _display = authorize_output_file(
        bundle,
        str(destination),
        create_parents=False,
    )
    _activate(bundle, monkeypatch)
    output = resolve_output_file(token)
    assert output is not None
    try:
        output.write_text("transaction")
    finally:
        output.close()

    real_clone = output_capabilities_mod._clone_file_no_replace

    def replace_after_clone(source_fd, directory_fd, target):
        result = real_clone(source_fd, directory_fd, target)
        winner_name = ".concurrent-winner"
        winner_fd = os.open(
            winner_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
            dir_fd=directory_fd,
        )
        try:
            os.write(winner_fd, b"concurrent-winner")
            os.fsync(winner_fd)
        finally:
            os.close(winner_fd)
        os.replace(
            winner_name,
            target,
            src_dir_fd=directory_fd,
            dst_dir_fd=directory_fd,
        )
        return result

    monkeypatch.setattr(
        output_capabilities_mod,
        "_clone_file_no_replace",
        replace_after_clone,
    )
    with pytest.raises(CapabilityError, match="destination changed during commit"):
        finalize_output_receipts(bundle.output_receipts, success=True)
    bundle.close()

    assert destination.read_bytes() == b"concurrent-winner"
    assert not list(tmp_path.glob(".notesctl-output-*"))


def test_descriptor_publication_has_no_staging_path_to_swap(
    tmp_path,
    monkeypatch,
):
    destination = tmp_path / "result.md"
    bundle = CapabilityBundle()
    token, _display = authorize_output_file(
        bundle,
        str(destination),
        create_parents=False,
    )
    _activate(bundle, monkeypatch)
    output = resolve_output_file(token)
    assert output is not None
    try:
        output.write_text("transaction")
    finally:
        output.close()

    receipt = bundle.output_receipts[0]
    assert "stagingPath" not in receipt
    assert "stagingName" not in receipt
    assert not list(tmp_path.glob(".notesctl-output-*"))
    real_clone = output_capabilities_mod._clone_file_no_replace

    def verify_descriptor_source(source_fd, directory_fd, target):
        assert os.pread(source_fd, 64, 0) == b"transaction"
        assert not any(
            name.startswith(".notesctl-output-")
            for name in os.listdir(directory_fd)
        )
        return real_clone(source_fd, directory_fd, target)

    monkeypatch.setattr(
        output_capabilities_mod,
        "_clone_file_no_replace",
        verify_descriptor_source,
    )
    finalize_output_receipts(bundle.output_receipts, success=True)
    bundle.close()

    assert destination.read_bytes() == b"transaction"
    assert not list(tmp_path.glob(".notesctl-output-*"))


def test_failure_never_removes_created_or_concurrent_parent_directory(tmp_path):
    target = tmp_path / "created-parent" / "result.md"
    bundle = CapabilityBundle()
    authorize_output_file(bundle, str(target), create_parents=True)
    original_parent = tmp_path / "original-parent"
    target.parent.rename(original_parent)
    target.parent.mkdir()

    finalize_output_receipts(bundle.output_receipts, success=False)
    bundle.close()

    assert target.parent.is_dir()
    assert list(target.parent.iterdir()) == []
    assert original_parent.is_dir()
    assert list(original_parent.iterdir()) == []


def test_hosted_child_directory_creation_loses_race_without_clobber(
    tmp_path,
    monkeypatch,
):
    bundle = CapabilityBundle()
    token, _display = authorize_output_directory(
        bundle,
        str(tmp_path),
        create=False,
        tree=True,
    )
    _activate(bundle, monkeypatch)
    root = resolve_output_directory(token)
    assert root is not None
    child = root.child("winner")
    root.close()
    real_rename = output_capabilities_mod._rename_directory_no_replace

    def install_winner(source, destination, *, directory_fd):
        os.mkdir(destination, dir_fd=directory_fd)
        winner_fd = os.open(destination, os.O_RDONLY, dir_fd=directory_fd)
        try:
            marker_fd = os.open(
                "marker",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
                dir_fd=winner_fd,
            )
            os.write(marker_fd, b"winner")
            os.close(marker_fd)
        finally:
            os.close(winner_fd)
        return real_rename(source, destination, directory_fd=directory_fd)

    monkeypatch.setattr(
        output_capabilities_mod,
        "_rename_directory_no_replace",
        install_winner,
    )
    try:
        with pytest.raises(OutputExistsError):
            child.write_file("asset.bin", content=b"transaction")
    finally:
        child.close()
        finalize_output_receipts(bundle.output_receipts, success=False)
        bundle.close()

    assert (tmp_path / "winner" / "marker").read_bytes() == b"winner"
    assert not any(
        path.name.startswith(".notesctl-output-directory-")
        for path in tmp_path.iterdir()
    )


def test_hosted_reserve_suffixes_a_symlink_collision(tmp_path, monkeypatch):
    destination = tmp_path / "assets"
    destination.mkdir()
    outside = tmp_path / "outside"
    outside.write_bytes(b"keep")
    (destination / "asset.bin").symlink_to(outside)
    bundle = CapabilityBundle()
    token, _display = authorize_output_directory(bundle, str(destination))
    _activate(bundle, monkeypatch)
    output = resolve_output_directory(token)
    assert output is not None
    try:
        written = output.write_file("asset.bin", content=b"new", reserve=True)
    finally:
        output.close()
    finalize_output_receipts(bundle.output_receipts, success=True)
    bundle.close()

    assert written.endswith("asset-2.bin")
    assert outside.read_bytes() == b"keep"
    assert (destination / "asset-2.bin").read_bytes() == b"new"


def test_hosted_asset_publication_has_no_temporary_path_to_swap(
    tmp_path,
    monkeypatch,
):
    destination = tmp_path / "assets"
    destination.mkdir()
    bundle = CapabilityBundle()
    token, _display = authorize_output_directory(bundle, str(destination))
    _activate(bundle, monkeypatch)
    output = resolve_output_directory(token)
    assert output is not None
    real_clone = output_capabilities_mod._clone_file_no_replace

    def verify_descriptor_source(source_fd, directory_fd, target):
        assert os.pread(source_fd, 64, 0) == b"transaction"
        assert not any(
            name.startswith(".notesctl-output-")
            for name in os.listdir(directory_fd)
        )
        return real_clone(source_fd, directory_fd, target)

    monkeypatch.setattr(
        output_capabilities_mod,
        "_clone_file_no_replace",
        verify_descriptor_source,
    )
    try:
        output.write_file("asset.bin", content=b"transaction", reserve=False)
    finally:
        output.close()
        finalize_output_receipts(bundle.output_receipts, success=True)
        bundle.close()

    assert (destination / "asset.bin").read_bytes() == b"transaction"
    assert not list(destination.glob(".notesctl-output-*"))


def test_direct_sidecar_abort_preserves_concurrent_asset_replacement(tmp_path):
    from notesctl.html_export import HTMLAsset
    from notesctl.html_sidecar import HTMLSidecarWriter

    output = tmp_path / "report.html"
    sidecar = tmp_path / "report.assets"
    with HTMLSidecarWriter(str(output)) as writer:
        writer.resolve(
            HTMLAsset(
                filename="asset.bin",
                mime_type="application/octet-stream",
                content=b"transaction",
            )
        )
        asset = sidecar / "asset.bin"
        asset.unlink()
        asset.write_bytes(b"concurrent-winner")

    assert asset.read_bytes() == b"concurrent-winner"
    assert sidecar.is_dir()


def test_direct_sidecar_abort_preserves_concurrent_directory_replacement(tmp_path):
    from notesctl.html_export import HTMLAsset
    from notesctl.html_sidecar import HTMLSidecarWriter

    output = tmp_path / "report.html"
    sidecar = tmp_path / "report.assets"
    moved = tmp_path / "transaction-sidecar"
    with HTMLSidecarWriter(str(output)) as writer:
        writer.resolve(
            HTMLAsset(
                filename="asset.bin",
                mime_type="application/octet-stream",
                content=b"transaction",
            )
        )
        sidecar.rename(moved)
        sidecar.mkdir()

    assert sidecar.is_dir()
    assert list(sidecar.iterdir()) == []
    assert moved.is_dir()
    assert (moved / "asset.bin").read_bytes() == b"transaction"


def test_hosted_sidecar_abort_and_failure_finalization_preserve_replacement(
    tmp_path,
    monkeypatch,
):
    from notesctl.html_export import HTMLAsset
    from notesctl.html_sidecar import HTMLSidecarWriter

    output = tmp_path / "report.html"
    bundle = CapabilityBundle()
    rewritten = plan_output_destinations(
        [
            "export",
            "--note",
            "42",
            "--export-format",
            "html",
            "--no-embed-assets",
            "--output",
            str(output),
        ],
        Namespace(
            command="export",
            template=None,
            template_file=None,
            no_embed_assets=True,
        ),
        bundle,
    )
    _activate(bundle, monkeypatch)
    output_token = rewritten[rewritten.index("--output") + 1]
    assets_token = rewritten[rewritten.index("--assets-dir") + 1]
    sidecar = tmp_path / "report.assets"
    with HTMLSidecarWriter(output_token, assets_token) as writer:
        writer.resolve(
            HTMLAsset(
                filename="asset.bin",
                mime_type="application/octet-stream",
                content=b"transaction",
            )
        )
        asset = sidecar / "asset.bin"
        asset.unlink()
        asset.write_bytes(b"concurrent-winner")

    finalize_output_receipts(bundle.output_receipts, success=False)
    bundle.close()

    assert asset.read_bytes() == b"concurrent-winner"
    assert sidecar.is_dir()


def test_clone_publication_refuses_a_dangling_symlink_destination(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    export = tmp_path / "export"
    export.mkdir()
    (export / "dest").symlink_to(outside / "new")
    source = tmp_path / "source"
    source.write_bytes(b"payload")
    source_fd = os.open(source, os.O_RDONLY)
    directory_fd = os.open(export, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(FileExistsError):
            output_capabilities_mod._clone_file_no_replace(
                source_fd, directory_fd, "dest"
            )
    finally:
        os.close(source_fd)
        os.close(directory_fd)
    assert not (outside / "new").exists()


@pytest.mark.parametrize(
    "argv",
    [
        ["attachments", "--note-id", "1", "--export-dir="],
        ["paper", "1", "--png="],
        ["export", "--note", "1", "--template-file", "-", "--output="],
        ["export", "--note", "1", "--template-file", "-", "--assets-dir="],
    ],
)
def test_empty_output_paths_are_refused_not_read_as_the_working_directory(
    argv, tmp_path, monkeypatch, capsys
):
    from notesctl.cli import shared_parser

    with pytest.raises(SystemExit):
        shared_parser().parse_args(argv)
    monkeypatch.chdir(tmp_path)
    bundle = CapabilityBundle()
    try:
        with pytest.raises(ValueError, match="empty"):
            authorize_output_directory(bundle, "", create=True)
        with pytest.raises(ValueError, match="empty"):
            authorize_output_file(bundle, "", create_parents=False)
    finally:
        bundle.close()


@pytest.mark.parametrize("existing", ["a", "a/b"])
def test_hosted_template_assets_root_is_the_folder_the_caller_opened(
    tmp_path, monkeypatch, existing
):
    """The host gets the deepest existing asset folder, not the output's parent."""

    from notesctl.capability_plan import plan_explicit_input_files
    from notesctl.cli import shared_parser
    from notesctl.template_render import render_template_export
    from tests.test_template_render import StubStore, note, template

    (tmp_path / existing).mkdir(parents=True)
    source = tmp_path / "source.png"
    source.write_bytes(b"png")
    attachment = {
        "id": 11,
        "identifier": "IMAGE",
        "kind": "image",
        "uti": "public.png",
        "filename": "source.png",
        "paths": [str(source)],
    }
    blocks = [
        {
            "style": "body",
            "text": "￼",
            "runs": [
                {
                    "text": "[attachment]",
                    "attachmentMarker": True,
                    "attachmentIdentifier": "IMAGE",
                    "attachmentUti": "public.png",
                }
            ],
        }
    ]
    custom = template(assets={"mode": "copy", "pathStyle": "relative", "directory": "a/b"})
    template_path = tmp_path / "template.json"
    template_path.write_text(json.dumps(custom))
    destination = tmp_path / "note.md"
    argv = ["export", "--note", "42", "--template-file", str(template_path), "--output", str(destination)]
    args = shared_parser().parse_args(argv)
    argv, bundle = plan_explicit_input_files(argv, args)
    rewritten = plan_output_destinations(argv, args, bundle)

    tree = next(item for item in bundle.output_metadata if item["kind"] == "directory")
    opened = os.stat(tmp_path / existing)
    assert (tree["device"], tree["inode"]) == (opened.st_dev, opened.st_ino)

    _activate(bundle, monkeypatch)
    result = render_template_export(
        StubStore(),
        [note(blocks=blocks, attachments=[attachment])],
        custom,
        output_path=rewritten[rewritten.index("--output") + 1],
        assets_dir=rewritten[rewritten.index("--assets-dir") + 1],
    )
    finalize_output_receipts(bundle.output_receipts, success=True)
    rendered = json.loads(
        substitute_output_receipts(json.dumps(result).encode(), bundle.output_receipts)
    )
    bundle.close()
    copied = Path(rendered["assets"][0])
    assert copied.parent == tmp_path / "a" / "b"
    assert copied.read_bytes() == b"png"
    assert f"](a/b/{copied.name})" in destination.read_text()


@pytest.mark.parametrize(
    ("link", "extra"),
    [
        ("report.assets", ["--export-format", "html", "--no-embed-assets"]),
        ("a", ["--template-file", "template.json"]),
    ],
)
def test_hosted_export_refuses_a_symlinked_asset_folder(tmp_path, monkeypatch, link, extra):
    """A symlink anywhere on the asset path the caller opens is refused, as in direct mode (R1)."""

    from notesctl.capability_plan import plan_explicit_input_files
    from notesctl.cli import shared_parser
    from tests.test_template_render import template

    monkeypatch.chdir(tmp_path)
    custom = template(assets={"mode": "copy", "pathStyle": "relative", "directory": "a/b"})
    (tmp_path / "template.json").write_text(json.dumps(custom))
    outside = tmp_path / "outside"
    (outside / "b").mkdir(parents=True)
    (tmp_path / link).symlink_to(outside)
    argv = ["export", "--note", "42", *extra, "--output", str(tmp_path / "report.out")]
    args = shared_parser().parse_args(argv)
    argv, bundle = plan_explicit_input_files(argv, args)
    try:
        with pytest.raises(ValueError, match="non-symlink directory"):
            plan_output_destinations(argv, args, bundle)
    finally:
        finalize_output_receipts(bundle.output_receipts, success=False)
        bundle.close()


def test_host_never_enters_an_existing_folder_below_the_caller_opened_root(tmp_path):
    """A placeholder such as {{folder}} can name a folder the caller may not open (F-06)."""

    from notesctl.output_capabilities import OutputDirectory, OutputExistsError

    (tmp_path / "Library" / "Mail").mkdir(parents=True)
    root = OutputDirectory(os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY), str(tmp_path), tree=True)
    protected = root.child("Library/Mail")
    with pytest.raises(OutputExistsError, match="never enters existing"):
        protected._open_destination_directory(create=True)

    # Folders this export made itself can be entered again by later assets.
    for relative in ("new/a", "new/b", "new/a"):
        descriptor = root.child(relative)._open_destination_directory(create=True)
        os.close(descriptor)
    assert sorted(p.name for p in (tmp_path / "new").iterdir()) == ["a", "b"]


@pytest.mark.parametrize(
    "name",
    ["a" * 251 + ".png", "1. " + "a" * 252, "1. " + "a" * 251, "." + "a" * 254],
)
def test_numbered_names_fit_one_component_and_never_start_with_a_dash(name):
    for counter in (2, 10, 1000):
        numbered = output_capabilities_mod.numbered_output_name(name, counter)
        assert len(os.fsencode(numbered)) <= 255
        assert not numbered.startswith("-")
        assert numbered.endswith(f"-{counter}") or f"-{counter}." in numbered
