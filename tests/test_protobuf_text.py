import gzip

from tests.proto_builders import build_attribute_run, build_note_store_proto
from notesctl.protobuf_text import decode_note_data


def test_decode_gzipped_protobuf_text():
    payload = build_note_store_proto("Title\n\nBody", [])
    decoded = decode_note_data(gzip.compress(payload))
    assert decoded.text == "Title\n\nBody"


def test_decode_filters_uuid_as_body():
    payload = build_note_store_proto("44444444-4444-4444-8444-444444444444", [])
    decoded = decode_note_data(gzip.compress(payload))
    assert decoded.text == ""


def test_decode_keeps_metadata_strings_out_of_body():
    attachment_id = "44444444-4444-4444-8444-444444444444"
    uti = "public.jpeg"
    text = "Visible title\n\nVisible body"
    runs = [
        build_attribute_run(13, style_type=0),
        build_attribute_run(1, style_type=None),
        build_attribute_run(12, style_type=None),
        build_attribute_run(1, attachment_id=attachment_id, attachment_uti=uti),
        build_attribute_run(len("Visible body"), style_type=None),
    ]
    payload = build_note_store_proto(text, runs)
    blob = gzip.compress(payload)
    decoded = decode_note_data(blob, strings=True)
    assert decoded.text == "Visible title\n\nVisible body"
    assert {attachment_id, uti} <= set(decoded.strings)
    # A list or search row never needs the second walk that collects them.
    assert decode_note_data(blob).strings == []
