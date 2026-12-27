from __future__ import annotations

import logging

import pytest

from dms.domain.models import DocumentMetadata, DocumentStatus
from dms.sdk import DocumentMetadata as ExportedDocumentMetadata
from dms.sdk import UploadDocumentRequest
from dms.sdk.contracts import partition_storage_prefix
from dms.sdk.errors import (
    ConsistencyError,
    DocumentNotFoundError,
    DuplicateDocumentError,
    MetadataStoreError,
    StorageError,
    ValidationError,
)
from dms.sdk.implementation import DefaultDocumentManagementSDK
from test_dms.sdk_test_support import (
    DEFAULT_PARTITION,
    CursorMemoryStore,
    InMemoryMetadataStore,
    InMemoryObjectStore,
)


class FailingMetadataStore(InMemoryMetadataStore):
    def save_metadata(self, metadata: DocumentMetadata) -> DocumentMetadata:
        raise RuntimeError("db down")


class ExplodingReadMetadataStore(InMemoryMetadataStore):
    def get_metadata(self, document_id: str, *, partition) -> DocumentMetadata:
        raise RuntimeError("db down")


class ExplodingListMetadataStore(InMemoryMetadataStore):
    def list_metadata(
        self,
        *,
        offset: int,
        limit: int,
        status: DocumentStatus | None = None,
        excluded_statuses: tuple[DocumentStatus, ...] = (),
        partition,
    ) -> list[DocumentMetadata]:
        raise RuntimeError("db down")


class FailingMarkDeletedStore(InMemoryMetadataStore):
    def mark_deleted(self, document_id: str, *, partition) -> DocumentMetadata:
        raise RuntimeError("cannot mark deleted")


class FailingHardDeleteStore(InMemoryMetadataStore):
    def hard_delete(self, document_id: str, *, partition) -> None:
        raise RuntimeError("cannot hard delete")


class FailingDeleteObjectStore(InMemoryObjectStore):
    def delete_object(self, document_id: str, storage_key: str) -> None:
        raise RuntimeError("object delete failed")


@pytest.fixture
def stores() -> tuple[InMemoryMetadataStore, InMemoryObjectStore]:
    return InMemoryMetadataStore(), InMemoryObjectStore()


def test_upload_document_persists_metadata_and_content(
    stores: tuple[InMemoryMetadataStore, InMemoryObjectStore],
) -> None:
    metadata_store, object_store = stores

    sdk = DefaultDocumentManagementSDK(
        metadata_store=metadata_store, object_store=object_store
    )

    result = sdk.upload_document(
        UploadDocumentRequest(
            content=b"hello world",
            filename="greeting.txt",
            content_type="text/plain",
            metadata={"category": "sample"},
            created_by="tester",
        ),
        partition=DEFAULT_PARTITION,
    )

    assert result.created is True
    assert result.metadata.document_id == result.document_id
    assert result.metadata.status == DocumentStatus.AVAILABLE
    assert result.metadata.file_size == 11
    assert result.metadata.extra_metadata == {"category": "sample"}

    content = sdk.get_document_content(result.document_id, partition=DEFAULT_PARTITION)
    assert content.content == b"hello world"
    assert content.filename == "greeting.txt"
    assert content.size == 11


def test_upload_document_preserves_korean_filename_and_content(
    stores: tuple[InMemoryMetadataStore, InMemoryObjectStore],
) -> None:
    metadata_store, object_store = stores
    sdk = DefaultDocumentManagementSDK(
        metadata_store=metadata_store, object_store=object_store
    )
    filename = "2026년 사업계획서 최종본.pdf"
    content = "한글 문서 본문입니다.".encode()

    result = sdk.upload_document(
        UploadDocumentRequest(
            document_id="korean-title",
            content=content,
            filename=filename,
            content_type="application/pdf",
        ),
        partition=DEFAULT_PARTITION,
    )

    assert result.metadata.original_filename == filename
    internal = sdk.get_internal_document_metadata(
        result.document_id, partition=DEFAULT_PARTITION
    )
    assert internal.storage_key.startswith(
        f"{partition_storage_prefix(DEFAULT_PARTITION)}korean-title/"
    )
    assert internal.storage_key.endswith(f"/{filename}")

    downloaded = sdk.get_document_content(
        result.document_id, partition=DEFAULT_PARTITION
    )
    assert downloaded.filename == filename
    assert downloaded.content == content


def test_get_document_content_stream_returns_chunked_stream(
    stores: tuple[InMemoryMetadataStore, InMemoryObjectStore],
) -> None:
    metadata_store, object_store = stores
    sdk = DefaultDocumentManagementSDK(
        metadata_store=metadata_store, object_store=object_store
    )
    result = sdk.upload_document(
        UploadDocumentRequest(
            document_id="doc-stream-1",
            content=b"abcdefghij",
            filename="stream.txt",
            content_type="text/plain",
        ),
        partition=DEFAULT_PARTITION,
    )

    content_stream = sdk.get_document_content_stream(
        result.document_id, chunk_size=4, partition=DEFAULT_PARTITION
    )
    try:
        chunks = list(content_stream.iter_chunks())
    finally:
        content_stream.close()

    assert chunks == [b"abcd", b"efgh", b"ij"]
    assert content_stream.size == 10
    assert content_stream.filename == "stream.txt"


def test_get_document_content_stream_rejects_non_positive_chunk_size(
    stores: tuple[InMemoryMetadataStore, InMemoryObjectStore],
) -> None:
    metadata_store, object_store = stores
    sdk = DefaultDocumentManagementSDK(
        metadata_store=metadata_store, object_store=object_store
    )

    with pytest.raises(ValidationError):
        sdk.get_document_content_stream(
            "doc-1", chunk_size=0, partition=DEFAULT_PARTITION
        )


def test_upload_document_rejects_duplicate_document_id(
    stores: tuple[InMemoryMetadataStore, InMemoryObjectStore],
) -> None:
    metadata_store, object_store = stores
    sdk = DefaultDocumentManagementSDK(
        metadata_store=metadata_store, object_store=object_store
    )
    request = UploadDocumentRequest(
        document_id="doc-1",
        content=b"v1",
        filename="doc.txt",
        content_type="text/plain",
    )

    sdk.upload_document(request, partition=DEFAULT_PARTITION)

    with pytest.raises(DuplicateDocumentError):
        sdk.upload_document(request, partition=DEFAULT_PARTITION)


def test_upload_document_builds_storage_key_with_fixed_prefix_and_sanitized_filename(
    stores: tuple[InMemoryMetadataStore, InMemoryObjectStore],
) -> None:
    metadata_store, object_store = stores
    sdk = DefaultDocumentManagementSDK(
        metadata_store=metadata_store, object_store=object_store
    )

    result = sdk.upload_document(
        UploadDocumentRequest(
            document_id="doc-1",
            content=b"payload",
            filename=" ../nested\\quarterly/report..pdf ",
            content_type="application/pdf",
        ),
        partition=DEFAULT_PARTITION,
    )

    internal = sdk.get_internal_document_metadata(
        result.document_id, partition=DEFAULT_PARTITION
    )
    assert internal.storage_key.startswith(
        f"{partition_storage_prefix(DEFAULT_PARTITION)}doc-1/"
    )
    assert internal.storage_key.endswith("/.-nested-quarterly-report.pdf")
    assert object_store.object_exists("doc-1", internal.storage_key) is True


def test_upload_document_allows_same_filename_for_different_document_ids(
    stores: tuple[InMemoryMetadataStore, InMemoryObjectStore],
) -> None:
    metadata_store, object_store = stores
    sdk = DefaultDocumentManagementSDK(
        metadata_store=metadata_store, object_store=object_store
    )

    first = sdk.upload_document(
        UploadDocumentRequest(
            document_id="doc-1",
            content=b"first",
            filename="shared.pdf",
            content_type="application/pdf",
        ),
        partition=DEFAULT_PARTITION,
    )
    second = sdk.upload_document(
        UploadDocumentRequest(
            document_id="doc-2",
            content=b"second",
            filename="shared.pdf",
            content_type="application/pdf",
        ),
        partition=DEFAULT_PARTITION,
    )

    first_internal = sdk.get_internal_document_metadata(
        first.document_id, partition=DEFAULT_PARTITION
    )
    second_internal = sdk.get_internal_document_metadata(
        second.document_id, partition=DEFAULT_PARTITION
    )
    assert first_internal.storage_key.startswith(
        f"{partition_storage_prefix(DEFAULT_PARTITION)}doc-1/"
    )
    assert second_internal.storage_key.startswith(
        f"{partition_storage_prefix(DEFAULT_PARTITION)}doc-2/"
    )
    assert first_internal.storage_key.endswith("/shared.pdf")
    assert second_internal.storage_key.endswith("/shared.pdf")
    assert first_internal.storage_key != second_internal.storage_key


def test_upload_document_rejects_filename_that_normalizes_to_dot(
    stores: tuple[InMemoryMetadataStore, InMemoryObjectStore],
) -> None:
    metadata_store, object_store = stores
    sdk = DefaultDocumentManagementSDK(
        metadata_store=metadata_store, object_store=object_store
    )

    with pytest.raises(ValidationError):
        sdk.upload_document(
            UploadDocumentRequest(
                document_id="doc-1",
                content=b"payload",
                filename="..",
                content_type="text/plain",
            ),
            partition=DEFAULT_PARTITION,
        )


def test_upload_document_cleans_up_object_when_metadata_save_fails() -> None:
    metadata_store = FailingMetadataStore()
    object_store = InMemoryObjectStore()
    sdk = DefaultDocumentManagementSDK(
        metadata_store=metadata_store, object_store=object_store
    )

    with pytest.raises(ConsistencyError):
        sdk.upload_document(
            UploadDocumentRequest(
                document_id="doc-1",
                content=b"payload",
                filename="broken.txt",
                content_type="text/plain",
            ),
            partition=DEFAULT_PARTITION,
        )

    assert (
        object_store.object_exists(
            "doc-1",
            f"{partition_storage_prefix(DEFAULT_PARTITION)}doc-1/broken.txt",
        )
        is False
    )


def test_delete_document_soft_delete_marks_metadata_and_preserves_content(
    stores: tuple[InMemoryMetadataStore, InMemoryObjectStore],
) -> None:
    metadata_store, object_store = stores
    sdk = DefaultDocumentManagementSDK(
        metadata_store=metadata_store, object_store=object_store
    )
    result = sdk.upload_document(
        UploadDocumentRequest(
            document_id="doc-1",
            content=b"payload",
            filename="delete-me.txt",
            content_type="text/plain",
        ),
        partition=DEFAULT_PARTITION,
    )

    storage_key = sdk.get_internal_document_metadata(
        result.document_id, partition=DEFAULT_PARTITION
    ).storage_key
    deleted = sdk.delete_document("doc-1", partition=DEFAULT_PARTITION)

    assert deleted.deleted is True
    assert deleted.hard_deleted is False
    assert deleted.status == DocumentStatus.DELETED
    assert object_store.get_object("doc-1", storage_key).content == b"payload"
    assert (
        metadata_store.get_metadata("doc-1", partition=DEFAULT_PARTITION).status
        == DocumentStatus.DELETED
    )


def test_delete_document_hard_delete_removes_metadata(
    stores: tuple[InMemoryMetadataStore, InMemoryObjectStore],
) -> None:
    metadata_store, object_store = stores
    sdk = DefaultDocumentManagementSDK(
        metadata_store=metadata_store, object_store=object_store
    )
    sdk.upload_document(
        UploadDocumentRequest(
            document_id="doc-1",
            content=b"payload",
            filename="delete-me.txt",
            content_type="text/plain",
        ),
        partition=DEFAULT_PARTITION,
    )

    deleted = sdk.delete_document(
        "doc-1", hard_delete=True, partition=DEFAULT_PARTITION
    )

    assert deleted.deleted is True
    assert deleted.hard_deleted is True
    with pytest.raises(LookupError):
        metadata_store.get_metadata("doc-1", partition=DEFAULT_PARTITION)


def test_delete_document_soft_delete_failure_preserves_document() -> None:
    metadata_store = FailingMarkDeletedStore()
    object_store = InMemoryObjectStore()
    sdk = DefaultDocumentManagementSDK(
        metadata_store=metadata_store, object_store=object_store
    )
    sdk.upload_document(
        UploadDocumentRequest(
            document_id="doc-1",
            content=b"payload",
            filename="delete-me.txt",
            content_type="text/plain",
        ),
        partition=DEFAULT_PARTITION,
    )

    with pytest.raises(MetadataStoreError):
        sdk.delete_document("doc-1", partition=DEFAULT_PARTITION)

    metadata = metadata_store.get_metadata("doc-1", partition=DEFAULT_PARTITION)
    assert metadata.status is DocumentStatus.AVAILABLE
    assert object_store.get_object("doc-1", metadata.storage_key).content == b"payload"


def test_delete_document_hard_delete_failure_leaves_deleting_status() -> None:
    metadata_store = FailingHardDeleteStore()
    object_store = InMemoryObjectStore()
    sdk = DefaultDocumentManagementSDK(
        metadata_store=metadata_store, object_store=object_store
    )
    sdk.upload_document(
        UploadDocumentRequest(
            document_id="doc-1",
            content=b"payload",
            filename="delete-me.txt",
            content_type="text/plain",
        ),
        partition=DEFAULT_PARTITION,
    )

    with pytest.raises(ConsistencyError):
        sdk.delete_document("doc-1", hard_delete=True, partition=DEFAULT_PARTITION)

    assert (
        metadata_store.get_metadata("doc-1", partition=DEFAULT_PARTITION).status
        == DocumentStatus.DELETING
    )


def test_delete_document_storage_failure_marks_metadata_failed() -> None:
    metadata_store = InMemoryMetadataStore()
    object_store = FailingDeleteObjectStore()
    sdk = DefaultDocumentManagementSDK(
        metadata_store=metadata_store, object_store=object_store
    )
    sdk.upload_document(
        UploadDocumentRequest(
            document_id="doc-1",
            content=b"payload",
            filename="delete-me.txt",
            content_type="text/plain",
        ),
        partition=DEFAULT_PARTITION,
    )

    with pytest.raises(StorageError):
        sdk.delete_document("doc-1", hard_delete=True, partition=DEFAULT_PARTITION)

    failed_metadata = metadata_store.get_metadata("doc-1", partition=DEFAULT_PARTITION)
    assert failed_metadata.status == DocumentStatus.FAILED
    assert failed_metadata.deleted_at is None


def test_get_document_content_raises_consistency_error_when_object_is_missing(
    stores: tuple[InMemoryMetadataStore, InMemoryObjectStore],
) -> None:
    metadata_store, object_store = stores
    sdk = DefaultDocumentManagementSDK(
        metadata_store=metadata_store, object_store=object_store
    )
    result = sdk.upload_document(
        UploadDocumentRequest(
            document_id="doc-1",
            content=b"payload",
            filename="ghost.txt",
            content_type="text/plain",
        ),
        partition=DEFAULT_PARTITION,
    )
    storage_key = sdk.get_internal_document_metadata(
        result.document_id, partition=DEFAULT_PARTITION
    ).storage_key
    object_store.delete_object("doc-1", storage_key)

    with pytest.raises(ConsistencyError):
        sdk.get_document_content("doc-1", partition=DEFAULT_PARTITION)


def test_get_document_metadata_raises_document_not_found_for_missing_id(
    stores: tuple[InMemoryMetadataStore, InMemoryObjectStore],
) -> None:
    metadata_store, object_store = stores
    sdk = DefaultDocumentManagementSDK(
        metadata_store=metadata_store, object_store=object_store
    )

    with pytest.raises(DocumentNotFoundError):
        sdk.get_document_metadata("missing", partition=DEFAULT_PARTITION)


def test_get_document_metadata_raises_metadata_store_error_for_backend_failure() -> (
    None
):
    sdk = DefaultDocumentManagementSDK(
        metadata_store=ExplodingReadMetadataStore(), object_store=InMemoryObjectStore()
    )

    with pytest.raises(MetadataStoreError):
        sdk.get_document_metadata("doc-1", partition=DEFAULT_PARTITION)


def test_list_documents_returns_cursor_paginated_metadata_filtered_by_status() -> None:
    metadata_store = CursorMemoryStore()
    object_store = InMemoryObjectStore()
    sdk = DefaultDocumentManagementSDK(
        metadata_store=metadata_store, object_store=object_store
    )
    for document_id in ("doc-1", "doc-2", "doc-3"):
        sdk.upload_document(
            UploadDocumentRequest(
                document_id=document_id,
                content=document_id.encode(),
                filename=f"{document_id}.txt",
                content_type="text/plain",
            ),
            partition=DEFAULT_PARTITION,
        )
    metadata_store.mark_deleted("doc-2", partition=DEFAULT_PARTITION)

    first = sdk.list_documents(
        limit=1, status=DocumentStatus.AVAILABLE, partition=DEFAULT_PARTITION
    )
    page = sdk.list_documents(
        cursor=first.next_cursor,
        limit=1,
        status=DocumentStatus.AVAILABLE,
        partition=DEFAULT_PARTITION,
    )

    assert [metadata.document_id for metadata in page.items] == ["doc-1"]


@pytest.mark.parametrize("limit", [0, -1, 1001])
def test_list_documents_rejects_invalid_pagination(
    stores: tuple[InMemoryMetadataStore, InMemoryObjectStore],
    limit: int,
) -> None:
    metadata_store, object_store = stores
    sdk = DefaultDocumentManagementSDK(
        metadata_store=metadata_store, object_store=object_store
    )

    with pytest.raises(ValidationError):
        sdk.list_documents(limit=limit, partition=DEFAULT_PARTITION)


def test_list_documents_no_longer_exposes_offset_pagination(
    stores: tuple[InMemoryMetadataStore, InMemoryObjectStore],
) -> None:
    metadata_store, object_store = stores
    sdk = DefaultDocumentManagementSDK(
        metadata_store=metadata_store, object_store=object_store
    )

    with pytest.raises(TypeError, match="offset"):
        sdk.list_documents(offset=0, partition=DEFAULT_PARTITION)
    assert not hasattr(sdk, "list_documents_offset")


def test_list_documents_raises_metadata_store_error_for_backend_failure() -> None:
    sdk = DefaultDocumentManagementSDK(
        metadata_store=ExplodingListMetadataStore(), object_store=InMemoryObjectStore()
    )

    with pytest.raises(MetadataStoreError):
        sdk.list_documents(partition=DEFAULT_PARTITION)


def test_dms_sdk_exports_document_metadata_type() -> None:
    assert ExportedDocumentMetadata is DocumentMetadata


def test_sdk_emits_structured_log_for_successful_upload(
    stores: tuple[InMemoryMetadataStore, InMemoryObjectStore],
    caplog: pytest.LogCaptureFixture,
) -> None:
    metadata_store, object_store = stores
    logger = logging.getLogger("test.dms.sdk.upload")
    sdk = DefaultDocumentManagementSDK(
        metadata_store=metadata_store, object_store=object_store, logger=logger
    )

    with caplog.at_level(logging.INFO, logger="test.dms.sdk.upload"):
        sdk.upload_document(
            UploadDocumentRequest(
                document_id="doc-log-1",
                content=b"payload",
                filename="log.txt",
                content_type="text/plain",
            ),
            partition=DEFAULT_PARTITION,
        )

    record = next(
        record
        for record in caplog.records
        if getattr(record, "dms_event", None) == "document.upload.succeeded"
    )
    assert record.dms_document_id == "doc-log-1"
    assert (
        record.dms_storage_key
        == sdk.get_internal_document_metadata(
            "doc-log-1", partition=DEFAULT_PARTITION
        ).storage_key
    )
    assert record.dms_file_size == 7


def test_sdk_emits_structured_log_for_metadata_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    logger = logging.getLogger("test.dms.sdk.failure")
    sdk = DefaultDocumentManagementSDK(
        metadata_store=FailingMetadataStore(),
        object_store=InMemoryObjectStore(),
        logger=logger,
    )

    with (
        caplog.at_level(logging.ERROR, logger="test.dms.sdk.failure"),
        pytest.raises(ConsistencyError),
    ):
        sdk.upload_document(
            UploadDocumentRequest(
                document_id="doc-log-fail",
                content=b"payload",
                filename="broken.txt",
                content_type="text/plain",
            ),
            partition=DEFAULT_PARTITION,
        )

    record = next(
        record
        for record in caplog.records
        if getattr(record, "dms_event", None) == "document.upload.metadata_error"
    )
    assert record.dms_document_id == "doc-log-fail"
    assert record.dms_storage_key.startswith(
        f"{partition_storage_prefix(DEFAULT_PARTITION)}doc-log-fail/"
    )
    assert record.dms_storage_key.endswith("/broken.txt")
    assert record.dms_error_type == "RuntimeError"
