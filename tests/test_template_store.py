import json

import pytest

from notesctl.template_schema import TemplateValidationError
from notesctl.template_store import MAX_TEMPLATE_BYTES, TemplateStore, TemplateStoreError


def template(description="test"):
    return {
        "schemaVersion": 1,
        "extends": "standard-markdown",
        "description": description,
        "rules": {
            "inline.highlight.blue": {
                "mode": "wrap",
                "before": "[info_box]",
                "after": "[/info_box]",
            }
        },
    }


def test_save_load_list_and_permissions(tmp_path):
    root = tmp_path / "templates"
    store = TemplateStore(root)
    result = store.save("macstories", template())
    assert result["status"] == "created"
    path = root / "macstories.json"
    assert path.exists()
    assert path.stat().st_mode & 0o777 == 0o600
    assert root.stat().st_mode & 0o777 == 0o700
    assert store.load("macstories") == template()
    listed = store.list()
    assert [item["name"] for item in listed] == ["macstories"]
    assert listed[0]["description"] == "test"
    assert listed[0]["path"] == str(path.resolve())


def test_overwrite_requires_force_and_is_atomic(tmp_path):
    store = TemplateStore(tmp_path)
    store.save("one", template("first"))
    with pytest.raises(TemplateStoreError) as caught:
        store.save("one", template("second"))
    assert caught.value.code == "template_exists"
    assert store.load("one")["description"] == "first"
    assert store.save("one", template("second"), force=True)["status"] == "updated"
    assert store.load("one")["description"] == "second"
    assert not list(tmp_path.glob("*.tmp"))


def test_concurrent_create_preserves_the_first_template(tmp_path, monkeypatch):
    import notesctl.template_store as module

    store = TemplateStore(tmp_path)
    create_temporary = module.tempfile.mkstemp
    winner = json.dumps(template("first writer")).encode()

    def race(*args, **kwargs):
        result = create_temporary(*args, **kwargs)
        (tmp_path / "one.json").write_bytes(winner)
        return result

    monkeypatch.setattr(module.tempfile, "mkstemp", race)
    with pytest.raises(TemplateStoreError) as caught:
        store.save("one", template("second writer"))
    assert caught.value.code == "template_exists"
    assert (tmp_path / "one.json").read_bytes() == winner
    assert list(tmp_path.iterdir()) == [tmp_path / "one.json"]


def test_reserved_builtin_cannot_be_saved_deleted_or_listed_as_a_shadow(tmp_path):
    shadow = tmp_path / "standard-markdown.json"
    shadow.write_text(json.dumps(template("planted shadow")), encoding="utf-8")
    original = shadow.read_bytes()
    store = TemplateStore(tmp_path)

    with pytest.raises(TemplateStoreError) as caught:
        store.save("standard-markdown", template("replacement"), force=True)
    assert caught.value.code == "reserved_template_name"
    assert shadow.read_bytes() == original

    with pytest.raises(TemplateStoreError) as caught:
        store.delete("standard-markdown")
    assert caught.value.code == "reserved_template_name"
    assert shadow.read_bytes() == original
    assert store.list() == []


@pytest.mark.parametrize("name", ["../escape", "Uppercase", "", "a/b", ".hidden", "x" * 65])
def test_name_validation_blocks_traversal_and_aliases(tmp_path, name):
    with pytest.raises(TemplateStoreError) as caught:
        TemplateStore(tmp_path).save(name, template())
    assert caught.value.code == "invalid_template_name"


def test_symlink_and_non_regular_files_are_rejected(tmp_path):
    source = tmp_path / "source.json"
    source.write_text(json.dumps(template()))
    (tmp_path / "linked.json").symlink_to(source)
    store = TemplateStore(tmp_path)
    with pytest.raises(TemplateStoreError) as caught:
        store.load("linked")
    assert caught.value.code == "unsafe_template_file"

    (tmp_path / "folder.json").mkdir()
    with pytest.raises(TemplateStoreError):
        store.load("folder")


def test_corrupt_or_invalid_template_never_appears_in_list(tmp_path):
    (tmp_path / "bad.json").write_text("{no")
    (tmp_path / "invalid.json").write_text(json.dumps({"schemaVersion": 9}))
    store = TemplateStore(tmp_path)
    assert store.list() == []
    with pytest.raises(TemplateStoreError) as caught:
        store.load("bad")
    assert caught.value.code == "invalid_template"
    with pytest.raises(TemplateValidationError):
        store.load("invalid")


def test_size_limit_is_enforced_before_write(tmp_path):
    huge = template()
    huge["rules"] = {
        "block.body": {"mode": "pattern", "value": "x" * (MAX_TEMPLATE_BYTES + 1)}
    }
    with pytest.raises(TemplateStoreError) as caught:
        TemplateStore(tmp_path).save("huge", huge)
    assert caught.value.code == "template_too_large"
    assert not (tmp_path / "huge.json").exists()


def test_delete_is_verified_and_missing_is_error(tmp_path):
    store = TemplateStore(tmp_path)
    store.save("gone", template())
    assert store.delete("gone")["status"] == "deleted"
    assert not (tmp_path / "gone.json").exists()
    with pytest.raises(TemplateStoreError) as caught:
        store.delete("gone")
    assert caught.value.code == "template_not_found"


@pytest.mark.parametrize("operation", ["save", "load", "delete", "list"])
def test_template_directory_itself_cannot_be_symlink(tmp_path, operation):
    real = tmp_path / "real"
    real.mkdir()
    stored = real / "one.json"
    stored.write_text(json.dumps(template()), encoding="utf-8")
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    store = TemplateStore(alias)

    with pytest.raises(TemplateStoreError, match="not a symlink"):
        if operation == "save":
            store.save("two", template())
        elif operation == "load":
            store.load("one")
        elif operation == "delete":
            store.delete("one")
        else:
            store.list()
    assert stored.exists()
