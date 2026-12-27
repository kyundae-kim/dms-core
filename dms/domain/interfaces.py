from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, BinaryIO, Protocol, runtime_checkable

from dms.domain.models import (
    DocumentMetadata,
    DocumentPartition,
    DocumentStatus,
    DocumentVersionSnapshot,
    UploadAttempt,
    UploadOperation,
    UploadOperationClaim,
    UploadOperationState,
)


@dataclass(slots=True, kw_only=True)
class PutObjectRequest:
    document_id: str
    storage_key: str
    content: bytes
    content_type: str
    filename: str
    checksum: str | None = None
    metadata: dict[str, Any] | None = None


@dataclass(slots=True, kw_only=True)
class PutObjectStreamRequest:
    document_id: str
    storage_key: str
    stream: BinaryIO
    size: int
    chunk_size: int
    content_type: str
    filename: str
    checksum: str | None = None
    metadata: dict[str, Any] | None = None


class AsyncBinaryReader(Protocol):
    async def read(self, size: int = -1, /) -> bytes: ...


@dataclass(slots=True, kw_only=True)
class AsyncPutObjectStreamRequest:
    document_id: str
    storage_key: str
    stream: AsyncBinaryReader
    size: int
    chunk_size: int
    content_type: str
    filename: str
    checksum: str | None = None
    metadata: dict[str, Any] | None = None


@dataclass(slots=True, kw_only=True)
class StoredObject:
    document_id: str
    storage_key: str
    content: bytes
    content_type: str
    filename: str
    size: int
    checksum: str | None = None


@dataclass(slots=True, kw_only=True)
class StoredObjectStream:
    document_id: str
    storage_key: str
    stream: BinaryIO
    content_type: str
    filename: str
    size: int
    checksum: str | None = None


@dataclass(slots=True, kw_only=True)
class AsyncStoredObjectStream:
    document_id: str
    storage_key: str
    stream: AsyncBinaryReader
    content_type: str
    filename: str
    size: int
    close_callback: Callable[[], Awaitable[object] | object] | None = None
    checksum: str | None = None


class MetadataConflictError(Exception):
    """Raised by a metadata store when a document identifier conflicts."""


class MetadataStore(Protocol):
    def allocate_document_id(self) -> str: ...

    def save_metadata(self, metadata: DocumentMetadata) -> DocumentMetadata: ...

    def update_metadata(self, metadata: DocumentMetadata) -> DocumentMetadata: ...

    def get_metadata(
        self,
        document_id: str,
        *,
        partition: DocumentPartition,
    ) -> DocumentMetadata: ...

    def list_metadata(
        self,
        *,
        offset: int,
        limit: int,
        partition: DocumentPartition,
        status: DocumentStatus | None = None,
        excluded_statuses: tuple[DocumentStatus, ...] = (),
    ) -> list[DocumentMetadata]: ...

    def list_metadata_page(
        self,
        *,
        partition: DocumentPartition,
        after_created_at: datetime | None = None,
        after_document_id: str | None = None,
        limit: int,
        status: DocumentStatus | None = None,
        excluded_statuses: tuple[DocumentStatus, ...] = (),
    ) -> list[DocumentMetadata]: ...

    def mark_deleted(
        self,
        document_id: str,
        *,
        partition: DocumentPartition,
    ) -> DocumentMetadata: ...

    def hard_delete(
        self, document_id: str, *, partition: DocumentPartition
    ) -> None: ...

    def clear_all(self) -> int: ...

    def clear_partition(self, *, partition: DocumentPartition) -> int: ...

    def exists(self, document_id: str) -> bool: ...


class ObjectStore(Protocol):
    def put_object(self, request: PutObjectRequest) -> str: ...

    def put_object_stream(self, request: PutObjectStreamRequest) -> str: ...

    def get_object(self, document_id: str, storage_key: str) -> StoredObject: ...

    def get_object_stream(
        self, document_id: str, storage_key: str
    ) -> StoredObjectStream: ...

    def delete_object(self, document_id: str, storage_key: str) -> None: ...

    def clear_all(self) -> int: ...

    def clear_partition(self, *, partition: DocumentPartition) -> int: ...

    def object_exists(self, document_id: str, storage_key: str) -> bool: ...


class UploadOperationStore(Protocol):
    def get(self, *, scope: str, idempotency_key: str) -> UploadOperation: ...

    def claim(
        self, *, scope: str, idempotency_key: str, fingerprint: str, document_id: str
    ) -> UploadOperationClaim: ...

    def mark_succeeded(self, *, scope: str, idempotency_key: str) -> None: ...

    def mark_failed(self, *, scope: str, idempotency_key: str) -> None: ...

    def clear_all(self, *, scope_prefix: str | None = None) -> int: ...


class AsyncMetadataStore(Protocol):
    async def allocate_document_id(self) -> str: ...

    async def save_metadata(self, metadata: DocumentMetadata) -> DocumentMetadata: ...

    async def update_metadata(self, metadata: DocumentMetadata) -> DocumentMetadata: ...

    async def get_metadata(
        self,
        document_id: str,
        *,
        partition: DocumentPartition,
    ) -> DocumentMetadata: ...

    async def list_metadata(
        self,
        *,
        offset: int,
        limit: int,
        partition: DocumentPartition,
        status: DocumentStatus | None = None,
        excluded_statuses: tuple[DocumentStatus, ...] = (),
    ) -> list[DocumentMetadata]: ...

    async def list_metadata_page(
        self,
        *,
        partition: DocumentPartition,
        after_created_at: datetime | None = None,
        after_document_id: str | None = None,
        limit: int,
        status: DocumentStatus | None = None,
        excluded_statuses: tuple[DocumentStatus, ...] = (),
    ) -> list[DocumentMetadata]: ...

    async def mark_deleted(
        self,
        document_id: str,
        *,
        partition: DocumentPartition,
    ) -> DocumentMetadata: ...

    async def hard_delete(
        self,
        document_id: str,
        *,
        partition: DocumentPartition,
    ) -> None: ...

    async def clear_all(self) -> int: ...

    async def clear_partition(self, *, partition: DocumentPartition) -> int: ...

    async def exists(self, document_id: str) -> bool: ...


@runtime_checkable
class AsyncVersionMetadataStore(AsyncMetadataStore, Protocol):
    """Atomic document and history operations for an asynchronous metadata store."""

    async def compare_and_update(
        self, expected: DocumentMetadata, replacement: DocumentMetadata
    ) -> DocumentMetadata: ...

    async def append_version(
        self, expected: DocumentMetadata, replacement: DocumentMetadata
    ) -> DocumentVersionSnapshot: ...

    async def list_versions(
        self, document_id: str, *, partition: DocumentPartition
    ) -> list[DocumentVersionSnapshot]: ...

    async def begin_purge(self, expected: DocumentMetadata) -> DocumentMetadata: ...

    async def finish_purge(self, expected: DocumentMetadata) -> None: ...

    async def has_pending_purge(
        self, document_id: str, *, partition: DocumentPartition
    ) -> bool: ...


class AsyncObjectStore(Protocol):
    async def put_object(self, request: PutObjectRequest) -> str: ...

    async def put_object_stream(self, request: AsyncPutObjectStreamRequest) -> str: ...

    async def get_object(self, document_id: str, storage_key: str) -> StoredObject: ...

    async def get_object_stream(
        self, document_id: str, storage_key: str
    ) -> AsyncStoredObjectStream: ...

    async def delete_object(self, document_id: str, storage_key: str) -> None: ...

    async def clear_all(self) -> int: ...

    async def clear_partition(self, *, partition: DocumentPartition) -> int: ...

    async def object_exists(self, document_id: str, storage_key: str) -> bool: ...


class AsyncUploadOperationStore(Protocol):
    async def get(self, *, scope: str, idempotency_key: str) -> UploadOperation: ...

    async def claim(
        self, *, scope: str, idempotency_key: str, fingerprint: str, document_id: str
    ) -> UploadOperationClaim: ...

    async def mark_succeeded(self, *, scope: str, idempotency_key: str) -> None: ...

    async def mark_failed(self, *, scope: str, idempotency_key: str) -> None: ...

    async def clear_all(self, *, scope_prefix: str | None = None) -> int: ...


@runtime_checkable
class AsyncRecoverableUploadOperationStore(AsyncUploadOperationStore, Protocol):
    async def get_attempt(self, operation: UploadOperation) -> UploadAttempt | None: ...

    async def save_attempt(
        self, operation: UploadOperation, attempt: UploadAttempt
    ) -> UploadAttempt: ...

    async def transition(
        self, operation: UploadOperation, *, state: UploadOperationState
    ) -> UploadOperation: ...
