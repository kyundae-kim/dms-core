from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import replace

from dms.domain.interfaces import (
    AsyncMetadataStore,
    AsyncObjectStore,
    AsyncVersionMetadataStore,
    MetadataStore,
    ObjectStore,
)
from dms.domain.models import DocumentMetadata, DocumentPartition, DocumentStatus
from dms.sdk.contracts import _validate_partition, partition_storage_prefix
from dms.sdk.errors import (
    DocumentNotFoundError,
    MetadataStoreError,
    StorageError,
    ValidationError,
)
from dms.sdk.types import (
    BatchReconciliationResult,
    DeleteDocumentResult,
    DocumentInspection,
    ReconciliationPlan,
    ReconciliationResult,
    RecoveryAction,
    RecoveryAuditEvent,
    RecoveryIssue,
)


def _recovery_issue(status: DocumentStatus, *, object_exists: bool) -> RecoveryIssue:
    if status is DocumentStatus.DELETING:
        return RecoveryIssue.DELETION_INCOMPLETE
    if not object_exists:
        return RecoveryIssue.OBJECT_MISSING
    if status is DocumentStatus.FAILED:
        return RecoveryIssue.FAILED_STATUS
    return RecoveryIssue.NONE


class ReconciliationCoordinator:
    """Owns consistency inspection and audited reconciliation operations."""

    def __init__(
        self,
        *,
        metadata_store: MetadataStore,
        object_store: ObjectStore,
        inspect_override: Callable[[str], DocumentInspection],
        reconcile_override: Callable[..., ReconciliationResult],
        list_candidates: Callable[..., list[DocumentMetadata]],
        get_metadata: Callable[[str], DocumentMetadata],
        set_failed: Callable[[DocumentMetadata, DocumentStatus], DocumentMetadata],
        emit_audit: Callable[[RecoveryAuditEvent], None],
    ) -> None:
        self._metadata_store = metadata_store
        self._object_store = object_store
        self._inspect_override = inspect_override
        self._reconcile_override = reconcile_override
        self._list_candidates = list_candidates
        self._get_metadata = get_metadata
        self._set_failed = set_failed
        self._emit_audit = emit_audit

    def inspect_document(
        self,
        document_id: str,
        *,
        partition: DocumentPartition,
    ) -> DocumentInspection:
        _validate_partition(partition)
        try:
            metadata = self._metadata_store.get_metadata(
                document_id,
                partition=partition,
            )
        except LookupError:
            return DocumentInspection(
                document_id=document_id,
                metadata_exists=False,
                object_exists=None,
                status=None,
                consistent=False,
                issue=RecoveryIssue.METADATA_MISSING,
                storage_key=None,
            )
        except Exception as exc:
            raise MetadataStoreError(
                f"Failed to load metadata for {document_id}"
            ) from exc
        try:
            object_exists = self._object_store.object_exists(
                document_id, metadata.storage_key
            )
        except Exception as exc:
            raise StorageError(
                f"Failed to inspect document content for {document_id}"
            ) from exc
        issue = _recovery_issue(metadata.status, object_exists=object_exists)
        return DocumentInspection(
            document_id=document_id,
            metadata_exists=True,
            object_exists=object_exists,
            status=metadata.status,
            consistent=issue is RecoveryIssue.NONE,
            issue=issue,
            storage_key=metadata.storage_key,
        )

    def reconcile_document(
        self,
        document_id: str,
        action: RecoveryAction,
        *,
        storage_key: str | None = None,
        dry_run: bool = False,
        actor: str | None = None,
        partition: DocumentPartition,
    ) -> ReconciliationResult:
        try:
            result = self._apply(
                document_id,
                action,
                storage_key=storage_key,
                dry_run=dry_run,
                partition=partition,
            )
        except Exception as exc:
            self._emit_audit(
                RecoveryAuditEvent(
                    document_id=document_id,
                    action=action,
                    dry_run=dry_run,
                    succeeded=False,
                    applied=False,
                    actor=actor,
                    error_type=type(exc).__name__,
                    error_message=str(exc),
                )
            )
            raise
        self._emit_audit(
            RecoveryAuditEvent(
                document_id=document_id,
                action=action,
                dry_run=dry_run,
                succeeded=True,
                applied=result.applied,
                actor=actor,
            )
        )
        return result

    def _apply(
        self,
        document_id: str,
        action: RecoveryAction,
        *,
        storage_key: str | None,
        dry_run: bool,
        partition: DocumentPartition,
    ) -> ReconciliationResult:
        _validate_partition(partition)
        if not isinstance(action, RecoveryAction):
            raise ValidationError("action must be a RecoveryAction")
        inspection = self._inspect_override(document_id, partition=partition)
        if action is RecoveryAction.PURGE_ORPHAN_OBJECT:
            if inspection.metadata_exists:
                raise ValidationError("orphan purge requires absent metadata")
            if storage_key is None or not storage_key.strip():
                raise ValidationError("storage_key is required for orphan purge")
            expected_prefix = f"{partition_storage_prefix(partition)}{document_id}/"
            if not storage_key.startswith(expected_prefix):
                raise ValidationError(
                    "storage_key does not belong to the document partition namespace"
                )
            try:
                exists = self._object_store.object_exists(document_id, storage_key)
            except Exception as exc:
                raise StorageError(
                    f"Failed to inspect orphan object for {document_id}"
                ) from exc
            if not exists:
                raise ValidationError(
                    "orphan purge requires an existing object at the supplied storage_key"
                )
            if not dry_run:
                try:
                    self._object_store.delete_object(document_id, storage_key)
                except Exception as exc:
                    raise StorageError(
                        f"Failed to purge orphan object for {document_id}"
                    ) from exc
            return ReconciliationResult(
                document_id=document_id,
                action=action,
                applied=not dry_run,
                inspection=replace(
                    inspection,
                    object_exists=dry_run,
                    storage_key=storage_key,
                    consistent=not dry_run,
                    issue=RecoveryIssue.METADATA_MISSING
                    if dry_run
                    else RecoveryIssue.NONE,
                ),
            )
        if not inspection.metadata_exists:
            raise DocumentNotFoundError(
                f"Document not found: {document_id}",
                document_id=document_id,
            )
        if action in (
            RecoveryAction.COMPLETE_DELETION_SOFT,
            RecoveryAction.COMPLETE_DELETION_HARD,
        ):
            if (
                inspection.status is not DocumentStatus.DELETING
                or inspection.object_exists is not False
            ):
                raise ValidationError(
                    "completion requires DELETING metadata and an absent object"
                )
            if not dry_run:
                try:
                    if action is RecoveryAction.COMPLETE_DELETION_HARD:
                        self._metadata_store.hard_delete(
                            document_id,
                            partition=partition,
                        )
                    else:
                        self._metadata_store.mark_deleted(
                            document_id,
                            partition=partition,
                        )
                except Exception as exc:
                    raise MetadataStoreError(
                        f"Failed to complete deletion for {document_id}"
                    ) from exc
        elif action is RecoveryAction.MARK_FAILED:
            if (
                inspection.issue is not RecoveryIssue.OBJECT_MISSING
                or inspection.status is DocumentStatus.DELETED
            ):
                raise ValidationError(
                    "mark failed requires an absent object and a document outside deletion"
                )
            if not dry_run:
                self._set_failed(
                    self._get_metadata(document_id, partition=partition),
                    DocumentStatus.FAILED,
                )
        return ReconciliationResult(
            document_id=document_id,
            action=action,
            applied=not dry_run,
            inspection=self._inspect_override(document_id, partition=partition),
        )

    def execute_reconciliation_plan(
        self,
        plan: ReconciliationPlan,
        *,
        partition: DocumentPartition,
        actor: str | None = None,
    ) -> BatchReconciliationResult:
        if not isinstance(plan, ReconciliationPlan):
            raise ValidationError("plan must be a ReconciliationPlan")
        if plan.partition != partition:
            raise ValidationError(
                "reconciliation plan partition does not match request"
            )
        results = [
            self._reconcile_item(
                item.document_id,
                item.action,
                storage_key=item.storage_key,
                actor=actor,
                partition=partition,
            )
            for item in plan.items
        ]
        return BatchReconciliationResult(
            partition=partition,
            status=plan.status,
            action=plan.action,
            dry_run=False,
            offset=0,
            limit=len(plan.items),
            items=results,
        )

    def reconcile_documents(
        self,
        *,
        status: DocumentStatus,
        action: RecoveryAction,
        offset: int = 0,
        limit: int = 100,
        dry_run: bool = False,
        actor: str | None = None,
        partition: DocumentPartition,
        candidates: list[DocumentMetadata] | None = None,
    ) -> BatchReconciliationResult:
        _validate_partition(partition)
        if not isinstance(action, RecoveryAction):
            raise ValidationError("action must be a RecoveryAction")
        selected = candidates
        if selected is None:
            selected = self._list_candidates(
                status=status,
                offset=offset,
                limit=limit,
                partition=partition,
            )
        items = [
            self._reconcile_item(
                item.document_id,
                action,
                dry_run=dry_run,
                actor=actor,
                partition=partition,
            )
            for item in selected
        ]
        return BatchReconciliationResult(
            partition=partition,
            status=status,
            action=action,
            dry_run=dry_run,
            offset=offset,
            limit=limit,
            items=items,
        )

    def _reconcile_item(
        self,
        document_id: str,
        action: RecoveryAction,
        *,
        storage_key: str | None = None,
        dry_run: bool = False,
        actor: str | None = None,
        partition: DocumentPartition,
    ) -> ReconciliationResult:
        try:
            return self._reconcile_override(
                document_id,
                action,
                storage_key=storage_key,
                dry_run=dry_run,
                actor=actor,
                partition=partition,
            )
        except Exception as exc:  # noqa: BLE001 - preserve per-item batch failures
            try:
                inspection = self._inspect_override(document_id, partition=partition)
            except Exception:  # noqa: BLE001 - preserve the original reconciliation error
                inspection = None
            return ReconciliationResult(
                document_id=document_id,
                action=action,
                applied=False,
                inspection=inspection,
                error_type=type(exc).__name__,
                error_message=str(exc),
            )


class AsyncReconciliationCoordinator:
    """Async consistency and recovery operations matching the sync coordinator."""

    def __init__(
        self,
        *,
        metadata_store: AsyncMetadataStore,
        object_store: AsyncObjectStore,
        list_candidates: Callable[..., Awaitable[list[DocumentMetadata]]],
        get_metadata: Callable[[str], Awaitable[DocumentMetadata]],
        set_failed: Callable[
            [DocumentMetadata, DocumentStatus], Awaitable[DocumentMetadata]
        ],
        hard_delete: Callable[..., Awaitable[DeleteDocumentResult]],
        emit_audit: Callable[[RecoveryAuditEvent], object],
    ) -> None:
        self._metadata_store = metadata_store
        self._object_store = object_store
        self._list_candidates = list_candidates
        self._get_metadata = get_metadata
        self._set_failed = set_failed
        self._hard_delete = hard_delete
        self._emit_audit = emit_audit

    async def inspect_document(
        self,
        document_id: str,
        *,
        partition: DocumentPartition,
    ) -> DocumentInspection:
        _validate_partition(partition)
        try:
            store = self._metadata_store
            if isinstance(store, AsyncVersionMetadataStore):
                snapshots = await store.list_versions(document_id, partition=partition)
                metadata = snapshots[0].metadata
                pending_purge = await store.has_pending_purge(
                    document_id, partition=partition
                )
            else:
                metadata = await store.get_metadata(document_id, partition=partition)
                snapshots = []
                pending_purge = False
        except LookupError:
            return DocumentInspection(
                document_id=document_id,
                metadata_exists=False,
                object_exists=None,
                status=None,
                consistent=False,
                issue=RecoveryIssue.METADATA_MISSING,
                storage_key=None,
            )
        except Exception as exc:
            raise MetadataStoreError(
                f"Failed to load metadata for {document_id}"
            ) from exc
        try:
            object_exists = await self._object_store.object_exists(
                document_id,
                metadata.storage_key,
            )
            existing = {metadata.storage_key: object_exists}
            for snapshot in snapshots:
                key = snapshot.metadata.storage_key
                if key not in existing:
                    existing[key] = await self._object_store.object_exists(
                        document_id, key
                    )
            missing_versions = tuple(
                snapshot.number
                for snapshot in snapshots
                if not existing[snapshot.metadata.storage_key]
            )
        except Exception as exc:
            raise StorageError(
                f"Failed to inspect document content for {document_id}"
            ) from exc
        issue = (
            RecoveryIssue.DELETION_INCOMPLETE
            if pending_purge
            else _recovery_issue(
                metadata.status, object_exists=object_exists and not missing_versions
            )
        )
        return DocumentInspection(
            document_id=document_id,
            metadata_exists=True,
            object_exists=object_exists,
            status=metadata.status,
            consistent=issue is RecoveryIssue.NONE,
            issue=issue,
            storage_key=metadata.storage_key,
            missing_versions=missing_versions,
        )

    async def reconcile_document(
        self,
        document_id: str,
        action: RecoveryAction,
        *,
        storage_key: str | None = None,
        dry_run: bool = False,
        actor: str | None = None,
        partition: DocumentPartition,
        expected_status: DocumentStatus | None = None,
    ) -> ReconciliationResult:
        try:
            result = await self._apply(
                document_id,
                action,
                storage_key=storage_key,
                dry_run=dry_run,
                partition=partition,
                expected_status=expected_status,
            )
        except Exception as exc:
            await self._emit(
                RecoveryAuditEvent(
                    document_id=document_id,
                    action=action,
                    dry_run=dry_run,
                    succeeded=False,
                    applied=False,
                    actor=actor,
                    error_type=type(exc).__name__,
                    error_message=str(exc),
                )
            )
            raise
        await self._emit(
            RecoveryAuditEvent(
                document_id=document_id,
                action=action,
                dry_run=dry_run,
                succeeded=True,
                applied=result.applied,
                actor=actor,
            )
        )
        return result

    async def _apply(
        self,
        document_id: str,
        action: RecoveryAction,
        *,
        storage_key: str | None,
        dry_run: bool,
        partition: DocumentPartition,
        expected_status: DocumentStatus | None,
    ) -> ReconciliationResult:
        _validate_partition(partition)
        if not isinstance(action, RecoveryAction):
            raise ValidationError("action must be a RecoveryAction")
        inspection = await self.inspect_document(document_id, partition=partition)
        if action is RecoveryAction.PURGE_ORPHAN_OBJECT:
            if storage_key is None or not storage_key.strip():
                raise ValidationError("storage_key is required for orphan purge")
            expected_prefix = f"{partition_storage_prefix(partition)}{document_id}/"
            if not storage_key.startswith(expected_prefix):
                raise ValidationError(
                    "storage_key does not belong to the document partition namespace"
                )
            if inspection.metadata_exists:
                store = self._metadata_store
                referenced = storage_key == inspection.storage_key
                if isinstance(store, AsyncVersionMetadataStore):
                    snapshots = await store.list_versions(
                        document_id, partition=partition
                    )
                    referenced = any(
                        snapshot.metadata.storage_key == storage_key
                        for snapshot in snapshots
                    )
                if referenced:
                    raise ValidationError(
                        "the supplied storage key belongs to a document version"
                    )
            try:
                exists = await self._object_store.object_exists(
                    document_id, storage_key
                )
            except Exception as exc:
                raise StorageError(
                    f"Failed to inspect orphan object for {document_id}"
                ) from exc
            if not exists:
                raise ValidationError(
                    "orphan purge requires an existing object at the supplied storage_key"
                )
            if not dry_run:
                try:
                    await self._object_store.delete_object(document_id, storage_key)
                except Exception as exc:
                    raise StorageError(
                        f"Failed to purge orphan object for {document_id}"
                    ) from exc
            return ReconciliationResult(
                document_id=document_id,
                action=action,
                applied=not dry_run,
                inspection=DocumentInspection(
                    document_id=document_id,
                    metadata_exists=False,
                    status=None,
                    object_exists=dry_run,
                    storage_key=storage_key,
                    consistent=not dry_run,
                    issue=RecoveryIssue.METADATA_MISSING
                    if dry_run
                    else RecoveryIssue.NONE,
                ),
            )
        if not inspection.metadata_exists:
            raise DocumentNotFoundError(
                f"Document not found: {document_id}",
                document_id=document_id,
            )
        if expected_status is not None and inspection.status is not expected_status:
            raise ValidationError("document status changed after recovery was planned")
        if storage_key is not None and inspection.storage_key != storage_key:
            raise ValidationError("document content changed after recovery was planned")
        if action in (
            RecoveryAction.COMPLETE_DELETION_SOFT,
            RecoveryAction.COMPLETE_DELETION_HARD,
        ):
            store = self._metadata_store
            pending_purge = isinstance(
                store, AsyncVersionMetadataStore
            ) and await store.has_pending_purge(document_id, partition=partition)
            hard_delete = action is RecoveryAction.COMPLETE_DELETION_HARD
            if pending_purge and not hard_delete:
                raise ValidationError(
                    "a hard deletion cannot be completed as a soft deletion"
                )
            if inspection.status is not DocumentStatus.DELETING and not pending_purge:
                raise ValidationError("completion requires a pending deletion")
            if hard_delete and not pending_purge and inspection.object_exists:
                raise ValidationError(
                    "legacy hard deletion completion requires an absent current object"
                )
            if not dry_run:
                metadata = await self._get_metadata(document_id, partition=partition)
                if (
                    metadata.status is not inspection.status
                    or metadata.storage_key != inspection.storage_key
                ):
                    raise ValidationError("document changed while checking deletion")
                if hard_delete:
                    await self._hard_delete(metadata, hard_delete=True)
                else:
                    await self._set_failed(metadata, DocumentStatus.DELETED)
        elif action is RecoveryAction.MARK_FAILED:
            if (
                inspection.issue is not RecoveryIssue.OBJECT_MISSING
                or inspection.status is DocumentStatus.DELETED
            ):
                raise ValidationError(
                    "mark failed requires an absent object and a document outside deletion"
                )
            if not dry_run:
                metadata = await self._get_metadata(document_id, partition=partition)
                if (
                    metadata.status is not inspection.status
                    or metadata.storage_key != inspection.storage_key
                ):
                    raise ValidationError(
                        "document changed while checking missing content"
                    )
                await self._set_failed(metadata, DocumentStatus.FAILED)
        return ReconciliationResult(
            document_id=document_id,
            action=action,
            applied=not dry_run,
            inspection=await self.inspect_document(
                document_id,
                partition=partition,
            ),
        )

    async def execute_reconciliation_plan(
        self,
        plan: ReconciliationPlan,
        *,
        partition: DocumentPartition,
        actor: str | None = None,
    ) -> BatchReconciliationResult:
        if not isinstance(plan, ReconciliationPlan):
            raise ValidationError("plan must be a ReconciliationPlan")
        if plan.partition != partition:
            raise ValidationError(
                "reconciliation plan partition does not match request"
            )
        results = [
            await self._reconcile_item(
                item.document_id,
                item.action,
                storage_key=item.storage_key,
                actor=actor,
                partition=partition,
                expected_status=plan.status,
            )
            for item in plan.items
        ]
        return BatchReconciliationResult(
            partition=partition,
            status=plan.status,
            action=plan.action,
            dry_run=False,
            offset=0,
            limit=len(plan.items),
            items=results,
        )

    async def reconcile_documents(
        self,
        *,
        status: DocumentStatus,
        action: RecoveryAction,
        offset: int = 0,
        limit: int = 100,
        dry_run: bool = False,
        actor: str | None = None,
        partition: DocumentPartition,
        candidates: list[DocumentMetadata] | None = None,
    ) -> BatchReconciliationResult:
        _validate_partition(partition)
        if not isinstance(action, RecoveryAction):
            raise ValidationError("action must be a RecoveryAction")
        selected = candidates
        if selected is None:
            selected = await self._list_candidates(
                status=status,
                offset=offset,
                limit=limit,
                partition=partition,
            )
        items = [
            await self._reconcile_item(
                item.document_id,
                action,
                dry_run=dry_run,
                actor=actor,
                partition=partition,
                expected_status=status,
            )
            for item in selected
        ]
        return BatchReconciliationResult(
            partition=partition,
            status=status,
            action=action,
            dry_run=dry_run,
            offset=offset,
            limit=limit,
            items=items,
        )

    async def _reconcile_item(
        self,
        document_id: str,
        action: RecoveryAction,
        *,
        storage_key: str | None = None,
        dry_run: bool = False,
        actor: str | None = None,
        partition: DocumentPartition,
        expected_status: DocumentStatus | None = None,
    ) -> ReconciliationResult:
        try:
            return await self.reconcile_document(
                document_id,
                action,
                storage_key=storage_key,
                dry_run=dry_run,
                actor=actor,
                partition=partition,
                expected_status=expected_status,
            )
        except Exception as exc:  # noqa: BLE001 - each recovery item is isolated
            try:
                inspection = await self.inspect_document(
                    document_id,
                    partition=partition,
                )
            except Exception:  # noqa: BLE001 - preserve the original item failure
                inspection = None
            return ReconciliationResult(
                document_id=document_id,
                action=action,
                applied=False,
                inspection=inspection,
                error_type=type(exc).__name__,
                error_message=str(exc),
            )

    async def _emit(self, event: RecoveryAuditEvent) -> None:
        result = self._emit_audit(event)
        if inspect.isawaitable(result):
            await result
