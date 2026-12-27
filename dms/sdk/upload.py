from __future__ import annotations

import asyncio
import inspect
import json
import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from time import perf_counter
from typing import BinaryIO, cast
from uuid import uuid4

from dms._async import complete_on_cancel
from dms.domain.interfaces import (
    AsyncBinaryReader,
    AsyncMetadataStore,
    AsyncObjectStore,
    AsyncPutObjectStreamRequest,
    AsyncRecoverableUploadOperationStore,
    AsyncUploadOperationStore,
    AsyncVersionMetadataStore,
    MetadataConflictError,
    MetadataStore,
    ObjectStore,
    PutObjectRequest,
    PutObjectStreamRequest,
    UploadOperationStore,
)
from dms.domain.models import (
    DocumentMetadata,
    DocumentPartition,
    DocumentStatus,
    DocumentVersionSnapshot,
    UploadAttempt,
    UploadOperation,
    UploadOperationState,
)
from dms.sdk.contracts import (
    _LoggingMixin,
    partition_operation_scope,
    partition_storage_prefix,
)
from dms.sdk.documents import _canonical_json, _validate_extra_metadata
from dms.sdk.errors import (
    ConfigurationError,
    ConsistencyError,
    DuplicateDocumentError,
    IdempotencyConflictError,
    IdempotencyInProgressError,
    MetadataStoreError,
    PayloadTooLargeError,
    StorageError,
    UploadOperationNotFoundError,
    ValidationError,
)
from dms.sdk.types import (
    AsyncUploadDocumentStreamRequest,
    UploadDocumentRequest,
    UploadDocumentResult,
    UploadDocumentStreamRequest,
    UploadOperationResult,
    UploadRecoveryResult,
    public_metadata,
)

_STREAM_CHUNK_SIZE = 65536


def build_upload_fingerprint(
    *,
    checksum: str,
    filename: str,
    content_type: str,
    size: int,
    document_id: str | None,
    partition: DocumentPartition,
) -> str:
    payload = {
        "checksum": checksum.lower(),
        "filename": filename,
        "content_type": content_type,
        "size": size,
        "document_id": document_id,
        "partition": partition.to_dict(),
    }
    serialized = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode()
    return sha256(serialized).hexdigest()


class _UploadStreamProgress:
    def __init__(self, expected_size: int) -> None:
        self._expected_size = expected_size
        self.bytes_read = 0
        self.reached_eof = False
        self._hash = sha256()

    def _read_size(self, size: int) -> int:
        remaining = self._expected_size - self.bytes_read
        return remaining if size < 0 else min(size, remaining)

    def _track(self, value: object, size: int) -> bytes:
        chunk = self._validate_chunk(value, size)
        self.reached_eof = not chunk
        self.bytes_read += len(chunk)
        self._hash.update(chunk)
        return chunk

    @staticmethod
    def _validate_chunk(chunk: object, size: int) -> bytes:
        if not isinstance(chunk, bytes):
            raise ValidationError("stream.read() must return bytes")
        if len(chunk) > size:
            raise ValidationError("stream.read() returned more bytes than requested")
        return chunk

    def size_mismatch_error(self) -> ValidationError:
        return ValidationError(
            f"Stream size mismatch: declared {self._expected_size} bytes, "
            f"read {self.bytes_read}"
        )

    def _verify_count(self) -> None:
        if self.bytes_read != self._expected_size:
            raise self.size_mismatch_error()

    def _finish_checksum(self, extra: object) -> str:
        if self._validate_chunk(extra, 1):
            raise ValidationError(
                f"Stream size mismatch: input exceeds the declared {self._expected_size} bytes"
            )
        return self._hash.hexdigest()


class _HashingReader(_UploadStreamProgress):
    def __init__(self, stream: BinaryIO, expected_size: int) -> None:
        super().__init__(expected_size)
        self._stream = stream

    def read(self, size: int = -1) -> bytes:
        read_size = self._read_size(size)
        if read_size == 0:
            return b""
        return self._track(self._stream.read(read_size), read_size)

    def verified_checksum(self) -> str:
        self._verify_count()
        return self._finish_checksum(self._stream.read(1))


class _AsyncHashingReader(_UploadStreamProgress):
    def __init__(
        self, stream: AsyncBinaryReader | BinaryIO, expected_size: int
    ) -> None:
        super().__init__(expected_size)
        self._stream = stream

    async def _read(self, size: int) -> object:
        read = self._stream.read
        if inspect.iscoroutinefunction(read):
            return await read(size)
        result = await asyncio.to_thread(read, size)
        return await result if inspect.isawaitable(result) else result

    async def read(self, size: int = -1, /) -> bytes:
        read_size = self._read_size(size)
        if read_size == 0:
            return b""
        return self._track(await self._read(read_size), read_size)

    async def verified_checksum(self) -> str:
        self._verify_count()
        return self._finish_checksum(await self._read(1))


class UploadService(_LoggingMixin):
    """Owns upload, streaming, rollback, and idempotency behavior."""

    def __init__(
        self,
        *,
        metadata_store: MetadataStore,
        object_store: ObjectStore,
        logger: logging.Logger,
        max_file_size: int | None,
        operation_store: UploadOperationStore | None,
        get_internal_metadata: Callable[[str], DocumentMetadata],
    ) -> None:
        self._metadata_store = metadata_store
        self._object_store = object_store
        self._logger = logger
        self._max_file_size = max_file_size
        self._operation_store = operation_store
        self._get_internal_metadata = get_internal_metadata

    def upload_document(
        self,
        request: UploadDocumentRequest,
        *,
        partition: DocumentPartition,
    ) -> UploadDocumentResult:
        self._validate_common_upload_fields(request)
        self._validate_partition(partition)
        self._validate_upload_request(request)
        self._validate_file_size(len(request.content))
        checksum = sha256(request.content).hexdigest()
        return self._idempotent_upload(request, checksum, partition=partition)

    def _upload_document(
        self,
        request: UploadDocumentRequest,
        *,
        partition: DocumentPartition,
    ) -> UploadDocumentResult:
        started = perf_counter()
        document_id = request.document_id or self._allocate_document_id()
        if self._metadata_store.exists(document_id):
            self._log_warning(
                "document.upload.duplicate",
                document_id=document_id,
                filename=request.filename,
            )
            raise DuplicateDocumentError(f"Document already exists: {document_id}")
        checksum = request.checksum or sha256(request.content).hexdigest()
        storage_key = self._build_storage_key(
            document_id=document_id,
            filename=request.filename,
            partition=partition,
        )
        try:
            stored_key = self._object_store.put_object(
                PutObjectRequest(
                    document_id=document_id,
                    storage_key=storage_key,
                    content=request.content,
                    content_type=request.content_type,
                    filename=request.filename,
                    checksum=checksum,
                    metadata=request.metadata,
                )
            )
        except Exception as exc:
            self._log_exception(
                "document.upload.storage_error",
                exc,
                document_id=document_id,
                filename=request.filename,
                duration_ms=(perf_counter() - started) * 1000,
            )
            raise StorageError(
                f"Failed to store document content for {document_id}"
            ) from exc
        try:
            saved = self._save_uploaded_metadata(
                request,
                document_id,
                stored_key,
                len(request.content),
                checksum,
                partition=partition,
            )
        except Exception as exc:
            try:
                self._object_store.delete_object(document_id, stored_key)
            except Exception as cleanup_exc:
                self._log_exception(
                    "document.upload.rollback_failed",
                    cleanup_exc,
                    document_id=document_id,
                    storage_key=stored_key,
                    duration_ms=(perf_counter() - started) * 1000,
                )
                raise ConsistencyError(
                    f"Failed to persist metadata and failed to clean up content for {document_id}"
                ) from cleanup_exc
            self._log_exception(
                "document.upload.metadata_error",
                exc,
                document_id=document_id,
                storage_key=stored_key,
                duration_ms=(perf_counter() - started) * 1000,
            )
            if isinstance(exc, MetadataConflictError):
                raise DuplicateDocumentError(
                    f"Document already exists: {document_id}"
                ) from exc
            raise ConsistencyError(
                f"Failed to persist metadata for {document_id}; object storage was rolled back"
            ) from exc
        self._log_info(
            "document.upload.succeeded",
            document_id=document_id,
            storage_key=stored_key,
            content_type=request.content_type,
            file_size=len(request.content),
            duration_ms=(perf_counter() - started) * 1000,
        )
        return UploadDocumentResult(
            document_id=document_id, metadata=public_metadata(saved), created=True
        )

    def upload_document_stream(
        self,
        request: UploadDocumentStreamRequest,
        *,
        partition: DocumentPartition,
    ) -> UploadDocumentResult:
        self._validate_common_upload_fields(request)
        self._validate_stream_upload_request(request)
        self._validate_partition(partition)
        self._validate_file_size(request.size)
        return self._upload_document_stream(request, partition=partition)

    def _upload_document_stream(
        self,
        request: UploadDocumentStreamRequest,
        *,
        partition: DocumentPartition,
    ) -> UploadDocumentResult:
        document_id = request.document_id or self._allocate_document_id()
        if self._metadata_store.exists(document_id):
            raise DuplicateDocumentError(f"Document already exists: {document_id}")
        storage_key = self._build_storage_key(
            document_id=document_id,
            filename=request.filename,
            partition=partition,
        )
        tracked = _HashingReader(request.stream, request.size)
        stored_key: str | None = None
        try:
            stored_key = self._object_store.put_object_stream(
                PutObjectStreamRequest(
                    document_id=document_id,
                    storage_key=storage_key,
                    stream=cast(BinaryIO, tracked),
                    size=request.size,
                    chunk_size=_STREAM_CHUNK_SIZE,
                    content_type=request.content_type,
                    filename=request.filename,
                    metadata=request.metadata,
                )
            )
            checksum = tracked.verified_checksum()
        except Exception as exc:
            if stored_key is not None:
                self._delete_uploaded_best_effort(document_id, stored_key)
            if isinstance(exc, ValidationError):
                raise
            if tracked.reached_eof:
                raise tracked.size_mismatch_error() from exc
            raise StorageError(
                f"Failed to store document content for {document_id}"
            ) from exc
        try:
            saved = self._save_uploaded_metadata(
                request,
                document_id,
                stored_key,
                request.size,
                checksum,
                partition=partition,
            )
        except Exception as exc:
            self._delete_uploaded_best_effort(document_id, stored_key)
            if isinstance(exc, MetadataConflictError):
                raise DuplicateDocumentError(
                    f"Document already exists: {document_id}"
                ) from exc
            raise ConsistencyError(
                f"Failed to persist metadata for {document_id}; object storage was rolled back"
            ) from exc
        return UploadDocumentResult(
            document_id=document_id, metadata=public_metadata(saved), created=True
        )

    def get_upload_operation(
        self,
        *,
        scope: str,
        idempotency_key: str,
        partition: DocumentPartition,
    ) -> UploadOperationResult:
        if not scope.strip() or not idempotency_key.strip():
            raise ValidationError("scope and idempotency_key must not be empty")
        self._validate_partition(partition)
        if self._operation_store is None:
            raise ValidationError(
                "upload operation reads require a persistent operation store"
            )
        resolved_scope = partition_operation_scope(partition, scope)
        try:
            operation = self._operation_store.get(
                scope=resolved_scope,
                idempotency_key=idempotency_key,
            )
        except LookupError as exc:
            raise UploadOperationNotFoundError(
                f"Upload operation not found for scope {scope!r} and key {idempotency_key!r}"
            ) from exc
        except Exception as exc:
            raise MetadataStoreError("Failed to load upload operation") from exc
        return UploadOperationResult(
            scope=scope,
            idempotency_key=operation.idempotency_key,
            document_id=operation.document_id,
            state=operation.state,
            created_at=operation.created_at,
            updated_at=operation.updated_at,
        )

    def _idempotent_upload(
        self,
        request: UploadDocumentRequest,
        checksum: str,
        *,
        partition: DocumentPartition,
    ) -> UploadDocumentResult:
        key = request.idempotency_key
        if key is None:
            return self._upload_document(request, partition=partition)
        if not key.strip():
            raise ValidationError("idempotency_key must not be empty")
        if self._operation_store is None:
            raise ValidationError("idempotency requires a persistent operation store")
        scope = request.idempotency_scope
        if scope is not None and not scope.strip():
            raise ValidationError("idempotency_scope must not be empty")
        if scope is None:
            raise ValidationError(
                "idempotency_scope is required when idempotency_key is used"
            )
        resolved_scope = partition_operation_scope(partition, scope)
        fingerprint = build_upload_fingerprint(
            checksum=checksum,
            filename=request.filename,
            content_type=request.content_type,
            size=len(request.content),
            document_id=request.document_id,
            partition=partition,
        )
        generated_id = request.document_id or self._allocate_document_id()
        claim = self._operation_store.claim(
            scope=resolved_scope,
            idempotency_key=key,
            fingerprint=fingerprint,
            document_id=generated_id,
        )
        if not claim.claimed:
            if claim.operation.state in (
                UploadOperationState.PENDING,
                UploadOperationState.RECOVERING,
            ):
                raise IdempotencyInProgressError(
                    "Upload with this idempotency key is in progress"
                )
            metadata = self._get_internal_metadata(
                claim.operation.document_id,
                partition=partition,
            )
            return UploadDocumentResult(
                document_id=metadata.document_id,
                metadata=public_metadata(metadata),
                created=False,
            )
        try:
            result = self._upload_document(
                replace(request, document_id=claim.operation.document_id),
                partition=partition,
            )
            self._operation_store.mark_succeeded(
                scope=resolved_scope,
                idempotency_key=key,
            )
            return result
        except Exception:
            try:
                self._operation_store.mark_failed(
                    scope=resolved_scope,
                    idempotency_key=key,
                )
            except Exception:
                self._logger.exception(
                    "upload idempotency failure state could not be persisted"
                )
            raise

    def _save_uploaded_metadata(
        self,
        request: UploadDocumentRequest | UploadDocumentStreamRequest,
        document_id: str,
        storage_key: str,
        file_size: int,
        checksum: str,
        *,
        partition: DocumentPartition,
    ) -> DocumentMetadata:
        now = datetime.now(UTC)
        return self._metadata_store.save_metadata(
            DocumentMetadata(
                document_id=document_id,
                original_filename=request.filename,
                content_type=request.content_type,
                file_size=file_size,
                storage_key=storage_key,
                checksum=checksum,
                status=DocumentStatus.AVAILABLE,
                created_at=now,
                updated_at=now,
                created_by=request.created_by,
                partition=partition,
                extra_metadata=request.metadata if request.metadata is not None else {},
            )
        )

    def _validate_file_size(self, size: int) -> None:
        if self._max_file_size is not None and size > self._max_file_size:
            raise PayloadTooLargeError(
                f"Document size exceeds maximum of {self._max_file_size} bytes"
            )

    def _allocate_document_id(self) -> str:
        try:
            document_id = self._metadata_store.allocate_document_id()
        except Exception as exc:
            raise MetadataStoreError(
                "Failed to allocate a document identifier"
            ) from exc
        if not isinstance(document_id, str) or not document_id.strip():
            raise MetadataStoreError(
                "Metadata store returned an invalid document identifier"
            )
        return document_id

    def _delete_uploaded_best_effort(self, document_id: str, storage_key: str) -> None:
        try:
            self._object_store.delete_object(document_id, storage_key)
        except Exception as exc:
            raise ConsistencyError(
                f"Failed to roll back object content for {document_id}"
            ) from exc

    @classmethod
    def _validate_stream_upload_request(
        cls, request: UploadDocumentStreamRequest | AsyncUploadDocumentStreamRequest
    ) -> None:
        if type(request.size) is not int or request.size <= 0:
            raise ValidationError("size must be positive")
        if not callable(getattr(request.stream, "read", None)):
            raise ValidationError("stream must be a readable binary file")
        cls._validate_upload_fields(request.filename, request.content_type)

    @classmethod
    def _validate_common_upload_fields(cls, request: object) -> None:
        filename = getattr(request, "filename", None)
        content_type = getattr(request, "content_type", None)
        metadata = getattr(request, "metadata", None)
        if not isinstance(filename, str):
            raise ValidationError("filename must be a string")
        if not isinstance(content_type, str):
            raise ValidationError("content_type must be a string")
        if metadata is not None and not isinstance(metadata, dict):
            raise ValidationError("metadata must be a dictionary or None")
        if metadata is not None:
            try:
                json.dumps(metadata, allow_nan=False)
            except (TypeError, ValueError) as exc:
                raise ValidationError(
                    "metadata must contain JSON-serializable values"
                ) from exc
        cls._validate_upload_fields(filename, content_type)
        for field_name in (
            "document_id",
            "created_by",
            "idempotency_key",
            "idempotency_scope",
        ):
            value = getattr(request, field_name, None)
            if value is not None and not isinstance(value, str):
                raise ValidationError(f"{field_name} must be a string")
            if value is not None and not value.strip():
                raise ValidationError(f"{field_name} must not be empty")

    @staticmethod
    def _validate_partition(partition: DocumentPartition) -> None:
        if not isinstance(partition, DocumentPartition):
            raise ValidationError("partition must be a DocumentPartition")

    @classmethod
    def _validate_upload_request(cls, request: UploadDocumentRequest) -> None:
        if not request.content:
            raise ValidationError("Document content must not be empty")
        cls._validate_upload_fields(request.filename, request.content_type)

    @classmethod
    def _validate_upload_fields(cls, filename: str, content_type: str) -> None:
        if not filename.strip():
            raise ValidationError("filename must not be empty")
        if not content_type.strip():
            raise ValidationError("content_type must not be empty")
        if cls._sanitize_filename(filename) in {".", ""}:
            raise ValidationError("filename must not normalize to '.' or empty")

    @classmethod
    def _build_storage_key(
        cls,
        *,
        document_id: str,
        filename: str,
        partition: DocumentPartition,
    ) -> str:
        prefix = partition_storage_prefix(partition)
        # A competing upload may write before either metadata insert commits.
        # Its rollback must only remove the object written by that attempt.
        return f"{prefix}{document_id}/{uuid4().hex}/{cls._sanitize_filename(filename)}"

    @staticmethod
    def _sanitize_filename(filename: str) -> str:
        return filename.strip().replace("..", ".").replace("/", "-").replace("\\", "-")


class AsyncUploadService(_LoggingMixin):
    """Async upload behavior matching the synchronous upload service."""

    def __init__(
        self,
        *,
        metadata_store: AsyncMetadataStore,
        object_store: AsyncObjectStore,
        logger: logging.Logger,
        max_file_size: int | None,
        operation_store: AsyncUploadOperationStore | None,
        get_internal_metadata,
    ) -> None:
        self._metadata_store = metadata_store
        self._object_store = object_store
        self._logger = logger
        self._max_file_size = max_file_size
        self._operation_store = operation_store
        self._get_internal_metadata = get_internal_metadata

    async def upload_version(
        self,
        request: UploadDocumentRequest,
        *,
        current: DocumentMetadata,
        store: AsyncVersionMetadataStore,
    ) -> DocumentVersionSnapshot:
        UploadService._validate_common_upload_fields(request)
        UploadService._validate_upload_request(request)
        self._validate_file_size(len(request.content))
        document_id = current.document_id
        checksum = sha256(request.content).hexdigest()
        storage_key = UploadService._build_storage_key(
            document_id=document_id,
            filename=request.filename,
            partition=current.partition,
        )
        try:
            stored_key = await self._put_document_content(
                request, document_id, storage_key, checksum
            )
        except Exception as exc:
            await self._delete_uploaded_best_effort(
                document_id, storage_key, if_present=True
            )
            raise StorageError(
                f"Failed to store a new version for {document_id}"
            ) from exc
        replacement = replace(
            current,
            original_filename=request.filename,
            content_type=request.content_type,
            file_size=len(request.content),
            storage_key=stored_key,
            checksum=checksum,
            updated_at=datetime.now(UTC),
            extra_metadata=request.metadata
            if request.metadata is not None
            else current.extra_metadata,
        )
        try:
            return await store.append_version(current, replacement)
        except Exception as exc:
            if not isinstance(exc, MetadataConflictError):
                try:
                    committed = await self._find_committed_version(
                        store, document_id, stored_key, partition=current.partition
                    )
                except Exception as confirmation_error:
                    self._log_exception(
                        "document.version.commit_unconfirmed",
                        confirmation_error,
                        document_id=document_id,
                        storage_key=stored_key,
                    )
                    raise ConsistencyError(
                        f"Could not confirm the new version commit for {document_id}"
                    ) from confirmation_error
                if committed is not None:
                    return committed
            await self._delete_uploaded_best_effort(document_id, stored_key)
            raise ConsistencyError(
                f"Failed to commit the new version for {document_id}"
            ) from exc

    async def _put_document_content(
        self,
        request: UploadDocumentRequest,
        document_id: str,
        storage_key: str,
        checksum: str,
    ) -> str:
        return await self._object_store.put_object(
            PutObjectRequest(
                document_id=document_id,
                storage_key=storage_key,
                content=request.content,
                content_type=request.content_type,
                filename=request.filename,
                checksum=checksum,
                metadata=request.metadata,
            )
        )

    async def upload_document(
        self,
        request: UploadDocumentRequest,
        *,
        partition: DocumentPartition,
    ) -> UploadDocumentResult:
        UploadService._validate_common_upload_fields(request)
        UploadService._validate_partition(partition)
        UploadService._validate_upload_request(request)
        self._validate_file_size(len(request.content))
        checksum = sha256(request.content).hexdigest()
        return await complete_on_cancel(
            self._idempotent_upload(request, checksum, partition=partition)
        )

    async def _upload_document(
        self,
        request: UploadDocumentRequest,
        *,
        partition: DocumentPartition,
        staged_key: str | None = None,
    ) -> UploadDocumentResult:
        started = perf_counter()
        document_id = request.document_id or await self._allocate_document_id()
        if await self._metadata_store.exists(document_id):
            self._log_warning(
                "document.upload.duplicate",
                document_id=document_id,
                filename=request.filename,
            )
            raise DuplicateDocumentError(f"Document already exists: {document_id}")
        checksum = request.checksum or sha256(request.content).hexdigest()
        storage_key = staged_key or UploadService._build_storage_key(
            document_id=document_id,
            filename=request.filename,
            partition=partition,
        )
        try:
            stored_key = await self._put_document_content(
                request, document_id, storage_key, checksum
            )
        except Exception as exc:
            self._log_exception(
                "document.upload.storage_error",
                exc,
                document_id=document_id,
                filename=request.filename,
                duration_ms=(perf_counter() - started) * 1000,
            )
            await self._delete_uploaded_best_effort(
                document_id, storage_key, if_present=True
            )
            raise StorageError(
                f"Failed to store document content for {document_id}"
            ) from exc
        if staged_key is not None and stored_key != staged_key:
            await self._delete_uploaded_best_effort(document_id, stored_key)
            raise ConsistencyError(
                f"Object store did not retain the staged key for {document_id}"
            )
        try:
            saved = await self._save_uploaded_metadata(
                request,
                document_id,
                stored_key,
                len(request.content),
                checksum,
                partition=partition,
            )
        except Exception as exc:
            self._log_exception(
                "document.upload.metadata_error",
                exc,
                document_id=document_id,
                storage_key=stored_key,
                duration_ms=(perf_counter() - started) * 1000,
            )
            raise
        self._log_info(
            "document.upload.succeeded",
            document_id=document_id,
            storage_key=stored_key,
            content_type=request.content_type,
            file_size=len(request.content),
            duration_ms=(perf_counter() - started) * 1000,
        )
        return UploadDocumentResult(
            document_id=document_id,
            metadata=public_metadata(saved),
            created=True,
        )

    async def upload_document_stream(
        self,
        request: UploadDocumentStreamRequest | AsyncUploadDocumentStreamRequest,
        *,
        partition: DocumentPartition,
    ) -> UploadDocumentResult:
        UploadService._validate_common_upload_fields(request)
        UploadService._validate_stream_upload_request(request)
        UploadService._validate_partition(partition)
        self._validate_file_size(request.size)
        return await complete_on_cancel(
            self._upload_document_stream(request, partition=partition)
        )

    async def _upload_document_stream(
        self,
        request: UploadDocumentStreamRequest | AsyncUploadDocumentStreamRequest,
        *,
        partition: DocumentPartition,
    ) -> UploadDocumentResult:
        document_id = request.document_id or await self._allocate_document_id()
        if await self._metadata_store.exists(document_id):
            raise DuplicateDocumentError(f"Document already exists: {document_id}")
        storage_key = UploadService._build_storage_key(
            document_id=document_id,
            filename=request.filename,
            partition=partition,
        )
        tracked = _AsyncHashingReader(request.stream, request.size)
        stored_key: str | None = None
        try:
            stored_key = await self._object_store.put_object_stream(
                AsyncPutObjectStreamRequest(
                    document_id=document_id,
                    storage_key=storage_key,
                    stream=tracked,
                    size=request.size,
                    chunk_size=_STREAM_CHUNK_SIZE,
                    content_type=request.content_type,
                    filename=request.filename,
                    metadata=request.metadata,
                )
            )
            checksum = await tracked.verified_checksum()
        except Exception as exc:
            await self._delete_uploaded_best_effort(
                document_id, stored_key or storage_key, if_present=stored_key is None
            )
            if isinstance(exc, ValidationError):
                raise
            if tracked.reached_eof:
                raise tracked.size_mismatch_error() from exc
            raise StorageError(
                f"Failed to store document content for {document_id}"
            ) from exc
        saved = await self._save_uploaded_metadata(
            request,
            document_id,
            stored_key,
            request.size,
            checksum,
            partition=partition,
        )
        return UploadDocumentResult(
            document_id=document_id,
            metadata=public_metadata(saved),
            created=True,
        )

    async def get_upload_operation(
        self,
        *,
        scope: str,
        idempotency_key: str,
        partition: DocumentPartition,
    ) -> UploadOperationResult:
        operation = await self._load_upload_operation(scope, idempotency_key, partition)
        return self._project_operation(scope, operation)

    async def _load_upload_operation(
        self, scope: str, idempotency_key: str, partition: DocumentPartition
    ) -> UploadOperation:
        if (
            not isinstance(scope, str)
            or not scope.strip()
            or not isinstance(idempotency_key, str)
            or not idempotency_key.strip()
        ):
            raise ValidationError("scope and idempotency_key must not be empty")
        UploadService._validate_partition(partition)
        if self._operation_store is None:
            raise ValidationError(
                "upload operation reads require a persistent operation store"
            )
        resolved_scope = partition_operation_scope(partition, scope)
        try:
            return await self._operation_store.get(
                scope=resolved_scope,
                idempotency_key=idempotency_key,
            )
        except LookupError as exc:
            raise UploadOperationNotFoundError(
                f"Upload operation not found for scope {scope!r} and key {idempotency_key!r}"
            ) from exc
        except Exception as exc:
            raise MetadataStoreError("Failed to load upload operation") from exc

    @staticmethod
    def _project_operation(
        scope: str, operation: UploadOperation
    ) -> UploadOperationResult:
        return UploadOperationResult(
            scope=scope,
            idempotency_key=operation.idempotency_key,
            document_id=operation.document_id,
            state=operation.state,
            created_at=operation.created_at,
            updated_at=operation.updated_at,
        )

    async def reconcile_upload_operation(
        self,
        *,
        scope: str,
        idempotency_key: str,
        partition: DocumentPartition,
        dry_run: bool,
        abandoned: bool,
    ) -> UploadRecoveryResult:
        store = self._operation_store
        if not isinstance(store, AsyncRecoverableUploadOperationStore):
            raise ConfigurationError(
                "upload recovery requires a recoverable operation store"
            )
        operation = await self._load_upload_operation(scope, idempotency_key, partition)
        attempt = await store.get_attempt(operation)
        committed = await self._find_attempt_metadata(operation, attempt, partition)
        object_exists = None
        if attempt is not None:
            try:
                object_exists = await self._object_store.object_exists(
                    operation.document_id, attempt.storage_key
                )
            except Exception as exc:
                raise StorageError("Failed to inspect staged upload content") from exc
        target = (
            UploadOperationState.SUCCEEDED
            if committed is not None and object_exists
            else UploadOperationState.FAILED
        )
        if operation.state is UploadOperationState.SUCCEEDED and committed is None:
            # A completed upload remains complete after an intentional document purge.
            target = UploadOperationState.SUCCEEDED
        needs_cleanup = committed is None and object_exists is True
        needs_change = needs_cleanup or target != operation.state
        requires_abandoned = operation.state is UploadOperationState.RECOVERING or (
            operation.state is UploadOperationState.PENDING
            and target is UploadOperationState.FAILED
        )
        if not dry_run and requires_abandoned and not abandoned:
            raise IdempotencyInProgressError(
                "Confirm that the interrupted upload worker has stopped before recovering its claim"
            )
        if not dry_run and needs_change:
            if needs_cleanup:
                operation = await store.transition(
                    operation, state=UploadOperationState.RECOVERING
                )
                try:
                    await self._object_store.delete_object(
                        operation.document_id, attempt.storage_key
                    )
                except Exception as exc:
                    await store.transition(operation, state=target)
                    raise StorageError(
                        "Failed to clean the staged upload content"
                    ) from exc
                object_exists = False
            operation = await store.transition(operation, state=target)
        return UploadRecoveryResult(
            operation=self._project_operation(scope, operation),
            target_state=target,
            metadata_exists=committed is not None,
            object_exists=object_exists,
            applied=not dry_run and needs_change,
            requires_abandoned=requires_abandoned,
        )

    async def _find_attempt_metadata(
        self,
        operation: UploadOperation,
        attempt: UploadAttempt | None,
        partition: DocumentPartition,
    ) -> DocumentMetadata | None:
        if attempt is None:
            return None
        return await self._find_committed_metadata(
            operation.document_id, attempt.storage_key, partition=partition
        )

    async def _find_committed_metadata(
        self, document_id: str, storage_key: str, *, partition: DocumentPartition
    ) -> DocumentMetadata | None:
        store = self._metadata_store
        if isinstance(store, AsyncVersionMetadataStore):
            version = await self._find_committed_version(
                store, document_id, storage_key, partition=partition
            )
            return version.metadata if version is not None else None
        try:
            current = await store.get_metadata(document_id, partition=partition)
        except LookupError:
            return None
        if current.storage_key == storage_key:
            return current
        return None

    @staticmethod
    async def _find_committed_version(
        store: AsyncVersionMetadataStore,
        document_id: str,
        storage_key: str,
        *,
        partition: DocumentPartition,
    ) -> DocumentVersionSnapshot | None:
        try:
            snapshots = await store.list_versions(document_id, partition=partition)
        except LookupError:
            return None
        return min(
            (item for item in snapshots if item.metadata.storage_key == storage_key),
            key=lambda item: item.number,
            default=None,
        )

    async def _idempotent_upload(
        self,
        request: UploadDocumentRequest,
        checksum: str,
        *,
        partition: DocumentPartition,
    ) -> UploadDocumentResult:
        key = request.idempotency_key
        if key is None:
            return await self._upload_document(request, partition=partition)
        if not key.strip():
            raise ValidationError("idempotency_key must not be empty")
        if self._operation_store is None:
            raise ValidationError("idempotency requires a persistent operation store")
        scope = request.idempotency_scope
        if scope is not None and not scope.strip():
            raise ValidationError("idempotency_scope must not be empty")
        if scope is None:
            raise ValidationError(
                "idempotency_scope is required when idempotency_key is used"
            )
        resolved_scope = partition_operation_scope(partition, scope)
        store = self._operation_store
        recoverable = isinstance(store, AsyncRecoverableUploadOperationStore)
        if recoverable:
            request = replace(
                request,
                metadata=_validate_extra_metadata(
                    request.metadata if request.metadata is not None else {}
                ),
            )
        details = (
            sha256(
                _canonical_json(
                    [request.metadata, request.created_by, request.checksum]
                ).encode()
            ).hexdigest()
            if recoverable
            else ""
        )
        fingerprint = build_upload_fingerprint(
            checksum=checksum,
            filename=request.filename,
            content_type=request.content_type,
            size=len(request.content),
            document_id=request.document_id,
            partition=partition,
        )
        generated_id = request.document_id or await self._allocate_document_id()
        claim = await store.claim(
            scope=resolved_scope,
            idempotency_key=key,
            fingerprint=fingerprint,
            document_id=generated_id,
        )
        operation = claim.operation
        attempt = await store.get_attempt(operation) if recoverable else None
        if attempt is not None and attempt.request_details != details:
            if claim.claimed:
                await self._mark_upload(operation, UploadOperationState.FAILED)
            raise IdempotencyConflictError(
                "Idempotency key was used with different upload metadata"
            )
        if not claim.claimed:
            if operation.state in (
                UploadOperationState.PENDING,
                UploadOperationState.RECOVERING,
            ):
                raise IdempotencyInProgressError(
                    "Upload with this idempotency key is in progress"
                )
            if attempt is None:
                metadata = await self._get_internal_metadata(
                    operation.document_id, partition=partition
                )
            else:
                metadata = await self._find_attempt_metadata(
                    operation, attempt, partition
                )
                if metadata is None:
                    raise ConsistencyError(
                        "The completed upload no longer has its original document"
                    )
                return self._replay_upload(request, metadata)
            return UploadDocumentResult(
                document_id=metadata.document_id,
                metadata=public_metadata(metadata),
                created=False,
            )
        return await self._complete_idempotent_upload(
            request=replace(request, document_id=operation.document_id),
            operation=operation,
            attempt=attempt,
            details=details,
            partition=partition,
        )

    async def _complete_idempotent_upload(
        self,
        *,
        request: UploadDocumentRequest,
        operation: UploadOperation,
        attempt: UploadAttempt | None,
        details: str,
        partition: DocumentPartition,
    ) -> UploadDocumentResult:
        store = self._operation_store
        try:
            if attempt is None and isinstance(
                store, AsyncRecoverableUploadOperationStore
            ):
                attempt = await store.save_attempt(
                    operation,
                    UploadAttempt(
                        storage_key=UploadService._build_storage_key(
                            document_id=operation.document_id,
                            filename=request.filename,
                            partition=partition,
                        ),
                        request_details=details,
                    ),
                )
            committed = await self._find_attempt_metadata(operation, attempt, partition)
            if committed is None:
                result = await self._upload_document(
                    request,
                    partition=partition,
                    staged_key=attempt.storage_key if attempt is not None else None,
                )
            else:
                result = await self._repair_committed_upload(request, committed)
        except Exception, asyncio.CancelledError:
            try:
                await self._mark_upload(operation, UploadOperationState.FAILED)
            except Exception:
                self._logger.exception(
                    "upload idempotency failure state could not be persisted"
                )
            raise
        try:
            await self._mark_upload(operation, UploadOperationState.SUCCEEDED)
        except Exception as exc:
            raise MetadataStoreError(
                "Document committed, but its upload status could not be confirmed"
            ) from exc
        return result

    async def _mark_upload(
        self, operation: UploadOperation, state: UploadOperationState
    ) -> None:
        store = self._operation_store
        scope = operation.scope
        key = operation.idempotency_key
        if isinstance(store, AsyncRecoverableUploadOperationStore):
            try:
                await store.transition(operation, state=state)
            except IdempotencyInProgressError:
                current = await store.get(scope=scope, idempotency_key=key)
                if (
                    current.state is not state
                    or current.document_id != operation.document_id
                    or current.created_at != operation.created_at
                ):
                    raise
        elif state is UploadOperationState.SUCCEEDED:
            await store.mark_succeeded(scope=scope, idempotency_key=key)
        else:
            await store.mark_failed(scope=scope, idempotency_key=key)

    async def _repair_committed_upload(
        self, request: UploadDocumentRequest, metadata: DocumentMetadata
    ) -> UploadDocumentResult:
        document_id = metadata.document_id
        try:
            exists = await self._object_store.object_exists(
                document_id, metadata.storage_key
            )
        except Exception as exc:
            raise StorageError(
                f"Failed to inspect uploaded content for {document_id}"
            ) from exc
        if not exists:
            current = await self._get_internal_metadata(
                document_id, partition=metadata.partition
            )
            store = self._metadata_store
            if current.status in (DocumentStatus.DELETING, DocumentStatus.DELETED) or (
                isinstance(store, AsyncVersionMetadataStore)
                and await store.has_pending_purge(
                    document_id, partition=metadata.partition
                )
            ):
                raise ConsistencyError(
                    "Cannot repair the body of a document undergoing deletion"
                )
            try:
                restored_key = await self._put_document_content(
                    request,
                    document_id,
                    metadata.storage_key,
                    metadata.checksum or sha256(request.content).hexdigest(),
                )
            except Exception as exc:
                raise StorageError(
                    f"Failed to repair uploaded content for {document_id}"
                ) from exc
            if restored_key != metadata.storage_key:
                await self._delete_uploaded_best_effort(document_id, restored_key)
                raise ConsistencyError(
                    f"Object store did not retain the committed key for {document_id}"
                )
        return self._replay_upload(request, metadata)

    @staticmethod
    def _replay_upload(
        request: UploadDocumentRequest, metadata: DocumentMetadata
    ) -> UploadDocumentResult:
        original = replace(
            metadata,
            status=DocumentStatus.AVAILABLE,
            updated_at=metadata.created_at,
            deleted_at=None,
            extra_metadata=request.metadata if request.metadata is not None else {},
        )
        return UploadDocumentResult(
            document_id=original.document_id,
            metadata=public_metadata(original),
            created=False,
        )

    async def _save_uploaded_metadata(
        self,
        request: UploadDocumentRequest
        | UploadDocumentStreamRequest
        | AsyncUploadDocumentStreamRequest,
        document_id: str,
        storage_key: str,
        file_size: int,
        checksum: str,
        *,
        partition: DocumentPartition,
    ) -> DocumentMetadata:
        now = datetime.now(UTC)
        metadata = DocumentMetadata(
            document_id=document_id,
            original_filename=request.filename,
            content_type=request.content_type,
            file_size=file_size,
            storage_key=storage_key,
            checksum=checksum,
            status=DocumentStatus.AVAILABLE,
            created_at=now,
            updated_at=now,
            created_by=request.created_by,
            partition=partition,
            extra_metadata=request.metadata if request.metadata is not None else {},
        )
        try:
            return await self._metadata_store.save_metadata(metadata)
        except MetadataConflictError as exc:
            await self._delete_uploaded_best_effort(document_id, storage_key)
            raise DuplicateDocumentError(
                f"Document already exists: {document_id}"
            ) from exc
        except Exception as exc:
            try:
                committed = await self._find_committed_metadata(
                    document_id, storage_key, partition=partition
                )
            except Exception as confirmation_error:
                self._log_exception(
                    "document.upload.commit_unconfirmed",
                    confirmation_error,
                    document_id=document_id,
                    storage_key=storage_key,
                )
                raise ConsistencyError(
                    f"Could not confirm the uploaded metadata commit for {document_id}"
                ) from confirmation_error
            if committed is not None:
                return metadata
            await self._delete_uploaded_best_effort(document_id, storage_key)
            raise ConsistencyError(
                f"Failed to persist metadata for {document_id}; object storage was rolled back"
            ) from exc

    def _validate_file_size(self, size: int) -> None:
        if self._max_file_size is not None and size > self._max_file_size:
            raise PayloadTooLargeError(
                f"Document size exceeds maximum of {self._max_file_size} bytes"
            )

    async def _allocate_document_id(self) -> str:
        try:
            document_id = await self._metadata_store.allocate_document_id()
        except Exception as exc:
            raise MetadataStoreError(
                "Failed to allocate a document identifier"
            ) from exc
        if not isinstance(document_id, str) or not document_id.strip():
            raise MetadataStoreError(
                "Metadata store returned an invalid document identifier"
            )
        return document_id

    async def _delete_uploaded_best_effort(
        self,
        document_id: str,
        storage_key: str,
        *,
        if_present: bool = False,
    ) -> None:
        try:
            if not if_present or await self._object_store.object_exists(
                document_id, storage_key
            ):
                await self._object_store.delete_object(document_id, storage_key)
        except Exception as exc:
            self._log_exception(
                "document.upload.rollback_failed",
                exc,
                document_id=document_id,
                storage_key=storage_key,
            )
            raise ConsistencyError(
                f"Failed to roll back object content for {document_id}"
            ) from exc
