from __future__ import annotations

import json
from datetime import UTC, datetime
from io import BytesIO

import pytest

from dms import (
    DeleteDocumentResult,
    DocumentContentStream,
    DocumentPage,
    DocumentStatus,
    PublicDocumentMetadata,
    UploadDocumentResult,
)
from test_dms.sdk_test_support import (
    DEFAULT_PARTITION,
)


def _content_stream(
    content: bytes = b"abcdef",
    *,
    close_callback=None,
) -> DocumentContentStream:
    return DocumentContentStream(
        document_id="doc",
        stream=BytesIO(content),
        content_type="application/octet-stream",
        filename="doc.bin",
        size=len(content),
        chunk_size=2,
        _close_callback=close_callback,
    )


def test_sync_closing_iterator_closes_on_exhaustion_and_explicit_early_stop() -> None:
    exhausted_closes: list[str] = []
    exhausted = _content_stream(
        close_callback=lambda: exhausted_closes.append("closed")
    )

    assert b"".join(exhausted.iter_chunks_closing()) == b"abcdef"
    assert exhausted_closes == ["closed"]

    partial_closes: list[str] = []
    partial = _content_stream(close_callback=lambda: partial_closes.append("closed"))
    iterator = partial.iter_chunks_closing()
    assert next(iterator) == b"ab"
    iterator.close()
    iterator.close()
    assert partial_closes == ["closed"]


def test_sync_closing_iterator_preserves_read_error_when_close_also_fails() -> None:
    class FailingReader:
        def read(self, size: int = -1) -> bytes:
            del size
            raise RuntimeError("read failed")

        def close(self) -> None:
            raise ValueError("close failed")

    stream = DocumentContentStream(
        document_id="doc",
        stream=FailingReader(),
        content_type="application/octet-stream",
        filename="doc.bin",
        size=1,
    )

    with pytest.raises(RuntimeError, match="read failed"):
        list(stream.iter_chunks_closing())


def test_canonical_public_dtos_dump_with_external_metadata_alias() -> None:
    now = datetime(2026, 8, 1, 10, 30, tzinfo=UTC)
    metadata = PublicDocumentMetadata(
        document_id="doc",
        original_filename="doc.txt",
        content_type="text/plain",
        file_size=3,
        status=DocumentStatus.AVAILABLE,
        created_at=now,
        updated_at=now,
        extra_metadata={"nested": [1, True]},
        partition=DEFAULT_PARTITION,
    )
    upload = UploadDocumentResult(document_id="doc", metadata=metadata)
    page = DocumentPage(items=[metadata], next_cursor=None, has_more=False)
    deleted = DeleteDocumentResult(
        document_id="doc",
        deleted=True,
        hard_deleted=False,
        status=DocumentStatus.DELETED,
    )

    metadata_dump = metadata.to_public_dict()
    assert metadata_dump["metadata"] == {"nested": [1, True]}
    assert "extra_metadata" not in metadata_dump
    assert upload.to_dict() == {
        "document_id": "doc",
        "metadata": metadata_dump,
        "created": True,
    }
    assert page.to_dict() == {
        "items": [metadata_dump],
        "next_cursor": None,
        "has_more": False,
    }
    assert deleted.to_dict()["status"] == "deleted"
    json.dumps(upload.to_dict())
    json.dumps(page.to_dict())


@pytest.mark.parametrize(
    "model_type",
    [PublicDocumentMetadata, UploadDocumentResult, DocumentPage, DeleteDocumentResult],
)
def test_canonical_public_dtos_export_matching_json_schema(
    model_type: type[object],
) -> None:
    schema = model_type.json_schema()

    assert schema["type"] == "object"
    assert "storage_key" not in json.dumps(schema)
    assert model_type.model_json_schema() == schema

    if model_type is PublicDocumentMetadata:
        assert "metadata" in schema["properties"]
        assert schema["properties"]["metadata"] == {"type": "object"}
        assert "extra_metadata" not in schema["properties"]
