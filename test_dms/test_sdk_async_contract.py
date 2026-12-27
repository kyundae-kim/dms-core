from __future__ import annotations

import asyncio
from dataclasses import replace
from io import BytesIO

import pytest

import dms
from dms.domain.interfaces import PutObjectRequest
from test_dms.test_sdk_native_async_partitions import (
    AsyncBytesStream,
    AsyncMetadataMemoryStore,
    AsyncObjectMemoryStore,
    AsyncOperationMemoryStore,
)

PARTITION = dms.DocumentPartition.personal("async-contract")


def _request(document_id: str, **options) -> dms.UploadDocumentRequest:
    return dms.UploadDocumentRequest(
        document_id=document_id,
        content=b"body",
        filename=f"{document_id}.txt",
        content_type="text/plain",
        **options,
    )


class MutationGate:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def pause(self) -> None:
        self.started.set()
        await self.release.wait()

    async def cancel(self, task: asyncio.Task) -> None:
        try:
            await asyncio.wait_for(self.started.wait(), 5)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            self.release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)


async def test_async_upload_limit_applies_to_bytes_file_and_stream(tmp_path) -> None:
    metadata = AsyncMetadataMemoryStore()
    objects = AsyncObjectMemoryStore()
    sdk = dms.AsyncDocumentManagementSDK(
        metadata_store=metadata, object_store=objects, max_file_size=3
    )
    path = tmp_path / "large.txt"
    path.write_bytes(b"body")
    reader = AsyncBytesStream(b"body")
    stream = dms.AsyncUploadDocumentStreamRequest(
        stream=reader, size=4, filename="large.txt", content_type="text/plain"
    )

    with pytest.raises(dms.PayloadTooLargeError):
        await sdk.upload_document(_request("large"), partition=PARTITION)
    with pytest.raises(dms.PayloadTooLargeError):
        await sdk.upload_file(path, partition=PARTITION)
    with pytest.raises(dms.PayloadTooLargeError):
        await sdk.upload_document_stream(stream, partition=PARTITION)

    assert not objects.items
    assert await reader.read() == b"body"
    assert not (await sdk.list_documents(partition=PARTITION)).items


async def test_async_stream_rolls_back_when_metadata_write_fails() -> None:
    class FailingMetadata(AsyncMetadataMemoryStore):
        async def save_metadata(self, metadata):
            raise OSError("metadata write failed")

    objects = AsyncObjectMemoryStore()
    sdk = dms.AsyncDocumentManagementSDK(
        metadata_store=FailingMetadata(), object_store=objects
    )
    reader = AsyncBytesStream(b"body")
    with pytest.raises(dms.ConsistencyError):
        await sdk.upload_document_stream(
            dms.AsyncUploadDocumentStreamRequest(
                stream=reader, size=4, filename="body.txt", content_type="text/plain"
            ),
            partition=PARTITION,
        )
    assert not reader.closed
    assert not objects.items


async def test_async_short_stream_cleans_an_object_written_before_adapter_failure():
    class PartialObjectStore(AsyncObjectMemoryStore):
        async def put_object_stream(self, request):
            content = await request.stream.read(request.size)
            await super().put_object(
                PutObjectRequest(
                    document_id=request.document_id,
                    storage_key=request.storage_key,
                    content=content,
                    content_type=request.content_type,
                    filename=request.filename,
                )
            )
            assert not await request.stream.read(request.size - len(content))
            raise OSError("writer stopped after saving a shortened object")

    objects = PartialObjectStore()
    sdk = dms.AsyncDocumentManagementSDK(
        metadata_store=AsyncMetadataMemoryStore(), object_store=objects
    )
    with pytest.raises(dms.ValidationError):
        await sdk.upload_document_stream(
            dms.AsyncUploadDocumentStreamRequest(
                stream=AsyncBytesStream(b"short"),
                size=9,
                filename="short.txt",
                content_type="text/plain",
            ),
            partition=PARTITION,
        )
    assert not objects.items
    assert not (await sdk.list_documents(partition=PARTITION)).items


@pytest.mark.parametrize("stream", [False, True])
async def test_confirmed_upload_commit_preserves_body_if_acknowledgment_is_lost(stream):
    class UnconfirmedMetadataStore(AsyncMetadataMemoryStore):
        async def save_metadata(self, metadata):
            await super().save_metadata(metadata)
            raise OSError("connection closed after commit")

    sdk = dms.AsyncDocumentManagementSDK(
        metadata_store=UnconfirmedMetadataStore(), object_store=AsyncObjectMemoryStore()
    )
    request = _request("commit-response")
    if stream:
        result = await sdk.upload_document_stream(
            dms.AsyncUploadDocumentStreamRequest(
                document_id=request.document_id,
                stream=AsyncBytesStream(request.content),
                size=len(request.content),
                filename=request.filename,
                content_type=request.content_type,
            ),
            partition=PARTITION,
        )
    else:
        result = await sdk.upload_document(request, partition=PARTITION)

    assert result.created
    body = await sdk.get_document_content(result.document_id, partition=PARTITION)
    assert body.content == request.content


@pytest.mark.parametrize("hard_delete", [False, True])
async def test_async_delete_finishes_before_cancellation(
    hard_delete: bool,
) -> None:
    gate = MutationGate()

    class PausingObjectStore(AsyncObjectMemoryStore):
        async def delete_object(self, document_id: str, storage_key: str) -> None:
            await super().delete_object(document_id, storage_key)
            if hard_delete:
                await gate.pause()

    class PausingMetadataStore(AsyncMetadataMemoryStore):
        async def update_metadata(self, metadata):
            if not hard_delete and metadata.status is dms.DocumentStatus.DELETED:
                await gate.pause()
            return await super().update_metadata(metadata)

    objects = PausingObjectStore()
    sdk = dms.AsyncDocumentManagementSDK(
        metadata_store=PausingMetadataStore(), object_store=objects
    )
    await sdk.upload_document(_request("delete"), partition=PARTITION)
    task = asyncio.create_task(
        sdk.delete_document("delete", partition=PARTITION, hard_delete=hard_delete)
    )

    await gate.cancel(task)

    if hard_delete:
        assert not objects.items
        with pytest.raises(dms.DocumentNotFoundError):
            await sdk.get_internal_document_metadata("delete", partition=PARTITION)
    else:
        result = await sdk.get_internal_document_metadata("delete", partition=PARTITION)
        assert result.status is dms.DocumentStatus.DELETED
        assert await objects.object_exists("delete", result.storage_key)
        with pytest.raises(dms.DocumentDeletedError):
            await sdk.get_document_content_stream("delete", partition=PARTITION)


async def test_async_reset_finishes_other_stores_before_cancellation() -> None:
    gate = MutationGate()

    class PausingObjectStore(AsyncObjectMemoryStore):
        async def clear_partition(self, *, partition: dms.DocumentPartition) -> int:
            result = await super().clear_partition(partition=partition)
            await gate.pause()
            return result

    metadata = AsyncMetadataMemoryStore()
    objects = PausingObjectStore()
    operations = AsyncOperationMemoryStore()
    sdk = dms.AsyncDocumentManagementSDK(
        metadata_store=metadata, object_store=objects, operation_store=operations
    )
    await sdk.upload_document(
        _request("reset", idempotency_scope="reset", idempotency_key="request"),
        partition=PARTITION,
    )
    task = asyncio.create_task(
        sdk.initialize_partition_for_data_load(partition=PARTITION)
    )

    await gate.cancel(task)

    assert not objects.items
    assert not (await sdk.list_documents(partition=PARTITION)).items
    assert not operations.records


async def test_async_reset_preserves_partial_counts_and_continues() -> None:
    class PartiallyFailingObjects(AsyncObjectMemoryStore):
        async def clear_all(self) -> int:
            result = await super().clear_all()
            error = OSError("cleanup failed")
            error.dms_deleted_count = result  # type: ignore[attr-defined]
            raise error

    operations = AsyncOperationMemoryStore()
    sdk = dms.AsyncDocumentManagementSDK(
        metadata_store=AsyncMetadataMemoryStore(),
        object_store=PartiallyFailingObjects(),
        operation_store=operations,
    )
    await sdk.upload_document(
        _request("reset", idempotency_scope="reset", idempotency_key="request"),
        partition=PARTITION,
    )
    with pytest.raises(dms.DataResetError) as exc:
        await sdk.initialize_for_data_load()
    assert exc.value.failed_stores == ("objects",)
    assert exc.value.result.total_deleted == 3
    assert not exc.value.result.ready_for_data_load
    assert not (await sdk.list_documents(partition=PARTITION)).items
    assert not operations.records


async def test_async_recovery_plan_finishes_other_items_before_cancellation() -> None:
    gate = MutationGate()

    class PausingMetadataStore(AsyncMetadataMemoryStore):
        async def update_metadata(self, metadata):
            result = await super().update_metadata(metadata)
            if (
                metadata.status is dms.DocumentStatus.DELETED
                and not gate.started.is_set()
            ):
                await gate.pause()
            return result

    metadata = PausingMetadataStore()
    objects = AsyncObjectMemoryStore()
    sdk = dms.AsyncDocumentManagementSDK(metadata_store=metadata, object_store=objects)
    for document_id in ("first", "second"):
        await sdk.upload_document(_request(document_id), partition=PARTITION)
        record = await metadata.get_metadata(document_id, partition=PARTITION)
        await metadata.update_metadata(
            replace(record, status=dms.DocumentStatus.DELETING)
        )
        await objects.delete_object(document_id, record.storage_key)
    dry_run = await sdk.reconcile_documents(
        status=dms.DocumentStatus.DELETING,
        action=dms.RecoveryAction.COMPLETE_DELETION_SOFT,
        dry_run=True,
        partition=PARTITION,
    )
    assert len(dry_run.items) == 2
    task = asyncio.create_task(
        sdk.execute_reconciliation_plan(dry_run.to_plan(), partition=PARTITION)
    )

    await gate.cancel(task)

    for document_id in ("first", "second"):
        current = await metadata.get_metadata(document_id, partition=PARTITION)
        assert current.status is dms.DocumentStatus.DELETED


@pytest.mark.parametrize("policy_error", [False, True])
async def test_async_policy_blocks_stores_and_output(policy_error: bool) -> None:
    class HostPolicy:
        async def allows(self, *, operation, context, metadata):
            await asyncio.sleep(0)
            assert context is not None
            if metadata is not None:
                assert not hasattr(metadata, "storage_key")
            if context.subject == "writer":
                return True
            if policy_error:
                raise OSError("host policy failure")
            return False

    objects = AsyncObjectMemoryStore()
    metadata = AsyncMetadataMemoryStore()
    operations = AsyncOperationMemoryStore()
    sdk = dms.AsyncDocumentManagementSDK(
        metadata_store=metadata,
        object_store=objects,
        operation_store=operations,
        access_policy=HostPolicy(),
    )
    writer = dms.AccessContext(subject="writer")
    denied = dms.AccessContext(subject="denied")
    await sdk.upload_document(
        _request("allowed"), partition=PARTITION, access_context=writer
    )
    source = BytesIO()

    with pytest.raises(dms.AccessDeniedError):
        await sdk.upload_document(
            _request("denied", idempotency_scope="policy", idempotency_key="key"),
            partition=PARTITION,
            access_context=denied,
        )
    with pytest.raises(dms.AccessDeniedError):
        await sdk.copy_document_to(
            "allowed", source, partition=PARTITION, access_context=denied
        )
    with pytest.raises(dms.AccessDeniedError):
        await sdk.hard_delete_document(
            "allowed", partition=PARTITION, access_context=denied
        )
    with pytest.raises(dms.AccessDeniedError):
        await sdk.initialize_for_data_load(access_context=denied)

    assert source.getvalue() == b"" and not source.closed
    assert len(objects.items) == 1
    assert not operations.records
    assert (
        await metadata.get_metadata("allowed", partition=PARTITION)
    ).status is dms.DocumentStatus.AVAILABLE


@pytest.mark.parametrize("use_plan", [False, True])
async def test_async_recovery_checks_all_permissions_before_changes(
    use_plan: bool,
) -> None:
    class HostPolicy:
        async def allows(self, *, operation, context, metadata):
            return metadata is None or metadata.document_id != "blocked"

    metadata = AsyncMetadataMemoryStore()
    objects = AsyncObjectMemoryStore()
    seed = dms.AsyncDocumentManagementSDK(metadata_store=metadata, object_store=objects)
    for document_id in ("allowed", "blocked"):
        await seed.upload_document(_request(document_id), partition=PARTITION)
        current = await metadata.get_metadata(document_id, partition=PARTITION)
        await metadata.update_metadata(
            replace(current, status=dms.DocumentStatus.DELETING)
        )
        await objects.delete_object(document_id, current.storage_key)
    sdk = dms.AsyncDocumentManagementSDK(
        metadata_store=metadata, object_store=objects, access_policy=HostPolicy()
    )
    options = {
        "status": dms.DocumentStatus.DELETING,
        "action": dms.RecoveryAction.COMPLETE_DELETION_SOFT,
        "partition": PARTITION,
    }

    if use_plan:
        preview = await seed.reconcile_documents(**options, dry_run=True)
        recovery = sdk.execute_reconciliation_plan(
            preview.to_plan(), partition=PARTITION
        )
    else:
        recovery = sdk.reconcile_documents(**options)
    with pytest.raises(dms.AccessDeniedError):
        await recovery

    for document_id in ("allowed", "blocked"):
        result = await metadata.get_metadata(document_id, partition=PARTITION)
        assert result.status is dms.DocumentStatus.DELETING


@pytest.mark.parametrize("ending", ["error", "cancel", "early"])
async def test_async_download_closes_the_body(ending: str) -> None:
    started = asyncio.Event()

    class ControlledStream(AsyncBytesStream):
        async def read(self, size: int = -1) -> bytes:
            if ending == "error":
                raise OSError("read failed")
            if ending == "cancel":
                started.set()
                await asyncio.Future()
            return await super().read(size)

    class ObjectStore(AsyncObjectMemoryStore):
        async def get_object_stream(self, document_id, storage_key):
            result = await super().get_object_stream(document_id, storage_key)
            return replace(result, stream=ControlledStream(b"body"))

    objects = ObjectStore()
    sdk = dms.AsyncDocumentManagementSDK(
        metadata_store=AsyncMetadataMemoryStore(), object_store=objects
    )
    await sdk.upload_document(_request("read"), partition=PARTITION)
    stream = await sdk.get_document_content_stream(
        "read", partition=PARTITION, chunk_size=2
    )
    if ending == "early":
        assert await anext(stream.iter_chunks()) == b"bo"
        await stream.aclose()
    elif ending == "error":
        with pytest.raises(OSError, match="read failed"):
            await anext(stream.iter_chunks())
    else:

        async def read_chunk():
            await anext(stream.iter_chunks())

        task = asyncio.create_task(read_chunk())
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)

    await stream.aclose()
    assert stream.closed
    assert objects.close_calls == 1
