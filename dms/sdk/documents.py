from __future__ import annotations

import base64
import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from time import perf_counter
from typing import Any

from dms.domain.interfaces import (
    AsyncMetadataStore,
    AsyncObjectStore,
    AsyncVersionMetadataStore,
    MetadataConflictError,
    MetadataStore,
    ObjectStore,
)
from dms.domain.models import (
    DocumentMetadata,
    DocumentPartition,
    DocumentStatus,
    DocumentVersionSnapshot,
    PartitionKind,
)
from dms.sdk.contracts import _LoggingMixin, _validate_partition
from dms.sdk.errors import (
    ConfigurationError,
    ConsistencyError,
    DocumentDeletedError,
    DocumentNotFoundError,
    MetadataStoreError,
    StorageError,
    ValidationError,
)
from dms.sdk.types import (
    AsyncDocumentContentStream,
    DeleteDocumentResult,
    DocumentContent,
    DocumentContentStream,
    DocumentPage,
    PublicDocumentMetadata,
    public_metadata,
)

_MAX_PAGE_LIMIT = 1000
_PUBLIC_EXCLUDED_STATUSES = (DocumentStatus.DELETING, DocumentStatus.DELETED)
MAX_CURSOR_LENGTH = 4096


def encode_cursor(
    created_at: datetime,
    document_id: str,
    status: DocumentStatus | None,
    page_size: int,
    partition: DocumentPartition,
    *,
    search: str | None = None,
) -> str:
    if (
        created_at.tzinfo is None
        or created_at.utcoffset() is None
        or not document_id.strip()
        or page_size <= 0
    ):
        raise ValidationError("invalid document list cursor state")
    value: dict[str, object] = {
        "v": 4,
        "t": created_at.isoformat(),
        "i": document_id,
        "s": status.value if status is not None else None,
        "p": page_size,
        "k": partition.kind.value,
        "q": partition.partition_id,
    }
    if search is not None:
        value["search"] = search
    payload = json.dumps(value, separators=(",", ":")).encode()
    encoded = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    if len(encoded) > MAX_CURSOR_LENGTH:
        raise ValidationError("document list cursor exceeds maximum length")
    return encoded


def decode_cursor(
    cursor: str,
    *,
    search: str | None = None,
) -> tuple[datetime, str, str | None, int, DocumentPartition]:
    try:
        if not isinstance(cursor, str) or not cursor or len(cursor) > MAX_CURSOR_LENGTH:
            raise ValueError
        payload = base64.b64decode(
            cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True
        )
        value = json.loads(payload)
        if not isinstance(value, dict):
            raise TypeError
        version = value.get("v")
        if type(version) is not int or version != 4:
            raise ValueError
        expected_keys = {"v", "t", "i", "s", "p", "k", "q"}
        if search is not None:
            expected_keys.add("search")
        if set(value) != expected_keys:
            raise ValueError
        if value.get("search") != search:
            raise ValueError
        if (
            not isinstance(value["t"], str)
            or not isinstance(value["i"], str)
            or not value["i"].strip()
        ):
            raise ValueError
        if value["s"] is not None and (
            not isinstance(value["s"], str)
            or value["s"] not in {status.value for status in DocumentStatus}
        ):
            raise ValueError
        if type(value["p"]) is not int or value["p"] <= 0:
            raise ValueError
        if (
            not isinstance(value["k"], str)
            or value["k"] not in {kind.value for kind in PartitionKind}
            or not isinstance(value["q"], str)
            or not value["q"].strip()
        ):
            raise ValueError
        created_at = datetime.fromisoformat(value["t"])
        if created_at.tzinfo is None or created_at.utcoffset() is None:
            raise ValueError
        return (
            created_at,
            value["i"],
            value["s"],
            value["p"],
            DocumentPartition(
                kind=PartitionKind(value["k"]),
                partition_id=value["q"],
            ),
        )
    except Exception as exc:
        raise ValidationError("invalid document list cursor") from exc


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _validate_extra_metadata(value: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
        raise ValidationError("metadata must have string keys")
    try:
        return json.loads(_canonical_json(dict(value)))
    except (TypeError, ValueError) as exc:
        raise ValidationError("metadata must contain JSON values") from exc


def _utcnow() -> datetime:
    return datetime.now(UTC)


class DocumentService(_LoggingMixin):
    """Own document reads, listing, status transitions, and deletion."""

    def __init__(
        self,
        *,
        metadata_store: MetadataStore,
        object_store: ObjectStore,
        logger: logging.Logger,
    ) -> None:
        self._metadata_store = metadata_store
        self._object_store = object_store
        self._logger = logger

    def get_internal_metadata(
        self,
        document_id: str,
        *,
        partition: DocumentPartition,
    ) -> DocumentMetadata:
        _validate_partition(partition)
        try:
            metadata = self._metadata_store.get_metadata(
                document_id,
                partition=partition,
            )
        except LookupError as exc:
            self._log_warning("document.metadata.not_found", document_id=document_id)
            raise DocumentNotFoundError(f"Document not found: {document_id}") from exc
        except Exception as exc:
            self._log_exception(
                "document.metadata.backend_error", exc, document_id=document_id
            )
            raise MetadataStoreError(
                f"Failed to load metadata for {document_id}"
            ) from exc
        self._log_info(
            "document.metadata.succeeded",
            document_id=document_id,
            status=metadata.status.value,
        )
        return metadata

    def get_metadata(
        self,
        document_id: str,
        *,
        partition: DocumentPartition,
    ) -> PublicDocumentMetadata:
        metadata = self.get_internal_metadata(document_id, partition=partition)
        if metadata.status in _PUBLIC_EXCLUDED_STATUSES:
            raise DocumentNotFoundError(
                f"Document not found: {document_id}", document_id=document_id
            )
        return public_metadata(metadata)

    def list_internal(
        self,
        *,
        partition: DocumentPartition,
        offset: int = 0,
        limit: int = 100,
        status: DocumentStatus | None = None,
        excluded_statuses: tuple[DocumentStatus, ...] = (),
    ) -> list[DocumentMetadata]:
        _validate_partition(partition)
        if offset < 0:
            raise ValidationError("offset must not be negative")
        if limit <= 0:
            raise ValidationError("limit must be positive")
        try:
            metadata = self._metadata_store.list_metadata(
                offset=offset,
                limit=limit,
                partition=partition,
                status=status,
                excluded_statuses=excluded_statuses,
            )
        except Exception as exc:
            self._log_exception(
                "document.list.backend_error",
                exc,
                offset=offset,
                limit=limit,
                status=status.value if status is not None else None,
            )
            raise MetadataStoreError("Failed to list document metadata") from exc
        self._log_info(
            "document.list.succeeded",
            offset=offset,
            limit=limit,
            status=status.value if status is not None else None,
            result_count=len(metadata),
        )
        return metadata

    def list(
        self,
        *,
        partition: DocumentPartition,
        offset: int,
        limit: int,
        status: DocumentStatus | None,
    ) -> list[PublicDocumentMetadata]:
        self._validate_public_status(status)
        return [
            public_metadata(item)
            for item in self.list_internal(
                partition=partition,
                offset=offset,
                limit=limit,
                status=status,
                excluded_statuses=_PUBLIC_EXCLUDED_STATUSES,
            )
        ]

    def list_page(
        self,
        *,
        partition: DocumentPartition,
        cursor: str | None,
        limit: int,
        status: DocumentStatus | None,
    ) -> DocumentPage:
        _validate_partition(partition)
        self._validate_public_status(status)
        if limit <= 0 or limit > _MAX_PAGE_LIMIT:
            raise ValidationError("limit must be between 1 and 1000")
        after_created_at: datetime | None = None
        after_document_id: str | None = None
        if cursor is not None:
            (
                after_created_at,
                after_document_id,
                cursor_status,
                cursor_page_size,
                cursor_partition,
            ) = decode_cursor(cursor)
            requested_status = status.value if status is not None else None
            if cursor_status != requested_status:
                raise ValidationError("cursor status filter does not match the request")
            if cursor_page_size != limit:
                raise ValidationError("cursor page size does not match the request")
            if cursor_partition != partition:
                raise ValidationError("cursor partition does not match the request")
        try:
            metadata = self._metadata_store.list_metadata_page(
                partition=partition,
                after_created_at=after_created_at,
                after_document_id=after_document_id,
                limit=limit + 1,
                status=status,
                excluded_statuses=_PUBLIC_EXCLUDED_STATUSES,
            )
        except Exception as exc:
            raise MetadataStoreError("Failed to list document metadata page") from exc
        has_more = len(metadata) > limit
        items = metadata[:limit]
        next_cursor = None
        if has_more and items:
            last = items[-1]
            next_cursor = encode_cursor(
                last.created_at,
                last.document_id,
                status,
                limit,
                partition=partition,
            )
        return DocumentPage(
            items=[public_metadata(item) for item in items],
            next_cursor=next_cursor,
            has_more=has_more,
        )

    def get_content(
        self,
        document_id: str,
        *,
        partition: DocumentPartition,
    ) -> DocumentContent:
        _validate_partition(partition)
        started = perf_counter()
        metadata = self.get_internal_metadata(document_id, partition=partition)
        self._ensure_content_readable(metadata)
        try:
            stored = self._object_store.get_object(document_id, metadata.storage_key)
        except Exception as exc:
            self._log_exception(
                "document.content.missing_object",
                exc,
                document_id=document_id,
                storage_key=metadata.storage_key,
                duration_ms=(perf_counter() - started) * 1000,
            )
            raise ConsistencyError(
                f"Document metadata exists but object content is missing for {document_id}"
            ) from exc
        self._log_info(
            "document.content.succeeded",
            document_id=document_id,
            storage_key=metadata.storage_key,
            file_size=stored.size,
            duration_ms=(perf_counter() - started) * 1000,
        )
        return DocumentContent(
            document_id=document_id,
            content=stored.content,
            content_type=stored.content_type,
            filename=metadata.original_filename,
            size=stored.size,
            checksum=stored.checksum,
        )

    def get_content_stream(
        self,
        document_id: str,
        *,
        chunk_size: int,
        partition: DocumentPartition,
    ) -> DocumentContentStream:
        _validate_partition(partition)
        if chunk_size <= 0:
            raise ValidationError("chunk_size must be positive")
        started = perf_counter()
        metadata = self.get_internal_metadata(document_id, partition=partition)
        self._ensure_content_readable(metadata)
        try:
            stored_stream = self._object_store.get_object_stream(
                document_id, metadata.storage_key
            )
        except Exception as exc:
            self._log_exception(
                "document.content_stream.missing_object",
                exc,
                document_id=document_id,
                storage_key=metadata.storage_key,
                duration_ms=(perf_counter() - started) * 1000,
            )
            raise ConsistencyError(
                f"Document metadata exists but object content is missing for {document_id}"
            ) from exc

        def close_stream() -> None:
            try:
                if hasattr(stored_stream.stream, "close"):
                    stored_stream.stream.close()
            finally:
                release_conn = getattr(stored_stream.stream, "release_conn", None)
                if release_conn is not None:
                    release_conn()

        self._log_info(
            "document.content_stream.succeeded",
            document_id=document_id,
            storage_key=metadata.storage_key,
            file_size=stored_stream.size,
            chunk_size=chunk_size,
            duration_ms=(perf_counter() - started) * 1000,
        )
        return DocumentContentStream(
            document_id=document_id,
            stream=stored_stream.stream,
            content_type=stored_stream.content_type,
            filename=metadata.original_filename,
            size=stored_stream.size,
            checksum=stored_stream.checksum,
            chunk_size=chunk_size,
            _close_callback=close_stream,
        )

    def delete(
        self,
        document_id: str,
        *,
        hard_delete: bool,
        partition: DocumentPartition,
    ) -> DeleteDocumentResult:
        _validate_partition(partition)
        started = perf_counter()
        metadata = self.get_internal_metadata(document_id, partition=partition)
        if not hard_delete:
            if metadata.status is DocumentStatus.DELETING:
                raise ValidationError(
                    "soft deletion cannot interrupt an ongoing deletion"
                )
            if metadata.status is not DocumentStatus.DELETED:
                try:
                    self._metadata_store.mark_deleted(document_id, partition=partition)
                except Exception as exc:
                    raise MetadataStoreError(
                        f"Failed to move {document_id} to the trash"
                    ) from exc
            return DeleteDocumentResult(
                document_id=document_id,
                deleted=True,
                hard_deleted=False,
                status=DocumentStatus.DELETED,
            )
        deleting_metadata = self.set_status(metadata, DocumentStatus.DELETING)
        try:
            list_keys = getattr(self._metadata_store, "list_storage_keys", None)
            keys = (
                list_keys(document_id, partition=partition)
                if callable(list_keys)
                else (metadata.storage_key,)
            )
            for key in keys:
                self._object_store.delete_object(document_id, key)
        except Exception as exc:
            self.set_status_best_effort(deleting_metadata, DocumentStatus.FAILED)
            self._log_exception(
                "document.delete.storage_error",
                exc,
                document_id=document_id,
                storage_key=metadata.storage_key,
                hard_delete=hard_delete,
                duration_ms=(perf_counter() - started) * 1000,
            )
            raise StorageError(
                f"Failed to delete document content for {document_id}"
            ) from exc
        try:
            self._metadata_store.hard_delete(document_id, partition=partition)
        except Exception as exc:
            self._log_exception(
                "document.delete.metadata_error",
                exc,
                document_id=document_id,
                storage_key=metadata.storage_key,
                hard_delete=hard_delete,
                persisted_status=deleting_metadata.status.value,
                duration_ms=(perf_counter() - started) * 1000,
            )
            raise ConsistencyError(
                f"Document content was deleted but metadata could not be hard deleted for {document_id}"
            ) from exc
        self._log_info(
            "document.delete.succeeded",
            document_id=document_id,
            hard_delete=hard_delete,
            status=DocumentStatus.DELETED.value,
            duration_ms=(perf_counter() - started) * 1000,
        )
        return DeleteDocumentResult(
            document_id=document_id,
            deleted=True,
            hard_deleted=True,
            status=DocumentStatus.DELETED,
        )

    def set_status(
        self, metadata: DocumentMetadata, status: DocumentStatus
    ) -> DocumentMetadata:
        updated_metadata = replace(
            metadata,
            status=status,
            updated_at=_utcnow(),
            deleted_at=metadata.deleted_at
            if status != DocumentStatus.DELETED
            else _utcnow(),
        )
        try:
            return self._metadata_store.update_metadata(updated_metadata)
        except Exception as exc:
            self._log_exception(
                "document.status_update.failed",
                exc,
                document_id=metadata.document_id,
                storage_key=metadata.storage_key,
                target_status=status.value,
            )
            raise MetadataStoreError(
                f"Failed to persist document status '{status.value}' for {metadata.document_id}"
            ) from exc

    def set_status_best_effort(
        self, metadata: DocumentMetadata, status: DocumentStatus
    ) -> None:
        try:
            self.set_status(metadata, status)
        except MetadataStoreError:
            return

    @staticmethod
    def _validate_public_status(status: DocumentStatus | None) -> None:
        if status is not None and not isinstance(status, DocumentStatus):
            raise ValidationError("status must be a DocumentStatus")
        if status in _PUBLIC_EXCLUDED_STATUSES:
            raise ValidationError(
                "deleted statuses are not available through public document queries"
            )

    @staticmethod
    def _ensure_content_readable(metadata: DocumentMetadata) -> None:
        if metadata.status in _PUBLIC_EXCLUDED_STATUSES:
            raise DocumentDeletedError(
                f"Document content is unavailable after deletion: {metadata.document_id}",
                document_id=metadata.document_id,
            )


class AsyncDocumentService(_LoggingMixin):
    """Async document operations with the same policy as ``DocumentService``."""

    def __init__(
        self,
        *,
        metadata_store: AsyncMetadataStore,
        object_store: AsyncObjectStore,
        logger: logging.Logger,
    ) -> None:
        self._metadata_store = metadata_store
        self._object_store = object_store
        self._logger = logger

    async def get_internal_metadata(
        self,
        document_id: str,
        *,
        partition: DocumentPartition,
    ) -> DocumentMetadata:
        _validate_partition(partition)
        try:
            metadata = await self._metadata_store.get_metadata(
                document_id,
                partition=partition,
            )
        except LookupError as exc:
            self._log_warning("document.metadata.not_found", document_id=document_id)
            raise DocumentNotFoundError(f"Document not found: {document_id}") from exc
        except Exception as exc:
            self._log_exception(
                "document.metadata.backend_error",
                exc,
                document_id=document_id,
            )
            raise MetadataStoreError(
                f"Failed to load metadata for {document_id}"
            ) from exc
        self._log_info(
            "document.metadata.succeeded",
            document_id=document_id,
            status=metadata.status.value,
        )
        return metadata

    async def get_metadata(
        self,
        document_id: str,
        *,
        partition: DocumentPartition,
    ) -> PublicDocumentMetadata:
        metadata = await self.get_internal_metadata(document_id, partition=partition)
        if metadata.status in _PUBLIC_EXCLUDED_STATUSES:
            raise DocumentNotFoundError(
                f"Document not found: {document_id}",
                document_id=document_id,
            )
        return public_metadata(metadata)

    def version_store(self) -> AsyncVersionMetadataStore:
        store = self._metadata_store
        if not isinstance(store, AsyncVersionMetadataStore):
            raise ConfigurationError(
                "document versions require an async version metadata store"
            )
        return store

    async def get_version_snapshots(
        self, document_id: str, *, partition: DocumentPartition
    ) -> list[DocumentVersionSnapshot]:
        store = self.version_store()
        try:
            return await store.list_versions(document_id, partition=partition)
        except LookupError as exc:
            raise DocumentNotFoundError(
                f"Document not found: {document_id}", document_id=document_id
            ) from exc
        except Exception as exc:
            raise MetadataStoreError(
                f"Failed to load versions for {document_id}"
            ) from exc

    async def get_document_version(
        self, document_id: str, version: int, *, partition: DocumentPartition
    ) -> DocumentVersionSnapshot:
        if type(version) is not int or version < 1:
            raise ValidationError("version must be a positive integer")
        snapshots = await self.get_version_snapshots(document_id, partition=partition)
        DocumentService._ensure_content_readable(snapshots[0].metadata)
        for snapshot in snapshots:
            if snapshot.number == version:
                return snapshot
        raise DocumentNotFoundError(
            f"Version {version} of document {document_id} was not found",
            document_id=document_id,
        )

    async def change_extra_metadata(
        self,
        expected: DocumentMetadata,
        *,
        updates: Mapping[str, Any] | None = None,
        remove: tuple[str, ...] = (),
    ) -> PublicDocumentMetadata:
        values = dict(expected.extra_metadata)
        if updates is not None:
            values.update(_validate_extra_metadata(updates))
        for key in remove:
            values.pop(key, None)
        if _canonical_json(values) == _canonical_json(expected.extra_metadata):
            return public_metadata(expected)
        replacement = replace(expected, extra_metadata=values, updated_at=_utcnow())
        return public_metadata(await self._replace_metadata(expected, replacement))

    async def restore_document(
        self, expected: DocumentMetadata
    ) -> PublicDocumentMetadata:
        if expected.status is not DocumentStatus.DELETED:
            raise ValidationError("restore requires a document in the trash")
        if await self.has_pending_purge(expected):
            raise ValidationError("restore cannot interrupt a pending hard deletion")
        if isinstance(self._metadata_store, AsyncVersionMetadataStore):
            snapshots = await self.get_version_snapshots(
                expected.document_id, partition=expected.partition
            )
            keys = dict.fromkeys(
                snapshot.metadata.storage_key for snapshot in snapshots
            )
        else:
            keys = (expected.storage_key,)
        for key in keys:
            await self.require_object(expected.document_id, key)
        restored = replace(
            expected,
            status=DocumentStatus.AVAILABLE,
            deleted_at=None,
            updated_at=_utcnow(),
        )
        return public_metadata(await self._replace_metadata(expected, restored))

    async def require_object(self, document_id: str, storage_key: str) -> None:
        try:
            exists = await self._object_store.object_exists(document_id, storage_key)
        except Exception as exc:
            raise StorageError(f"Failed to check content for {document_id}") from exc
        if not exists:
            raise ConsistencyError(f"Document content is missing for {document_id}")

    async def has_pending_purge(self, metadata: DocumentMetadata) -> bool:
        store = self._metadata_store
        return isinstance(
            store, AsyncVersionMetadataStore
        ) and await store.has_pending_purge(
            metadata.document_id, partition=metadata.partition
        )

    async def _replace_metadata(
        self, expected: DocumentMetadata, replacement: DocumentMetadata
    ) -> DocumentMetadata:
        try:
            if isinstance(self._metadata_store, AsyncVersionMetadataStore):
                return await self._metadata_store.compare_and_update(
                    expected, replacement
                )
            return await self._metadata_store.update_metadata(replacement)
        except MetadataConflictError as exc:
            raise ConsistencyError(
                f"Document changed concurrently: {expected.document_id}"
            ) from exc
        except Exception as exc:
            raise MetadataStoreError(
                f"Failed to update metadata for {expected.document_id}"
            ) from exc

    async def list_internal(
        self,
        *,
        partition: DocumentPartition,
        offset: int = 0,
        limit: int = 100,
        status: DocumentStatus | None = None,
        excluded_statuses: tuple[DocumentStatus, ...] = (),
    ) -> list[DocumentMetadata]:
        _validate_partition(partition)
        if offset < 0:
            raise ValidationError("offset must not be negative")
        if limit <= 0:
            raise ValidationError("limit must be positive")
        try:
            metadata = await self._metadata_store.list_metadata(
                offset=offset,
                limit=limit,
                partition=partition,
                status=status,
                excluded_statuses=excluded_statuses,
            )
        except Exception as exc:
            self._log_exception(
                "document.list.backend_error",
                exc,
                offset=offset,
                limit=limit,
                status=status.value if status is not None else None,
            )
            raise MetadataStoreError("Failed to list document metadata") from exc
        self._log_info(
            "document.list.succeeded",
            offset=offset,
            limit=limit,
            status=status.value if status is not None else None,
            result_count=len(metadata),
        )
        return metadata

    async def list_page(
        self,
        *,
        partition: DocumentPartition,
        cursor: str | None,
        limit: int,
        status: DocumentStatus | None,
    ) -> DocumentPage:
        self._validate_public_status(status)
        return await self._query_page(
            partition=partition,
            cursor=cursor,
            limit=limit,
            status=status,
            excluded_statuses=_PUBLIC_EXCLUDED_STATUSES,
        )

    async def search_page(
        self,
        *,
        partition: DocumentPartition,
        filename: str | None,
        metadata: Mapping[str, Any] | None,
        cursor: str | None,
        limit: int,
        status: DocumentStatus | None,
    ) -> DocumentPage:
        self._validate_public_status(status)
        if filename is not None and (
            not isinstance(filename, str) or not filename.strip()
        ):
            raise ValidationError("filename search must be a non-empty string")
        filename_query = filename.casefold() if filename is not None else ""
        metadata_query = (
            _validate_extra_metadata(metadata) if metadata is not None else {}
        )
        requested = {
            key: _canonical_json(value) for key, value in metadata_query.items()
        }
        search = sha256(
            _canonical_json([filename_query, metadata_query]).encode("utf-8")
        ).hexdigest()

        def matches(row: DocumentMetadata) -> bool:
            return filename_query in row.original_filename.casefold() and all(
                key in row.extra_metadata
                and _canonical_json(row.extra_metadata[key]) == value
                for key, value in requested.items()
            )

        return await self._query_page(
            partition=partition,
            cursor=cursor,
            limit=limit,
            status=status,
            excluded_statuses=_PUBLIC_EXCLUDED_STATUSES,
            search=search,
            matches=matches,
        )

    async def list_trash(
        self, *, partition: DocumentPartition, cursor: str | None, limit: int
    ) -> DocumentPage:
        return await self._query_page(
            partition=partition,
            cursor=cursor,
            limit=limit,
            status=DocumentStatus.DELETED,
        )

    async def _query_page(
        self,
        *,
        partition: DocumentPartition,
        cursor: str | None,
        limit: int,
        status: DocumentStatus | None,
        excluded_statuses: tuple[DocumentStatus, ...] = (),
        search: str | None = None,
        matches: Callable[[DocumentMetadata], bool] | None = None,
    ) -> DocumentPage:
        _validate_partition(partition)
        if type(limit) is not int or not 1 <= limit <= _MAX_PAGE_LIMIT:
            raise ValidationError("limit must be between 1 and 1000")
        after_created_at: datetime | None = None
        after_document_id: str | None = None
        if cursor is not None:
            (
                after_created_at,
                after_document_id,
                cursor_status,
                cursor_page_size,
                cursor_partition,
            ) = decode_cursor(cursor, search=search)
            requested_status = status.value if status is not None else None
            if cursor_status != requested_status:
                raise ValidationError("cursor status filter does not match the request")
            if cursor_page_size != limit:
                raise ValidationError("cursor page size does not match the request")
            if cursor_partition != partition:
                raise ValidationError("cursor partition does not match the request")
        fetch_limit = limit + 1 if matches is None else max(100, limit + 1)
        metadata: list[DocumentMetadata] = []
        while len(metadata) <= limit:
            try:
                rows = await self._metadata_store.list_metadata_page(
                    partition=partition,
                    after_created_at=after_created_at,
                    after_document_id=after_document_id,
                    limit=fetch_limit,
                    status=status,
                    excluded_statuses=excluded_statuses,
                )
            except Exception as exc:
                raise MetadataStoreError(
                    "Failed to list document metadata page"
                ) from exc
            metadata.extend(row for row in rows if matches is None or matches(row))
            if len(rows) < fetch_limit:
                break
            after_created_at = rows[-1].created_at
            after_document_id = rows[-1].document_id
        has_more = len(metadata) > limit
        items = metadata[:limit]
        next_cursor = None
        if has_more and items:
            last = items[-1]
            next_cursor = encode_cursor(
                last.created_at,
                last.document_id,
                status,
                limit,
                partition=partition,
                search=search,
            )
        return DocumentPage(
            items=[public_metadata(item) for item in items],
            next_cursor=next_cursor,
            has_more=has_more,
        )

    async def get_content(
        self,
        document_id: str,
        *,
        partition: DocumentPartition,
    ) -> DocumentContent:
        _validate_partition(partition)
        metadata = await self.get_internal_metadata(document_id, partition=partition)
        DocumentService._ensure_content_readable(metadata)
        return await self.read_content(metadata)

    async def read_content(self, metadata: DocumentMetadata) -> DocumentContent:
        started = perf_counter()
        document_id = metadata.document_id
        try:
            stored = await self._object_store.get_object(
                document_id,
                metadata.storage_key,
            )
        except Exception as exc:
            self._log_exception(
                "document.content.missing_object",
                exc,
                document_id=document_id,
                storage_key=metadata.storage_key,
                duration_ms=(perf_counter() - started) * 1000,
            )
            raise ConsistencyError(
                f"Document metadata exists but object content is missing for {document_id}"
            ) from exc
        self._log_info(
            "document.content.succeeded",
            document_id=document_id,
            storage_key=metadata.storage_key,
            file_size=stored.size,
            duration_ms=(perf_counter() - started) * 1000,
        )
        return DocumentContent(
            document_id=document_id,
            content=stored.content,
            content_type=stored.content_type,
            filename=metadata.original_filename,
            size=stored.size,
            checksum=stored.checksum,
        )

    async def get_content_stream(
        self,
        document_id: str,
        *,
        chunk_size: int,
        partition: DocumentPartition,
    ) -> AsyncDocumentContentStream:
        _validate_partition(partition)
        metadata = await self.get_internal_metadata(document_id, partition=partition)
        DocumentService._ensure_content_readable(metadata)
        return await self.open_content_stream(metadata, chunk_size=chunk_size)

    async def open_content_stream(
        self, metadata: DocumentMetadata, *, chunk_size: int
    ) -> AsyncDocumentContentStream:
        if chunk_size <= 0:
            raise ValidationError("chunk_size must be positive")
        started = perf_counter()
        document_id = metadata.document_id
        try:
            stored_stream = await self._object_store.get_object_stream(
                document_id,
                metadata.storage_key,
            )
        except Exception as exc:
            self._log_exception(
                "document.content_stream.missing_object",
                exc,
                document_id=document_id,
                storage_key=metadata.storage_key,
                duration_ms=(perf_counter() - started) * 1000,
            )
            raise ConsistencyError(
                f"Document metadata exists but object content is missing for {document_id}"
            ) from exc
        self._log_info(
            "document.content_stream.succeeded",
            document_id=document_id,
            storage_key=metadata.storage_key,
            file_size=stored_stream.size,
            chunk_size=chunk_size,
            duration_ms=(perf_counter() - started) * 1000,
        )
        return AsyncDocumentContentStream(
            document_id=document_id,
            _async_stream=stored_stream.stream,
            _content_type=stored_stream.content_type,
            _filename=metadata.original_filename,
            _size=stored_stream.size,
            _checksum=stored_stream.checksum,
            _async_close_callback=stored_stream.close_callback,
            chunk_size=chunk_size,
        )

    async def delete(
        self,
        metadata: DocumentMetadata,
        *,
        hard_delete: bool,
    ) -> DeleteDocumentResult:
        started = perf_counter()
        document_id = metadata.document_id
        partition = metadata.partition
        store = self._metadata_store
        if not hard_delete:
            if (
                metadata.status is DocumentStatus.DELETING
                or await self.has_pending_purge(metadata)
            ):
                raise ValidationError(
                    "soft deletion cannot interrupt an ongoing deletion"
                )
            if metadata.status is not DocumentStatus.DELETED:
                await self.set_status(metadata, DocumentStatus.DELETED)
            return DeleteDocumentResult(
                document_id=document_id,
                deleted=True,
                hard_deleted=False,
                status=DocumentStatus.DELETED,
            )
        try:
            if isinstance(store, AsyncVersionMetadataStore):
                deleting_metadata = await store.begin_purge(metadata)
                snapshots = await self.get_version_snapshots(
                    document_id, partition=partition
                )
                keys = dict.fromkeys(
                    snapshot.metadata.storage_key for snapshot in snapshots
                )
            else:
                deleting_metadata = await self.set_status(
                    metadata, DocumentStatus.DELETING
                )
                keys = (metadata.storage_key,)
        except MetadataConflictError as exc:
            raise ConsistencyError(
                f"Document changed concurrently: {document_id}"
            ) from exc
        except Exception as exc:
            raise MetadataStoreError(
                f"Failed to prepare hard deletion for {document_id}"
            ) from exc
        try:
            for key in keys:
                if await self._object_store.object_exists(document_id, key):
                    await self._object_store.delete_object(document_id, key)
        except Exception as exc:
            await self.set_status_best_effort(deleting_metadata, DocumentStatus.FAILED)
            self._log_exception(
                "document.delete.storage_error",
                exc,
                document_id=document_id,
                storage_key=metadata.storage_key,
                hard_delete=hard_delete,
                duration_ms=(perf_counter() - started) * 1000,
            )
            raise StorageError(
                f"Failed to delete document content for {document_id}"
            ) from exc
        try:
            if isinstance(store, AsyncVersionMetadataStore):
                await store.finish_purge(deleting_metadata)
            else:
                await store.hard_delete(document_id, partition=partition)
        except Exception as exc:
            self._log_exception(
                "document.delete.metadata_error",
                exc,
                document_id=document_id,
                storage_key=metadata.storage_key,
                hard_delete=hard_delete,
                persisted_status=deleting_metadata.status.value,
                duration_ms=(perf_counter() - started) * 1000,
            )
            raise ConsistencyError(
                f"Document content was deleted but metadata could not be hard deleted for {document_id}"
            ) from exc
        self._log_info(
            "document.delete.succeeded",
            document_id=document_id,
            hard_delete=hard_delete,
            status=DocumentStatus.DELETED.value,
            duration_ms=(perf_counter() - started) * 1000,
        )
        return DeleteDocumentResult(
            document_id=document_id,
            deleted=True,
            hard_deleted=True,
            status=DocumentStatus.DELETED,
        )

    async def set_status(
        self,
        metadata: DocumentMetadata,
        status: DocumentStatus,
    ) -> DocumentMetadata:
        updated_metadata = replace(
            metadata,
            status=status,
            updated_at=datetime.now(UTC),
            deleted_at=(
                metadata.deleted_at
                if status != DocumentStatus.DELETED
                else datetime.now(UTC)
            ),
        )
        return await self._replace_metadata(metadata, updated_metadata)

    async def set_status_best_effort(
        self,
        metadata: DocumentMetadata,
        status: DocumentStatus,
    ) -> None:
        try:
            await self.set_status(metadata, status)
        except MetadataStoreError, ConsistencyError:
            return

    @staticmethod
    def _validate_public_status(status: DocumentStatus | None) -> None:
        DocumentService._validate_public_status(status)
