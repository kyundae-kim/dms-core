from __future__ import annotations

import asyncio
from dataclasses import replace
from hashlib import sha256

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

import dms
from dms.domain.interfaces import PutObjectRequest
from dms.domain.models import UploadAttempt, UploadOperationState
from dms.infrastructure.metadata.async_operations import (
    AsyncSqlAlchemyUploadOperationStore,
)
from dms.infrastructure.metadata.async_sqlite import AsyncSqliteMetadataStore
from dms.sdk.contracts import partition_operation_scope
from dms.sdk.documents import _canonical_json
from dms.sdk.upload import UploadService, build_upload_fingerprint
from test_dms.test_sdk_async_contract import MutationGate
from test_dms.test_sdk_native_async_partitions import AsyncObjectMemoryStore

PERSONAL = dms.DocumentPartition.personal("lifecycle")
GROUP = dms.DocumentPartition.group("lifecycle")


@pytest.fixture
async def lifecycle(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'lifecycle.db'}")
    objects = AsyncObjectMemoryStore()

    async def assemble(*, access_policy=None):
        metadata = AsyncSqliteMetadataStore(engine)
        operations = AsyncSqlAlchemyUploadOperationStore(engine)
        await metadata.initialize()
        await operations.initialize()
        sdk = dms.AsyncDocumentManagementSDK.from_async_components(
            metadata_store=metadata,
            object_store=objects,
            operation_store=operations,
            access_policy=access_policy,
        )
        return sdk, metadata, operations

    try:
        yield assemble, objects
    finally:
        await engine.dispose()


def _request(document_id, *, filename="Plan.TXT", metadata=None, **options):
    return dms.UploadDocumentRequest(
        document_id=document_id,
        content=b"version one",
        filename=filename,
        content_type="text/plain",
        metadata=metadata,
        **options,
    )


async def test_search_binds_cursor_to_real_json_filters_and_partition(lifecycle):
    assemble, _ = lifecycle
    sdk, _, _ = await assemble()
    for document_id, partition, fields in (
        (
            "personal-match-a",
            PERSONAL,
            {"tag": {"type": "report", "values": [1, None]}},
        ),
        (
            "personal-match-b",
            PERSONAL,
            {"tag": {"values": [1, None], "type": "report"}},
        ),
        (
            "personal-wrong-type",
            PERSONAL,
            {"tag": {"type": "report", "values": [True, None]}},
        ),
        (
            "personal-other-name",
            PERSONAL,
            {"tag": {"type": "report", "values": [1, None]}},
        ),
        ("group-match", GROUP, {"tag": {"type": "report", "values": [1, None]}}),
    ):
        filename = "other.pdf" if document_id == "personal-other-name" else "Plan.TXT"
        await sdk.upload_document(
            _request(document_id, filename=filename, metadata=fields),
            partition=partition,
        )
    criteria = {"tag": {"type": "report", "values": [1, None]}}
    options = {
        "partition": PERSONAL,
        "filename": "PLAN",
        "metadata": criteria,
        "limit": 1,
    }
    first = await sdk.search_documents(**options)
    assert [item.document_id for item in first] == ["personal-match-b"]
    assert first.next_cursor is not None
    final = await sdk.search_documents(
        cursor=first.next_cursor,
        **(
            options
            | {
                "filename": "plan",
                "metadata": {"tag": {"values": [1, None], "type": "report"}},
            }
        ),
    )
    assert [item.document_id for item in final] == ["personal-match-a"]
    assert final.next_cursor is None
    for changed in (
        {"filename": "other"},
        {"metadata": {"tag": {"type": "report", "values": [True, None]}}},
        {"partition": GROUP},
        {"limit": 2},
        {"status": dms.DocumentStatus.AVAILABLE},
    ):
        with pytest.raises(dms.ValidationError):
            await sdk.search_documents(cursor=first.next_cursor, **(options | changed))
    with pytest.raises(dms.ValidationError):
        await sdk.list_documents(partition=PERSONAL, limit=1, cursor=first.next_cursor)


async def test_search_reaches_sparse_matches_beyond_backend_batch(lifecycle):
    assemble, _ = lifecycle
    sdk, store, _ = await assemble()
    await sdk.upload_document(
        _request("found-first", metadata={"tag": None}), partition=PERSONAL
    )
    entry = await sdk.get_internal_document_metadata("found-first", partition=PERSONAL)
    await store.save_metadata(replace(entry, document_id="found-second"))
    for index in range(101):
        await store.save_metadata(
            replace(entry, document_id=f"skip-{index:03}", extra_metadata={})
        )
    first = await sdk.search_documents(
        metadata={"tag": None}, partition=PERSONAL, limit=1
    )
    assert first.items[0].document_id == "found-second"
    assert first.next_cursor is not None
    second = await sdk.search_documents(
        metadata={"tag": None}, partition=PERSONAL, limit=1, cursor=first.next_cursor
    )
    assert second.items[0].document_id == "found-first"
    assert second.next_cursor is None


async def test_metadata_versions_trash_and_restore_keep_snapshots(lifecycle):
    assemble, objects = lifecycle
    sdk, _, _ = await assemble()
    await sdk.upload_document(
        _request("versioned", metadata={"label": "old", "obsolete": True}),
        partition=PERSONAL,
    )
    patched = await sdk.update_document_extra_metadata(
        "versioned", metadata={"label": "first", "added": 1}, partition=PERSONAL
    )
    assert patched.document_id == "versioned"
    assert patched.partition == PERSONAL
    await sdk.delete_document_extra_metadata(
        "versioned", keys=["obsolete"], partition=PERSONAL
    )
    assert await sdk.get_document_extra_metadata("versioned", partition=PERSONAL) == {
        "label": "first",
        "added": 1,
    }
    version = await sdk.upload_document_version(
        "versioned",
        content=b"version two",
        metadata={"label": "second"},
        partition=PERSONAL,
    )
    assert version.number == 2
    assert not hasattr(version.metadata, "storage_key")
    previous = await sdk.get_document_version("versioned", 1, partition=PERSONAL)
    assert previous.metadata.extra_metadata == {"label": "first", "added": 1}
    async with await sdk.get_document_version_content_stream(
        "versioned", 1, partition=PERSONAL
    ) as stream:
        assert b"".join([chunk async for chunk in stream]) == b"version one"
    assert objects.close_calls == 1

    await sdk.soft_delete_document("versioned", partition=PERSONAL)
    assert not (await sdk.search_documents(filename="plan", partition=PERSONAL)).items
    assert not (await sdk.list_trash(partition=GROUP)).items
    trash = await sdk.list_trash(partition=PERSONAL)
    assert [item.document_id for item in trash] == ["versioned"]
    assert trash.items[0].deleted_at is not None
    assert len(objects.items) == 2
    with pytest.raises(dms.DocumentDeletedError):
        await sdk.get_document_version_content("versioned", 1, partition=PERSONAL)
    with pytest.raises(dms.DocumentNotFoundError):
        await sdk.restore_document("versioned", partition=GROUP)
    with pytest.raises(dms.DocumentNotFoundError):
        await sdk.get_document_version("versioned", 1, partition=GROUP)

    recreated, _, _ = await assemble()
    restored = await recreated.restore_document("versioned", partition=PERSONAL)
    assert restored.deleted_at is None
    assert (
        await recreated.get_document_content("versioned", partition=PERSONAL)
    ).content == b"version two"
    selected = await recreated.restore_document_version(
        "versioned", 1, partition=PERSONAL
    )
    assert selected.number == 3
    assert selected.metadata.extra_metadata == {"label": "first", "added": 1}
    assert (
        await recreated.get_document_content("versioned", partition=PERSONAL)
    ).content == b"version one"
    assert [
        item.number
        for item in await recreated.list_document_versions(
            "versioned", partition=PERSONAL
        )
    ] == [3, 2, 1]
    await recreated.hard_delete_document("versioned", partition=PERSONAL)
    assert not objects.items
    with pytest.raises(dms.DocumentNotFoundError):
        await recreated.list_document_versions("versioned", partition=PERSONAL)


@pytest.mark.parametrize("raises", [False, True])
async def test_async_lifecycle_denial_happens_before_mutations(lifecycle, raises):
    assemble, objects = lifecycle
    sdk, _, _ = await assemble()
    await sdk.upload_document(_request("protected"), partition=PERSONAL)
    await sdk.upload_document(_request("deleted"), partition=PERSONAL)
    await sdk.soft_delete_document("deleted", partition=PERSONAL)
    context = dms.AccessContext(subject="reader")
    seen = []

    class DenyingPolicy:
        async def allows(self, *, operation, context, metadata):
            seen.append((operation, context))
            if raises:
                raise RuntimeError("policy unavailable")
            return False

    restricted, _, _ = await assemble(access_policy=DenyingPolicy())
    partition_options = {"partition": PERSONAL, "access_context": context}
    before = objects.items.copy()
    for operation in (
        restricted.search_documents(filename="Plan", **partition_options),
        restricted.list_trash(**partition_options),
        restricted.update_document_extra_metadata(
            "protected", metadata={"new": True}, **partition_options
        ),
        restricted.delete_document_extra_metadata(
            "protected", keys=["new"], **partition_options
        ),
        restricted.upload_document_version(
            "protected", content=b"rejected", **partition_options
        ),
        restricted.restore_document_version("protected", 1, **partition_options),
        restricted.restore_document("deleted", **partition_options),
        restricted.reconcile_upload_operation(
            scope="scope", idempotency_key="key", **partition_options
        ),
    ):
        with pytest.raises(dms.AccessDeniedError):
            await operation
    assert len(seen) == 8
    assert all(received == context for _, received in seen)
    assert objects.items == before
    assert await sdk.get_document_extra_metadata("protected", partition=PERSONAL) == {}
    assert (await sdk.list_trash(partition=PERSONAL)).items[0].document_id == "deleted"


@pytest.mark.parametrize("fails_after_objects", [False, True])
async def test_hard_delete_recovers_all_versions_after_partial_failure(
    lifecycle, monkeypatch, fails_after_objects
):
    assemble, objects = lifecycle
    sdk, store, _ = await assemble()
    await sdk.upload_document(_request("interrupted-purge"), partition=PERSONAL)
    original_key = next(iter(objects.items))
    await sdk.upload_document_version(
        "interrupted-purge", content=b"new", partition=PERSONAL
    )
    with monkeypatch.context() as patch:
        if fails_after_objects:

            async def fail_purge(expected):
                raise OSError("metadata unavailable")

            patch.setattr(store, "finish_purge", fail_purge)
            error = dms.ConsistencyError
            status = dms.DocumentStatus.DELETING
        else:
            delete = objects.delete_object

            async def fail_old_object(document_id, storage_key):
                if storage_key == original_key:
                    raise OSError("object unavailable")
                await delete(document_id, storage_key)

            patch.setattr(objects, "delete_object", fail_old_object)
            error = dms.StorageError
            status = dms.DocumentStatus.FAILED
        with pytest.raises(error):
            await sdk.hard_delete_document("interrupted-purge", partition=PERSONAL)
    assert set(objects.items) == (set() if fails_after_objects else {original_key})
    recreated, _, _ = await assemble()
    inspection = await recreated.inspect_document(
        "interrupted-purge", partition=PERSONAL
    )
    assert inspection.status is status
    assert inspection.issue is dms.RecoveryIssue.DELETION_INCOMPLETE
    with pytest.raises(dms.ValidationError):
        await recreated.reconcile_document(
            "interrupted-purge",
            dms.RecoveryAction.COMPLETE_DELETION_SOFT,
            partition=PERSONAL,
        )
    preview = await recreated.reconcile_documents(
        partition=PERSONAL,
        status=status,
        action=dms.RecoveryAction.COMPLETE_DELETION_HARD,
        dry_run=True,
    )
    assert preview.eligible == 1
    with pytest.raises(dms.ValidationError):
        await recreated.execute_reconciliation_plan(preview.to_plan(), partition=GROUP)
    applied = await recreated.execute_reconciliation_plan(
        preview.to_plan(), partition=PERSONAL
    )
    assert applied.applied == 1
    assert not objects.items
    assert (
        await recreated.execute_reconciliation_plan(
            preview.to_plan(), partition=PERSONAL
        )
    ).failed == 1


async def test_recovery_preserves_referenced_versions_and_revalidates_planned_head(
    lifecycle,
):
    assemble, objects = lifecycle
    sdk, store, _ = await assemble()
    await sdk.upload_document(_request("orphan-version"), partition=PERSONAL)
    first = await sdk.get_internal_document_metadata(
        "orphan-version", partition=PERSONAL
    )
    await sdk.upload_document_version(
        "orphan-version", content=b"second", partition=PERSONAL
    )
    head = await sdk.get_internal_document_metadata(
        "orphan-version", partition=PERSONAL
    )
    orphan_key = UploadService._build_storage_key(
        document_id="orphan-version", filename="orphan.txt", partition=PERSONAL
    )
    await objects.put_object(
        PutObjectRequest(
            document_id="orphan-version",
            storage_key=orphan_key,
            content=b"orphan",
            content_type="text/plain",
            filename="orphan.txt",
        )
    )
    purge = dms.RecoveryAction.PURGE_ORPHAN_OBJECT
    with pytest.raises(dms.ValidationError):
        await sdk.reconcile_document(
            "orphan-version", purge, storage_key=first.storage_key, partition=PERSONAL
        )
    dry_run = await sdk.reconcile_document(
        "orphan-version",
        purge,
        storage_key=orphan_key,
        partition=PERSONAL,
        dry_run=True,
    )
    assert not dry_run.applied and orphan_key in objects.items
    assert (
        await sdk.reconcile_document(
            "orphan-version", purge, storage_key=orphan_key, partition=PERSONAL
        )
    ).applied
    assert set(objects.items) == {first.storage_key, head.storage_key}
    await objects.delete_object("orphan-version", head.storage_key)
    plan = (
        await sdk.reconcile_documents(
            partition=PERSONAL,
            status=dms.DocumentStatus.AVAILABLE,
            action=dms.RecoveryAction.MARK_FAILED,
            dry_run=True,
        )
    ).to_plan()
    assert len(plan.items) == 1
    await store.compare_and_update(
        head, replace(head, status=dms.DocumentStatus.FAILED)
    )
    restored = await sdk.restore_document_version(
        "orphan-version", 1, partition=PERSONAL
    )
    assert restored.number == 3
    result = await sdk.execute_reconciliation_plan(plan, partition=PERSONAL)
    assert result.items[0].error_type == "ValidationError"
    assert (
        await sdk.get_document_metadata("orphan-version", partition=PERSONAL)
    ).status is dms.DocumentStatus.AVAILABLE


async def test_new_version_commit_is_atomic_during_race_and_cancellation(
    lifecycle, monkeypatch
):
    assemble, objects = lifecycle
    sdk, store, _ = await assemble()
    other_sdk, _, _ = await assemble()
    await sdk.upload_document(_request("race"), partition=PERSONAL)
    gate = MutationGate()
    append = store.append_version

    async def await_commit(expected, replacement):
        await gate.pause()
        return await append(expected, replacement)

    monkeypatch.setattr(store, "append_version", await_commit)
    task = asyncio.create_task(
        sdk.upload_document_version("race", content=b"staged", partition=PERSONAL)
    )
    try:
        await asyncio.wait_for(gate.started.wait(), 5)
        winner = await other_sdk.upload_document_version(
            "race", content=b"winner", partition=PERSONAL
        )
        assert winner.number == 2
    finally:
        gate.release.set()
    with pytest.raises(dms.ConsistencyError):
        await asyncio.wait_for(task, 5)
    assert {value[0] for value in objects.items.values()} == {b"version one", b"winner"}

    gate = MutationGate()
    task = asyncio.create_task(
        sdk.upload_document_version(
            "race", content=b"commits on cancel", partition=PERSONAL
        )
    )
    await gate.cancel(task)
    assert [
        item.number
        for item in await other_sdk.list_document_versions("race", partition=PERSONAL)
    ] == [3, 2, 1]
    assert (
        await other_sdk.get_document_content("race", partition=PERSONAL)
    ).content == b"commits on cancel"


async def test_upload_recovers_commit_acknowledgment_and_missing_body(
    lifecycle, monkeypatch
):
    assemble, objects = lifecycle
    sdk, _, operations = await assemble()
    request = _request(
        None,
        metadata={"tag": "original"},
        idempotency_scope="reports",
        idempotency_key="same",
    )
    keys = {"partition": PERSONAL, "scope": "reports", "idempotency_key": "same"}

    async def fail_acknowledgment(operation, *, state):
        raise OSError("upload record commit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(operations, "transition", fail_acknowledgment)
        with pytest.raises(dms.MetadataStoreError):
            await sdk.upload_document(request, partition=PERSONAL)
    recreated, _, _ = await assemble()
    preview = await recreated.reconcile_upload_operation(**keys)
    assert preview.operation.state is UploadOperationState.PENDING
    assert preview.target_state is UploadOperationState.SUCCEEDED
    assert preview.metadata_exists and preview.object_exists and not preview.applied
    recovered = await recreated.reconcile_upload_operation(**keys, dry_run=False)
    assert recovered.applied and not recovered.requires_abandoned
    result = await recreated.upload_document(request, partition=PERSONAL)
    assert not result.created and result.document_id == preview.operation.document_id
    with pytest.raises(dms.IdempotencyConflictError):
        await recreated.upload_document(
            replace(request, metadata={"tag": "different"}), partition=PERSONAL
        )
    with pytest.raises(dms.UploadOperationNotFoundError):
        await recreated.reconcile_upload_operation(**(keys | {"partition": GROUP}))
    key = next(iter(objects.items))
    await objects.delete_object(result.document_id, key)
    missing = await recreated.reconcile_upload_operation(**keys, dry_run=False)
    assert missing.operation.state is UploadOperationState.FAILED
    repaired = await recreated.upload_document(request, partition=PERSONAL)
    assert repaired.document_id == result.document_id and not repaired.created
    assert objects.items[key][0] == request.content
    assert (
        await recreated.get_upload_operation(**keys)
    ).state is UploadOperationState.SUCCEEDED
    await recreated.update_document_extra_metadata(
        result.document_id,
        partition=PERSONAL,
        metadata={"tag": "edited later"},
    )
    replay = await recreated.upload_document(request, partition=PERSONAL)
    assert replay.metadata.to_public_dict() == result.metadata.to_public_dict()


async def test_confirmed_version_commit_preserves_object_when_acknowledgment_is_lost(
    lifecycle, monkeypatch
):
    assemble, objects = lifecycle
    sdk, store, _ = await assemble()
    await sdk.upload_document(_request("lost-version-ack"), partition=PERSONAL)
    append = store.append_version

    async def lost_response(expected, replacement):
        await append(expected, replacement)
        raise OSError("connection closed after commit")

    monkeypatch.setattr(store, "append_version", lost_response)
    version = await sdk.upload_document_version(
        "lost-version-ack", partition=PERSONAL, content=b"committed"
    )
    assert version.number == 2
    assert {stored[0] for stored in objects.items.values()} == {
        b"version one",
        b"committed",
    }
    assert (
        await sdk.get_document_content("lost-version-ack", partition=PERSONAL)
    ).content == b"committed"


async def test_interrupted_upload_cleanup_serializes_retry_and_finishes_on_cancel(
    lifecycle, monkeypatch
):
    assemble, objects = lifecycle
    sdk, _, operations = await assemble()
    request = _request(
        "abandoned", idempotency_scope="reports", idempotency_key="pending"
    )
    checksum = sha256(request.content).hexdigest()
    scope = partition_operation_scope(PERSONAL, "reports")
    claim = await operations.claim(
        scope=scope,
        idempotency_key="pending",
        document_id="abandoned",
        fingerprint=build_upload_fingerprint(
            checksum=checksum,
            filename=request.filename,
            content_type=request.content_type,
            size=len(request.content),
            document_id=request.document_id,
            partition=PERSONAL,
        ),
    )
    storage_key = UploadService._build_storage_key(
        document_id="abandoned", filename=request.filename, partition=PERSONAL
    )
    await operations.save_attempt(
        claim.operation,
        UploadAttempt(
            storage_key=storage_key,
            request_details=sha256(
                _canonical_json([{}, None, None]).encode()
            ).hexdigest(),
        ),
    )
    await objects.put_object(
        PutObjectRequest(
            document_id="abandoned",
            storage_key=storage_key,
            content=request.content,
            content_type=request.content_type,
            filename=request.filename,
        )
    )
    options = {"partition": PERSONAL, "scope": "reports", "idempotency_key": "pending"}
    preview = await sdk.reconcile_upload_operation(**options)
    assert (
        preview.requires_abandoned
        and preview.object_exists
        and not preview.metadata_exists
    )
    with pytest.raises(dms.IdempotencyInProgressError):
        await sdk.reconcile_upload_operation(**options, dry_run=False)
    gate = MutationGate()
    delete = objects.delete_object

    async def pause_after_cleanup(document_id, storage_key):
        await delete(document_id, storage_key)
        await gate.pause()

    monkeypatch.setattr(objects, "delete_object", pause_after_cleanup)
    task = asyncio.create_task(
        sdk.reconcile_upload_operation(**options, dry_run=False, abandoned=True)
    )
    await asyncio.wait_for(gate.started.wait(), 5)
    recreated, _, _ = await assemble()
    with pytest.raises(dms.IdempotencyInProgressError):
        await recreated.upload_document(request, partition=PERSONAL)
    await gate.cancel(task)
    assert (
        await recreated.get_upload_operation(**options)
    ).state is UploadOperationState.FAILED
    assert not objects.items
    assert (
        await recreated.upload_document(request, partition=PERSONAL)
    ).document_id == "abandoned"
    assert set(objects.items) == {storage_key}
