import pytest

from notesctl import pencilkit


def test_decode_blob_rejects_oversized_data_before_running_helper(monkeypatch):
    monkeypatch.setattr(pencilkit, "MAX_DRAWING_BLOB_BYTES", 4)
    monkeypatch.setattr(
        pencilkit,
        "_run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("helper ran")),
    )

    with pytest.raises(pencilkit.PencilKitError, match="drawing blob exceeds"):
        pencilkit.decode_blob(b"12345")
