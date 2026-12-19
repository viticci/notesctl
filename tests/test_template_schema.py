import pytest

from notesctl.template_schema import (
    INLINE_ORDER_VALUES,
    PLACEHOLDERS,
    RULE_IDS,
    TemplateValidationError,
    standard_template,
    validate_template,
)


def minimal_template(**overrides):
    value = {"schemaVersion": 1, "extends": "standard-markdown"}
    value.update(overrides)
    return value


def test_standard_template_is_complete_and_fresh():
    first = standard_template()
    second = standard_template()
    assert tuple(first["rules"]) == RULE_IDS
    assert first["assets"] == {
        "mode": "copy",
        "pathStyle": "relative",
        "directory": "{{exportStem}}.assets",
    }
    assert first["options"] == {
        "titleFallback": True,
        "richLinkImages": False,
        "richLinkImageCaption": "none",
    }
    assert list(first["rules"]).index("attachment.url.image") + 1 == list(first["rules"]).index(
        "attachment.url"
    )
    assert first["rules"]["attachment.url.image"] == {
        "mode": "pattern",
        "value": "![{{alt}}]({{url}})",
    }
    first["rules"]["block.title"]["before"] = "changed"
    assert second["rules"]["block.title"]["before"] == "# "
    normalized = validate_template(second)
    normalized["rules"]["block.title"]["before"] = "edited"
    normalized["assets"]["directory"] = "edited.assets"
    assert second["rules"]["block.title"]["before"] == "# "
    assert second["assets"]["directory"] == "{{exportStem}}.assets"


def test_minimal_override_merges_to_full_template():
    normalized = validate_template(
        minimal_template(
            name="macstories",
            rules={
                "inline.highlight.blue": {
                    "mode": "wrap",
                    "before": "[info_box]",
                    "after": "[/info_box]",
                }
            },
        )
    )
    assert tuple(normalized["rules"]) == RULE_IDS
    assert normalized["rules"]["inline.highlight.blue"] == {
        "mode": "wrap",
        "before": "[info_box]",
        "after": "[/info_box]",
    }
    assert normalized["rules"]["inline.bold"]["before"] == "**"


def test_pattern_placeholder_allowlist_and_malformed_braces():
    with pytest.raises(TemplateValidationError) as caught:
        validate_template(
            minimal_template(
                rules={"block.body": {"mode": "pattern", "value": "{{content}} {{__class__}}"}}
            )
        )
    assert {item["path"] for item in caught.value.errors} == {"$.rules.block.body.value"}
    assert "unknown placeholder" in caught.value.errors[0]["message"]

    with pytest.raises(TemplateValidationError, match="Template is invalid") as caught:
        validate_template(
            minimal_template(rules={"block.body": {"mode": "pattern", "value": "{{content"}})
        )
    assert any("malformed" in item["message"] for item in caught.value.errors)


def test_wrap_placeholders_are_allowlisted_in_both_fields():
    tokens = " ".join(f"{{{{{name}}}}}" for name in sorted(PLACEHOLDERS))
    normalized = validate_template(
        minimal_template(
            rules={
                "block.body": {
                    "mode": "wrap",
                    "before": tokens,
                    "after": tokens,
                }
            }
        )
    )

    assert normalized["rules"]["block.body"]["before"] == tokens
    assert normalized["rules"]["block.body"]["after"] == tokens


def test_rich_link_image_rule_accepts_caption_placeholder():
    normalized = validate_template(
        minimal_template(
            rules={
                "attachment.url.image": {
                    "mode": "pattern",
                    "value": "![{{caption}}]({{url}})",
                }
            }
        )
    )

    assert normalized["rules"]["attachment.url.image"] == {
        "mode": "pattern",
        "value": "![{{caption}}]({{url}})",
    }


def test_wrap_placeholder_errors_use_the_specific_wrapper_field_path():
    with pytest.raises(TemplateValidationError) as caught:
        validate_template(
            minimal_template(
                rules={
                    "inline.highlight.blue": {
                        "mode": "wrap",
                        "before": "{{unknown}}",
                        "after": "{{title",
                    }
                }
            )
        )

    assert caught.value.errors == [
        {
            "path": "$.rules.inline.highlight.blue.before",
            "message": "unknown placeholder '{{unknown}}'",
        },
        {
            "path": "$.rules.inline.highlight.blue.after",
            "message": "contains an unmatched or malformed placeholder",
        },
    ]


@pytest.mark.parametrize(
    "rule, path_fragment",
    [
        ({"mode": "wrap", "before": "x"}, ".after"),
        ({"mode": "linePrefix"}, ".value"),
        ({"mode": "plain", "value": "x"}, ".value"),
        ({"mode": "nope"}, ".mode"),
    ],
)
def test_rule_mode_fields_are_deterministic(rule, path_fragment):
    with pytest.raises(TemplateValidationError) as caught:
        validate_template(minimal_template(rules={"block.body": rule}))
    assert any(path_fragment in item["path"] for item in caught.value.errors)


def test_unknown_rule_and_top_level_keys_are_rejected():
    with pytest.raises(TemplateValidationError) as caught:
        validate_template(minimal_template(surprise=True, rules={"inline.sparkles": {"mode": "plain"}}))
    paths = [item["path"] for item in caught.value.errors]
    assert paths == ["$.surprise", "$.rules.inline.sparkles"]


def test_drawing_format_is_scoped_to_drawing_rules():
    with pytest.raises(TemplateValidationError) as caught:
        validate_template(
            minimal_template(rules={"attachment.image": {"mode": "plain", "format": "svg"}})
        )
    assert caught.value.errors[0]["path"] == "$.rules.attachment.image.format"


def test_inline_order_must_be_complete_and_unique():
    bad = list(INLINE_ORDER_VALUES)
    bad[-1] = bad[0]
    with pytest.raises(TemplateValidationError) as caught:
        validate_template(minimal_template(inlineOrder=bad))
    assert any("unique" in item["message"] for item in caught.value.errors)
    assert any("every inline formatter" in item["message"] for item in caught.value.errors)


def test_rich_link_image_options_are_normalized_and_backward_compatible():
    legacy = validate_template(minimal_template())
    assert legacy["options"] == {
        "titleFallback": True,
        "richLinkImages": False,
        "richLinkImageCaption": "none",
    }

    enabled = validate_template(
        minimal_template(
            options={
                "richLinkImages": True,
                "richLinkImageCaption": "followingItalicParagraph",
            }
        )
    )
    assert enabled["options"] == {
        "titleFallback": True,
        "richLinkImages": True,
        "richLinkImageCaption": "followingItalicParagraph",
    }


@pytest.mark.parametrize(
    ("options", "path", "message"),
    [
        ({"richLinkImages": 1}, "$.options.richLinkImages", "must be a boolean"),
        ({"richLinkImages": "true"}, "$.options.richLinkImages", "must be a boolean"),
        (
            {"richLinkImageCaption": True},
            "$.options.richLinkImageCaption",
            "must be 'none' or 'followingItalicParagraph'",
        ),
        (
            {"richLinkImageCaption": ["followingItalicParagraph"]},
            "$.options.richLinkImageCaption",
            "must be 'none' or 'followingItalicParagraph'",
        ),
        (
            {"richLinkImageCaption": "nextParagraph"},
            "$.options.richLinkImageCaption",
            "must be 'none' or 'followingItalicParagraph'",
        ),
    ],
)
def test_rich_link_image_options_are_strict(options, path, message):
    with pytest.raises(TemplateValidationError) as caught:
        validate_template(minimal_template(options=options))

    assert caught.value.errors == [{"path": path, "message": message}]


@pytest.mark.parametrize("directory", ["", "../escaped", "nested/../../escaped", "/tmp/escaped", "~/escaped"])
def test_asset_directory_must_be_a_relative_contained_path(directory):
    with pytest.raises(TemplateValidationError) as caught:
        validate_template(minimal_template(assets={"directory": directory}))
    assert caught.value.errors == [
        {
            "path": "$.assets.directory",
            "message": "must not be empty" if not directory else "must stay within the Markdown output directory",
        }
    ]


def test_schema_version_and_json_errors_are_structured():
    with pytest.raises(TemplateValidationError) as caught:
        validate_template({"schemaVersion": 2})
    assert caught.value.to_json()["code"] == "invalid_template"
    assert caught.value.errors[0]["path"] == "$.schemaVersion"
