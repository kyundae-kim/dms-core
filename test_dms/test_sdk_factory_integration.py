from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import replace
from io import BytesIO
from re import sub
from threading import Barrier, Event
from uuid import uuid4

import pytest
import pytest_asyncio
from minio import Minio
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

import dms
from dms import AsyncDocumentManagementSDKFactory, DocumentManagementSDKFactory
from dms.sdk.contracts import partition_storage_prefix
from test_dms.sdk_test_support import DEFAULT_PARTITION
from test_dms.test_sdk_native_async_partitions import AsyncBytesStream

pytestmark = [
    pytest.mark.integration,
]


def _integration_bucket_name() -> str:
    configured_bucket = sub(
        r"[^a-z0-9-]",
        "-",
        "documents".strip().lower(),
    ).strip("-")
    return f"{configured_bucket[:20] or 'dms'}-it-{uuid4().hex}"


def _sync_postgres_dsn() -> str:
    return "postgresql+psycopg://docmesh:postgres@postgres:5432/dms"


def _upload_request(
    document_id: str | None,
    content: bytes,
    *,
    idempotency_key: str | None = None,
    idempotency_scope: str | None = None,
) -> dms.UploadDocumentRequest:
    return dms.UploadDocumentRequest(
        document_id=document_id,
        content=content,
        filename=f"{document_id or 'generated'}.txt",
        content_type="text/plain",
        idempotency_key=idempotency_key,
        idempotency_scope=idempotency_scope,
    )


def _mismatched_stream_request(size: int) -> dms.UploadDocumentStreamRequest:
    return dms.UploadDocumentStreamRequest(
        stream=BytesIO(b"abcdef"),
        size=size,
        filename="length.txt",
        content_type="text/plain",
        document_id=f"length-{size}",
    )


@pytest.fixture()
def integration_factory() -> Iterator[
    tuple[DocumentManagementSDKFactory, Minio, Engine, str]
]:
    schema_name = f"dms_it_{uuid4().hex}"
    admin_engine = create_engine(_sync_postgres_dsn(), pool_pre_ping=True)
    minio_client = Minio(
        endpoint="minio:9000",
        access_key="minioadmin",
        secret_key="minioadmin123",
        secure=False,
    )
    bucket_name = _integration_bucket_name()

    try:
        with admin_engine.connect():
            pass
        minio_client.bucket_exists(bucket_name)
        with admin_engine.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema_name}"'))
    except Exception as exc:  # noqa: BLE001 - skip when external services are unavailable
        admin_engine.dispose()
        pytest.skip(
            "PostgreSQL and MinIO integration services are unavailable: "
            f"{type(exc).__name__}"
        )

    engine = create_engine(
        _sync_postgres_dsn(),
        connect_args={"options": f"-csearch_path={schema_name}"},
        pool_pre_ping=True,
    )
    try:
        yield (
            DocumentManagementSDKFactory(
                engine=engine,
                minio_client=minio_client,
                bucket_name=bucket_name,
            ),
            minio_client,
            engine,
            bucket_name,
        )
    finally:
        if minio_client.bucket_exists(bucket_name):
            for item in minio_client.list_objects(bucket_name, recursive=True):
                if item.object_name is not None:
                    minio_client.remove_object(bucket_name, item.object_name)
            minio_client.remove_bucket(bucket_name)
        engine.dispose()
        with admin_engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema_name}" CASCADE'))
        admin_engine.dispose()


@pytest.fixture()
def sqlite_factory() -> Iterator[
    tuple[DocumentManagementSDKFactory, Minio, Engine, str]
]:
    engine = create_engine("sqlite:///:memory:")
    minio_client = Minio(
        endpoint="minio:9000",
        access_key="minioadmin",
        secret_key="minioadmin123",
        secure=False,
    )
    bucket_name = _integration_bucket_name()

    try:
        minio_client.bucket_exists(bucket_name)
    except Exception as exc:  # noqa: BLE001 - skip when the external service is unavailable
        engine.dispose()
        pytest.skip(f"MinIO integration service is unavailable: {type(exc).__name__}")

    try:
        yield (
            DocumentManagementSDKFactory(
                engine=engine,
                minio_client=minio_client,
                bucket_name=bucket_name,
            ),
            minio_client,
            engine,
            bucket_name,
        )
    finally:
        if minio_client.bucket_exists(bucket_name):
            for item in minio_client.list_objects(bucket_name, recursive=True):
                if item.object_name is not None:
                    minio_client.remove_object(bucket_name, item.object_name)
            minio_client.remove_bucket(bucket_name)
        engine.dispose()


@pytest.mark.parametrize("size", [3, 7])
def test_factory_rejects_stream_length_mismatch(
    size: int,
    integration_factory: tuple[DocumentManagementSDKFactory, Minio, Engine, str],
) -> None:
    factory, client, _, bucket = integration_factory
    sdk = factory.create()
    request = _mismatched_stream_request(size)

    with pytest.raises(dms.ValidationError, match="Stream size mismatch"):
        sdk.upload_document_stream(request, partition=DEFAULT_PARTITION)

    assert request.stream.closed is False
    assert not sdk.list_documents(partition=DEFAULT_PARTITION).items
    assert not list(client.list_objects(bucket, recursive=True))


def test_concurrent_duplicate_keeps_the_committed_document_body(
    integration_factory: tuple[DocumentManagementSDKFactory, Minio, Engine, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory, client, _, bucket = integration_factory
    sdk = factory.create()
    document_id = "concurrent-document"
    uploads_ready = Barrier(2, timeout=10)
    put_object = client.put_object

    def put_together(*args, **kwargs):
        uploads_ready.wait()
        return put_object(*args, **kwargs)

    monkeypatch.setattr(client, "put_object", put_together)
    payloads = [b"first upload", b"second upload"]
    committed = []
    duplicates = 0
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(
                sdk.upload_document,
                _upload_request(document_id, payload),
                partition=DEFAULT_PARTITION,
            )
            for payload in payloads
        ]
        for payload, future in zip(payloads, futures, strict=True):
            try:
                assert future.result(timeout=15).created
            except dms.DuplicateDocumentError:
                duplicates += 1
            else:
                committed.append(payload)

    assert duplicates == 1
    stored = sdk.get_document_content(document_id, partition=DEFAULT_PARTITION)
    assert committed == [stored.content]
    assert len(list(client.list_objects(bucket, recursive=True))) == 1


def test_factory_distinguishes_pending_conflict_and_persistent_replay(
    integration_factory: tuple[DocumentManagementSDKFactory, Minio, Engine, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory, client, _, bucket = integration_factory
    sdk = factory.create()
    request = _upload_request(
        "idempotent",
        b"persistent",
        idempotency_key="publish",
        idempotency_scope="batch",
    )
    upload_started = Event()
    release_upload = Event()
    put_object = client.put_object

    def hold_upload(*args, **kwargs):
        upload_started.set()
        assert release_upload.wait(10)
        return put_object(*args, **kwargs)

    monkeypatch.setattr(client, "put_object", hold_upload)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(
            sdk.upload_document, request, partition=DEFAULT_PARTITION
        )
        try:
            assert upload_started.wait(10)
            operation = sdk.get_upload_operation(
                scope="batch", idempotency_key="publish", partition=DEFAULT_PARTITION
            )
            assert operation.to_dict()["state"] == "pending"
            with pytest.raises(dms.IdempotencyInProgressError):
                sdk.upload_document(request, partition=DEFAULT_PARTITION)
            with pytest.raises(dms.IdempotencyConflictError):
                sdk.upload_document(
                    replace(request, content=b"different"), partition=DEFAULT_PARTITION
                )
        finally:
            release_upload.set()
        created = pending.result(timeout=15)

    replayed = factory.create().upload_document(request, partition=DEFAULT_PARTITION)
    assert created.created and not replayed.created
    assert created.document_id == replayed.document_id
    assert len(list(client.list_objects(bucket, recursive=True))) == 1


def test_factory_round_trips_document_through_postgres_and_minio(
    integration_factory: tuple[DocumentManagementSDKFactory, Minio, Engine, str],
) -> None:
    factory, _, _, _ = integration_factory
    sdk = factory.create()
    document_id = f"factory-sync-{uuid4().hex}"
    content = b"factory integration payload"

    try:
        uploaded = sdk.upload_document(
            dms.UploadDocumentRequest(
                document_id=document_id,
                content=content,
                filename="factory.txt",
                content_type="text/plain",
                metadata={"test": "factory-integration"},
            ),
            partition=DEFAULT_PARTITION,
        )

        metadata = sdk.get_document_metadata(document_id, partition=DEFAULT_PARTITION)
        downloaded = sdk.get_document_content(document_id, partition=DEFAULT_PARTITION)
        listed_ids = {
            item.document_id
            for item in sdk.list_documents(limit=100, partition=DEFAULT_PARTITION).items
        }

        assert uploaded.document_id == document_id
        assert metadata.document_id == document_id
        assert metadata.original_filename == "factory.txt"
        assert metadata.extra_metadata == {"test": "factory-integration"}
        assert downloaded.content == content
        assert document_id in listed_ids
    finally:
        with suppress(dms.DocumentNotFoundError):
            sdk.hard_delete_document(document_id, partition=DEFAULT_PARTITION)


def test_factory_round_trips_korean_document_title_through_postgres_and_minio(
    integration_factory: tuple[DocumentManagementSDKFactory, Minio, Engine, str],
) -> None:
    factory, minio_client, _, bucket_name = integration_factory
    sdk = factory.create()
    document_id = f"factory-korean-{uuid4().hex}"
    filename = "2026년 사업계획서 최종본.pdf"
    content = "한글 문서 본문입니다.".encode()

    try:
        uploaded = sdk.upload_document(
            dms.UploadDocumentRequest(
                document_id=document_id,
                content=content,
                filename=filename,
                content_type="application/pdf",
            ),
            partition=DEFAULT_PARTITION,
        )
        metadata = sdk.get_document_metadata(document_id, partition=DEFAULT_PARTITION)
        downloaded = sdk.get_document_content(document_id, partition=DEFAULT_PARTITION)
        internal = sdk.get_internal_document_metadata(
            document_id, partition=DEFAULT_PARTITION
        )
        object_stat = minio_client.stat_object(bucket_name, internal.storage_key)

        assert uploaded.document_id == document_id
        assert metadata.original_filename == filename
        assert downloaded.filename == filename
        assert downloaded.content == content
        assert internal.storage_key.startswith(
            f"{partition_storage_prefix(DEFAULT_PARTITION)}{document_id}/"
        )
        assert internal.storage_key.endswith(f"/{filename}")
        assert not any("filename" in key.lower() for key in object_stat.metadata)
    finally:
        with suppress(dms.DocumentNotFoundError):
            sdk.hard_delete_document(document_id, partition=DEFAULT_PARTITION)


def test_sqlite_factory_round_trips_document_through_sqlite_and_minio(
    sqlite_factory: tuple[DocumentManagementSDKFactory, Minio, Engine, str],
) -> None:
    factory, _, _, _ = sqlite_factory
    sdk = factory.create()
    document_id = f"factory-sqlite-{uuid4().hex}"
    content = b"sqlite factory integration payload"

    try:
        uploaded = sdk.upload_document(
            dms.UploadDocumentRequest(
                document_id=document_id,
                content=content,
                filename="factory-sqlite.txt",
                content_type="text/plain",
            ),
            partition=DEFAULT_PARTITION,
        )
        metadata = sdk.get_document_metadata(document_id, partition=DEFAULT_PARTITION)
        downloaded = sdk.get_document_content(document_id, partition=DEFAULT_PARTITION)

        assert type(sdk._metadata_store).__name__ == "SqliteMetadataStore"
        assert uploaded.document_id == document_id
        assert metadata.document_id == document_id
        assert downloaded.content == content
    finally:
        with suppress(dms.DocumentNotFoundError):
            sdk.hard_delete_document(document_id, partition=DEFAULT_PARTITION)


def test_factory_isolates_personal_and_group_partitions_across_postgres_and_minio(
    integration_factory: tuple[DocumentManagementSDKFactory, Minio, Engine, str],
) -> None:
    factory, _, _, _ = integration_factory
    sdk = factory.create()
    suffix = uuid4().hex
    personal_id = f"personal-{suffix}"
    group_id = f"group-{suffix}"
    shared_scope = f"shared-scope-{suffix}"
    personal_partition = dms.DocumentPartition.personal(personal_id)
    group_partition = dms.DocumentPartition.group(group_id)

    try:
        personal_first = sdk.upload_document(
            _upload_request(f"{suffix}-personal-1", b"personal document one"),
            partition=personal_partition,
        )
        personal_second = sdk.upload_document(
            _upload_request(f"{suffix}-personal-2", b"personal document two"),
            partition=personal_partition,
        )
        group_first = sdk.upload_document(
            _upload_request(f"{suffix}-group-1", b"group document one"),
            partition=group_partition,
        )
        group_second = sdk.upload_document(
            _upload_request(f"{suffix}-group-2", b"group document two"),
            partition=group_partition,
        )

        personal_idempotent = sdk.upload_document(
            _upload_request(
                None,
                b"personal idempotent document",
                idempotency_key="shared-key",
                idempotency_scope=shared_scope,
            ),
            partition=personal_partition,
        )
        personal_replay = sdk.upload_document(
            _upload_request(
                None,
                b"personal idempotent document",
                idempotency_key="shared-key",
                idempotency_scope=shared_scope,
            ),
            partition=personal_partition,
        )
        group_idempotent = sdk.upload_document(
            _upload_request(
                None,
                b"group idempotent document",
                idempotency_key="shared-key",
                idempotency_scope=shared_scope,
            ),
            partition=group_partition,
        )

        assert personal_replay.created is False
        assert personal_replay.document_id == personal_idempotent.document_id
        assert group_idempotent.document_id != personal_idempotent.document_id
        assert personal_first.metadata.partition == personal_partition
        assert group_first.metadata.partition == group_partition

        personal_document_ids = {
            personal_first.document_id,
            personal_second.document_id,
            personal_idempotent.document_id,
        }
        group_document_ids = {
            group_first.document_id,
            group_second.document_id,
            group_idempotent.document_id,
        }
        personal_page = sdk.list_documents(limit=2, partition=personal_partition)
        personal_next_page = sdk.list_documents(
            cursor=personal_page.next_cursor,
            limit=2,
            partition=personal_partition,
        )
        group_page = sdk.list_documents(limit=10, partition=group_partition)

        assert personal_page.has_more is True
        assert personal_page.next_cursor is not None
        assert personal_next_page.has_more is False
        assert {
            item.document_id for item in personal_page.items + personal_next_page.items
        } == personal_document_ids
        assert all(item.partition == personal_partition for item in personal_page.items)
        assert all(
            item.partition == personal_partition for item in personal_next_page.items
        )
        assert {item.document_id for item in group_page.items} == group_document_ids
        assert all(item.partition == group_partition for item in group_page.items)

        with pytest.raises(dms.ValidationError):
            sdk.list_documents(
                cursor=personal_page.next_cursor,
                limit=2,
                partition=group_partition,
            )
        with pytest.raises(dms.DocumentNotFoundError):
            sdk.get_document_metadata(
                personal_first.document_id,
                partition=group_partition,
            )
        with pytest.raises(dms.DocumentNotFoundError):
            sdk.get_document_content(
                personal_first.document_id,
                partition=group_partition,
            )
        with pytest.raises(dms.DocumentNotFoundError):
            sdk.delete_document(
                personal_first.document_id,
                partition=group_partition,
            )

        personal_operation = sdk.get_upload_operation(
            scope=shared_scope,
            idempotency_key="shared-key",
            partition=personal_partition,
        )
        group_operation = sdk.get_upload_operation(
            scope=shared_scope,
            idempotency_key="shared-key",
            partition=group_partition,
        )
        assert personal_operation.document_id == personal_idempotent.document_id
        assert group_operation.document_id == group_idempotent.document_id

        reset = sdk.clear_partition_data(partition=personal_partition)

        assert reset.metadata_deleted == 3
        assert reset.objects_deleted == 3
        assert reset.upload_operations_deleted == 1
        assert sdk.list_documents(partition=personal_partition).items == []
        assert {
            item.document_id
            for item in sdk.list_documents(limit=10, partition=group_partition).items
        } == group_document_ids
        assert (
            sdk.get_document_content(
                group_first.document_id,
                partition=group_partition,
            ).content
            == b"group document one"
        )
        assert (
            sdk.get_upload_operation(
                scope=shared_scope,
                idempotency_key="shared-key",
                partition=group_partition,
            ).document_id
            == group_idempotent.document_id
        )
        with pytest.raises(dms.UploadOperationNotFoundError):
            sdk.get_upload_operation(
                scope=shared_scope,
                idempotency_key="shared-key",
                partition=personal_partition,
            )
    finally:
        for partition in (personal_partition, group_partition):
            with suppress(Exception):
                sdk.clear_partition_data(partition=partition)


def _async_postgres_dsn() -> str:
    return "postgresql+asyncpg://docmesh:postgres@postgres:5432/dms"


async def _clear_bucket_async(client: Minio, bucket_name: str) -> None:
    if not await asyncio.to_thread(client.bucket_exists, bucket_name):
        return
    items = await asyncio.to_thread(
        lambda: list(client.list_objects(bucket_name, recursive=True))
    )
    for item in items:
        if item.object_name is not None:
            await asyncio.to_thread(client.remove_object, bucket_name, item.object_name)
    await asyncio.to_thread(client.remove_bucket, bucket_name)


@pytest_asyncio.fixture()
async def async_integration_factory() -> AsyncIterator[
    tuple[AsyncDocumentManagementSDKFactory, Minio, AsyncEngine, str]
]:
    schema_name = f"dms_it_{uuid4().hex}"
    admin_engine = create_async_engine(_async_postgres_dsn(), pool_pre_ping=True)
    minio_client = Minio(
        endpoint="minio:9000",
        access_key="minioadmin",
        secret_key="minioadmin123",
        secure=False,
    )
    bucket_name = _integration_bucket_name()

    try:
        async with admin_engine.connect():
            pass
        await asyncio.to_thread(minio_client.bucket_exists, bucket_name)
        async with admin_engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema_name}"'))
    except Exception as exc:  # noqa: BLE001 - skip when external services are unavailable
        await admin_engine.dispose()
        pytest.skip(
            "PostgreSQL and MinIO integration services are unavailable: "
            f"{type(exc).__name__}"
        )

    engine = create_async_engine(
        _async_postgres_dsn(),
        connect_args={"server_settings": {"search_path": schema_name}},
        pool_pre_ping=True,
    )
    try:
        yield (
            AsyncDocumentManagementSDKFactory(
                engine=engine,
                minio_client=minio_client,
                bucket_name=bucket_name,
            ),
            minio_client,
            engine,
            bucket_name,
        )
    finally:
        await _clear_bucket_async(minio_client, bucket_name)
        await engine.dispose()
        async with admin_engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema_name}" CASCADE'))
        await admin_engine.dispose()


@pytest.mark.parametrize("size", [3, 7])
async def test_async_factory_rejects_stream_length_mismatch(
    size: int,
    async_integration_factory: tuple[
        AsyncDocumentManagementSDKFactory, Minio, AsyncEngine, str
    ],
) -> None:
    factory, client, _, bucket = async_integration_factory
    sdk = await factory.create_async()
    stream = AsyncBytesStream(b"abcdef")
    request = dms.AsyncUploadDocumentStreamRequest(
        stream=stream, size=size, filename="length.txt", content_type="text/plain"
    )

    with pytest.raises(dms.ValidationError, match="Stream size mismatch"):
        await sdk.upload_document_stream(request, partition=DEFAULT_PARTITION)

    assert stream.closed is False
    assert not (await sdk.list_documents(partition=DEFAULT_PARTITION)).items
    assert not await asyncio.to_thread(
        lambda: list(client.list_objects(bucket, recursive=True))
    )


@pytest.mark.asyncio
async def test_async_factory_round_trips_document_through_postgres_and_minio(
    async_integration_factory: tuple[
        AsyncDocumentManagementSDKFactory,
        Minio,
        AsyncEngine,
        str,
    ],
) -> None:
    factory, _, _, _ = async_integration_factory
    sdk = await factory.create_async()
    document_id = f"factory-async-{uuid4().hex}"
    content = b"async factory integration payload"

    try:
        source = AsyncBytesStream(content)
        uploaded = await sdk.upload_document_stream(
            dms.AsyncUploadDocumentStreamRequest(
                document_id=document_id,
                stream=source,
                size=len(content),
                filename="factory-async.txt",
                content_type="text/plain",
                metadata={"test": "async-factory-integration"},
            ),
            partition=DEFAULT_PARTITION,
        )
        metadata = await sdk.get_document_metadata(
            document_id, partition=DEFAULT_PARTITION
        )
        downloaded = await sdk.get_document_content(
            document_id, partition=DEFAULT_PARTITION
        )
        page = await sdk.list_documents(limit=100, partition=DEFAULT_PARTITION)
        stream = await sdk.get_document_content_stream(
            document_id, chunk_size=5, partition=DEFAULT_PARTITION
        )
        chunks = [chunk async for chunk in stream.aiter_chunks_closing()]

        assert uploaded.document_id == document_id
        assert metadata.document_id == document_id
        assert metadata.extra_metadata == {"test": "async-factory-integration"}
        assert not source.closed
        assert downloaded.content == content
        assert b"".join(chunks) == content
        assert document_id in {item.document_id for item in page.items}
    finally:
        with suppress(dms.DocumentNotFoundError):
            await sdk.hard_delete_document(document_id, partition=DEFAULT_PARTITION)


async def test_async_sqlite_and_minio_use_host_owned_resources(
    sqlite_factory: tuple[DocumentManagementSDKFactory, Minio, Engine, str],
) -> None:
    _, client, _, bucket = sqlite_factory
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        sdk = await AsyncDocumentManagementSDKFactory(
            engine=engine, minio_client=client, bucket_name=bucket
        ).create()
        uploaded = await sdk.upload_document(
            _upload_request(None, b"SQLite async body"), partition=DEFAULT_PARTITION
        )
        assert uploaded.document_id == "1"
        async with await sdk.get_document_content_stream(
            uploaded.document_id, partition=DEFAULT_PARTITION
        ) as stream:
            assert b"".join([part async for part in stream]) == b"SQLite async body"
        assert (await sdk.initialize_for_data_load()).total_deleted == 2
        assert await asyncio.to_thread(client.bucket_exists, bucket)
        async with engine.connect() as connection:
            assert await connection.scalar(text("SELECT 1")) == 1
    finally:
        await engine.dispose()


async def test_async_delete_cancellation_finishes_on_postgres_and_minio(
    async_integration_factory: tuple[
        AsyncDocumentManagementSDKFactory, Minio, AsyncEngine, str
    ],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory, _, _, _ = async_integration_factory
    sdk = await factory.create_async()
    uploaded = await sdk.upload_document(
        _upload_request("cancelled-delete", b"actual MinIO content"),
        partition=DEFAULT_PARTITION,
    )
    entered = asyncio.Event()
    release = asyncio.Event()
    commit = sdk._metadata_store.compare_and_update

    async def pause_mark_deleted(expected, replacement):
        entered.set()
        await release.wait()
        return await commit(expected, replacement)

    monkeypatch.setattr(sdk._metadata_store, "compare_and_update", pause_mark_deleted)
    task = asyncio.create_task(
        sdk.soft_delete_document(uploaded.document_id, partition=DEFAULT_PARTITION)
    )
    try:
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)

    inspection = await sdk.inspect_document(
        uploaded.document_id, partition=DEFAULT_PARTITION
    )
    assert inspection.status is dms.DocumentStatus.DELETED
    assert inspection.object_exists is True
    assert inspection.consistent
    assert (
        await sdk.restore_document(uploaded.document_id, partition=DEFAULT_PARTITION)
    ).status is dms.DocumentStatus.AVAILABLE


async def test_async_factory_persists_and_isolates_upload_claims(
    async_integration_factory: tuple[
        AsyncDocumentManagementSDKFactory, Minio, AsyncEngine, str
    ],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory, _, _, _ = async_integration_factory
    sdk = await factory.create_async()
    group = dms.DocumentPartition.group(DEFAULT_PARTITION.partition_id)
    request = _upload_request(
        "pending",
        b"personal payload",
        idempotency_key="publish",
        idempotency_scope="batch",
    )
    started = asyncio.Event()
    release = asyncio.Event()
    original_put = sdk._object_store.put_object

    async def hold_personal_upload(object_request):
        if object_request.document_id == request.document_id:
            started.set()
            await release.wait()
        return await original_put(object_request)

    monkeypatch.setattr(sdk._object_store, "put_object", hold_personal_upload)
    pending = asyncio.create_task(
        sdk.upload_document(request, partition=DEFAULT_PARTITION)
    )
    try:
        await asyncio.wait_for(started.wait(), 5)
        state = await sdk.get_upload_operation(
            scope="batch", idempotency_key="publish", partition=DEFAULT_PARTITION
        )
        assert state.to_dict()["state"] == "pending"
        with pytest.raises(dms.IdempotencyInProgressError):
            await sdk.upload_document(request, partition=DEFAULT_PARTITION)
        with pytest.raises(dms.IdempotencyConflictError):
            await sdk.upload_document(
                replace(request, content=b"conflict"), partition=DEFAULT_PARTITION
            )

        group_request = replace(request, document_id="group-upload", content=b"group")
        group_result = await sdk.upload_document(group_request, partition=group)
        assert group_result.created
    finally:
        release.set()
    assert (await asyncio.wait_for(pending, 5)).created

    recreated = await factory.create_async()
    replayed = await recreated.upload_document(request, partition=DEFAULT_PARTITION)
    assert not replayed.created and replayed.document_id == "pending"
    assert not (await recreated.upload_document(group_request, partition=group)).created


@pytest.mark.asyncio
async def test_async_factory_isolates_personal_and_group_partitions_across_postgres_and_minio(
    async_integration_factory: tuple[
        AsyncDocumentManagementSDKFactory,
        Minio,
        AsyncEngine,
        str,
    ],
) -> None:
    factory, _, _, _ = async_integration_factory
    sdk = await factory.create_async()
    suffix = uuid4().hex
    personal_partition = dms.DocumentPartition.personal(suffix)
    group_partition = dms.DocumentPartition.group(suffix)

    try:
        personal_result = await sdk.upload_document(
            _upload_request(f"{suffix}-async-personal", b"async personal document"),
            partition=personal_partition,
        )
        group_result = await sdk.upload_document(
            _upload_request(f"{suffix}-async-group", b"async group document"),
            partition=group_partition,
        )

        assert [
            item.document_id
            async for item in sdk.iter_documents(partition=personal_partition)
        ] == [personal_result.document_id]
        assert [
            item.document_id
            async for item in sdk.iter_documents(partition=group_partition)
        ] == [group_result.document_id]
        assert (
            await sdk.get_document_metadata(
                personal_result.document_id,
                partition=personal_partition,
            )
        ).partition == personal_partition

        with pytest.raises(dms.DocumentNotFoundError):
            await sdk.get_document_content(
                personal_result.document_id,
                partition=group_partition,
            )

        stream = await sdk.get_document_content_async_stream(
            personal_result.document_id,
            chunk_size=5,
            partition=personal_partition,
        )
        try:
            chunks = [chunk async for chunk in stream.aiter_chunks_closing()]
        finally:
            await stream.aclose()
        assert b"".join(chunks) == b"async personal document"

        reset = await sdk.clear_partition_data(partition=personal_partition)

        assert reset.metadata_deleted == 1
        assert reset.objects_deleted == 1
        assert reset.upload_operations_deleted == 0
        assert [
            item.document_id
            async for item in sdk.iter_documents(partition=personal_partition)
        ] == []
        assert [
            item.document_id
            async for item in sdk.iter_documents(partition=group_partition)
        ] == [group_result.document_id]
        assert (
            await sdk.get_document_content(
                group_result.document_id,
                partition=group_partition,
            )
        ).content == b"async group document"
    finally:
        for partition in (personal_partition, group_partition):
            with suppress(Exception):
                await sdk.clear_partition_data(partition=partition)


async def test_async_persistent_document_lifecycle_on_postgres_and_minio(
    async_integration_factory: tuple[
        AsyncDocumentManagementSDKFactory, Minio, AsyncEngine, str
    ],
) -> None:
    factory, client, _, bucket = async_integration_factory
    sdk = await factory.create()
    personal = dms.DocumentPartition.personal("version-team")
    group = dms.DocumentPartition.group("version-team")
    await sdk.upload_document(
        replace(
            _upload_request("versioned", b"original binary\x00"),
            metadata={"state": "draft"},
            idempotency_scope="reports",
            idempotency_key="v1",
        ),
        partition=personal,
    )
    await sdk.upload_document(
        _upload_request("group-record", b"group"), partition=group
    )
    await sdk.update_document_extra_metadata(
        "versioned", metadata={"author": "Kim"}, partition=personal
    )
    two = await sdk.upload_document_version(
        "versioned",
        content=b"revised binary\x00",
        filename="Quarterly Report.txt",
        metadata={"state": "review"},
        partition=personal,
    )
    assert two.number == 2
    matches = await sdk.search_documents(
        filename="REPORT", metadata={"state": "review"}, partition=personal
    )
    assert [item.document_id for item in matches] == ["versioned"]
    assert not (await sdk.search_documents(filename="REPORT", partition=group)).items
    preserved = await sdk.get_document_version("versioned", 1, partition=personal)
    assert preserved.metadata.extra_metadata == {"state": "draft", "author": "Kim"}

    await sdk.soft_delete_document("versioned", partition=personal)
    assert not (await sdk.list_documents(partition=personal)).items
    assert (await sdk.list_trash(partition=personal)).items[
        0
    ].document_id == "versioned"
    assert (await sdk.inspect_document("versioned", partition=personal)).consistent
    recreated = await factory.create()
    await recreated.restore_document("versioned", partition=personal)
    three = await recreated.restore_document_version("versioned", 1, partition=personal)
    assert three.number == 3
    async with await recreated.get_document_version_content_stream(
        "versioned", 2, partition=personal, chunk_size=3
    ) as stream:
        assert b"".join([chunk async for chunk in stream]) == b"revised binary\x00"
    assert (
        await recreated.get_document_content("versioned", partition=personal)
    ).content == b"original binary\x00"
    reset = await recreated.clear_partition_data(partition=personal)
    assert (
        reset.metadata_deleted,
        reset.objects_deleted,
        reset.upload_operations_deleted,
    ) == (3, 2, 1)
    assert (
        await recreated.get_document_content("group-record", partition=group)
    ).content == b"group"
    stored_objects = await asyncio.to_thread(
        lambda: list(client.list_objects(bucket, recursive=True))
    )
    assert len(stored_objects) == 1
    assert stored_objects[0].object_name.startswith(partition_storage_prefix(group))


async def test_async_recovers_upload_and_reuses_committed_body_key_on_real_stores(
    async_integration_factory: tuple[
        AsyncDocumentManagementSDKFactory, Minio, AsyncEngine, str
    ],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory, client, _, bucket = async_integration_factory
    sdk = await factory.create()
    request = replace(
        _upload_request("recover-commit", b"body to recover"),
        idempotency_scope="live",
        idempotency_key="recover",
        metadata={"test": "recovery"},
    )
    options = {
        "partition": DEFAULT_PARTITION,
        "scope": "live",
        "idempotency_key": "recover",
    }

    async def fail_acknowledgment(operation, *, state):
        raise OSError("confirmation interrupted after both stores committed")

    with monkeypatch.context() as patch:
        patch.setattr(sdk._operation_store, "transition", fail_acknowledgment)
        with pytest.raises(dms.MetadataStoreError):
            await sdk.upload_document(request, partition=DEFAULT_PARTITION)
    recreated = await factory.create()
    preview = await recreated.reconcile_upload_operation(**options)
    assert preview.operation.state.value == "pending"
    assert preview.target_state.value == "succeeded"
    assert preview.object_exists and preview.metadata_exists
    assert (
        await recreated.reconcile_upload_operation(**options, dry_run=False)
    ).applied
    metadata = await recreated.get_internal_document_metadata(
        "recover-commit", partition=DEFAULT_PARTITION
    )
    await asyncio.to_thread(client.remove_object, bucket, metadata.storage_key)
    repaired_operation = await recreated.reconcile_upload_operation(
        **options, dry_run=False
    )
    assert repaired_operation.operation.state.value == "failed"
    replay = await recreated.upload_document(request, partition=DEFAULT_PARTITION)
    assert not replay.created and replay.document_id == "recover-commit"
    assert (
        await recreated.get_document_content(
            "recover-commit", partition=DEFAULT_PARTITION
        )
    ).content == request.content
    assert (
        await recreated.get_internal_document_metadata(
            "recover-commit", partition=DEFAULT_PARTITION
        )
    ).storage_key == metadata.storage_key
    assert (await recreated.get_upload_operation(**options)).state.value == "succeeded"
