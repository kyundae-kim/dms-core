from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from contextvars import copy_context
from functools import partial
from io import BytesIO
from pathlib import Path
from typing import Any, BinaryIO

from minio import Minio
from minio.error import S3Error

from dms._async import complete_on_cancel
from dms.domain.interfaces import (
    AsyncBinaryReader,
    AsyncPutObjectStreamRequest,
    AsyncStoredObjectStream,
    PutObjectRequest,
    PutObjectStreamRequest,
    StoredObject,
    StoredObjectStream,
)
from dms.domain.models import DocumentPartition
from dms.sdk.contracts import partition_storage_prefix

# A MinIO upload can wait for asynchronous input that uses the default executor.
_UPLOAD_EXECUTOR = ThreadPoolExecutor(thread_name_prefix="dms-minio-upload")


class MinioObjectStore:
    def __init__(self, *, client: Any, bucket_name: str) -> None:
        self._client = client
        self._bucket_name = bucket_name
        self._ensure_bucket()

    def _ensure_bucket(self) -> None:
        if self._client.bucket_exists(self._bucket_name):
            return
        try:
            self._client.make_bucket(self._bucket_name)
        except S3Error as exc:
            # Another SDK assembly may create the bucket between the existence
            # check and creation. Only ignore the idempotent same-owner race.
            if exc.code != "BucketAlreadyOwnedByYou":
                raise

    def put_object(self, request: PutObjectRequest) -> str:
        return self.put_object_stream(
            PutObjectStreamRequest(
                document_id=request.document_id,
                storage_key=request.storage_key,
                stream=BytesIO(request.content),
                size=len(request.content),
                chunk_size=65536,
                content_type=request.content_type,
                filename=request.filename,
                checksum=request.checksum,
                metadata=request.metadata,
            )
        )

    def put_object_stream(self, request: PutObjectStreamRequest) -> str:
        metadata = {
            "document_id": request.document_id,
        }
        if request.checksum is not None:
            metadata["checksum"] = request.checksum

        self._client.put_object(
            self._bucket_name,
            request.storage_key,
            request.stream,
            request.size,
            content_type=request.content_type,
            metadata=metadata,
        )
        return request.storage_key

    def get_object(self, document_id: str, storage_key: str) -> StoredObject:
        return _download_object(
            self._client, self._bucket_name, document_id, storage_key
        )

    def get_object_stream(
        self, document_id: str, storage_key: str
    ) -> StoredObjectStream:
        return _open_object_stream(
            self._client, self._bucket_name, document_id, storage_key
        )

    def delete_object(self, document_id: str, storage_key: str) -> None:
        self._client.remove_object(self._bucket_name, storage_key)

    def clear_all(self) -> int:
        """Remove every object stored by DMS while leaving other bucket data intact."""
        return self._clear_prefix("documents/")

    def clear_partition(self, *, partition: DocumentPartition) -> int:
        return self._clear_prefix(partition_storage_prefix(partition))

    def _clear_prefix(self, prefix: str) -> int:
        removed = 0
        object_names = _list_object_names(self._client, self._bucket_name, prefix)
        failures: list[Exception] = []
        for object_name in object_names:
            try:
                self._client.remove_object(self._bucket_name, object_name)
            except Exception as exc:  # noqa: BLE001 - continue best-effort cleanup
                failures.append(exc)
            else:
                removed += 1
        if failures:
            error = RuntimeError(
                f"Failed to remove {len(failures)} DMS object(s) during data reset"
            )
            error.dms_deleted_count = removed  # type: ignore[attr-defined]
            error.errors = tuple(failures)  # type: ignore[attr-defined]
            raise error from failures[0]
        return removed

    def object_exists(self, document_id: str, storage_key: str) -> bool:
        try:
            self._client.stat_object(self._bucket_name, storage_key)
        except Exception as exc:
            if getattr(exc, "code", None) in {
                "NoSuchBucket",
                "NoSuchKey",
                "NoSuchObject",
                "ResourceNotFound",
            }:
                return False
            raise
        return True


class AsyncMinioObjectStore:
    """Async adapter for a synchronous ``minio.Minio`` client."""

    def __init__(
        self,
        *,
        client: Minio,
        bucket_name: str,
    ) -> None:
        self._client = client
        self._bucket_name = bucket_name
        self._initialized = False
        self._initialize_lock = asyncio.Lock()

    async def _call_client(
        self,
        method_name: str,
        *args: object,
        **kwargs: object,
    ) -> object:
        callback = getattr(self._client, method_name)
        return await complete_on_cancel(asyncio.to_thread(callback, *args, **kwargs))

    async def initialize(self) -> None:
        if self._initialized:
            return
        async with self._initialize_lock:
            if self._initialized:
                return
            bucket_exists = await self._call_client(
                "bucket_exists",
                self._bucket_name,
            )
            if not bucket_exists:
                try:
                    await self._call_client("make_bucket", self._bucket_name)
                except Exception as exc:
                    if getattr(exc, "code", None) != "BucketAlreadyOwnedByYou":
                        raise
            self._initialized = True

    async def put_object(self, request: PutObjectRequest) -> str:
        return await self._put(
            request, BytesIO(request.content), size=len(request.content)
        )

    async def put_object_stream(self, request: AsyncPutObjectStreamRequest) -> str:
        return await self._put(
            request,
            _MinioUploadReader(request.stream, asyncio.get_running_loop()),
            size=request.size,
        )

    async def _put(
        self,
        request: PutObjectRequest | AsyncPutObjectStreamRequest,
        source: BinaryIO | _MinioUploadReader,
        *,
        size: int,
    ) -> str:
        metadata = {"document_id": request.document_id}
        if request.checksum is not None:
            metadata["checksum"] = request.checksum
        upload = partial(
            self._client.put_object,
            self._bucket_name,
            request.storage_key,
            source,
            size,
            content_type=request.content_type,
            metadata=metadata,
        )
        future = asyncio.get_running_loop().run_in_executor(
            _UPLOAD_EXECUTOR, copy_context().run, upload
        )
        await complete_on_cancel(future)
        return request.storage_key

    async def get_object(self, document_id: str, storage_key: str) -> StoredObject:
        return await complete_on_cancel(
            asyncio.to_thread(
                _download_object,
                self._client,
                self._bucket_name,
                document_id,
                storage_key,
            )
        )

    async def get_object_stream(
        self,
        document_id: str,
        storage_key: str,
    ) -> AsyncStoredObjectStream:
        async def close_stream(stored: StoredObjectStream) -> None:
            await asyncio.to_thread(_close_response, stored.stream)

        stored = await complete_on_cancel(
            asyncio.to_thread(
                _open_object_stream,
                self._client,
                self._bucket_name,
                document_id,
                storage_key,
            ),
            discard=close_stream,
        )

        async def close_response() -> None:
            await close_stream(stored)

        return AsyncStoredObjectStream(
            document_id=document_id,
            storage_key=storage_key,
            stream=_AsyncSyncResponseStream(stored.stream),
            content_type=stored.content_type,
            filename=stored.filename,
            size=stored.size,
            close_callback=close_response,
            checksum=stored.checksum,
        )

    async def delete_object(self, document_id: str, storage_key: str) -> None:
        await self._call_client(
            "remove_object",
            self._bucket_name,
            storage_key,
        )

    async def clear_all(self) -> int:
        return await self._clear_prefix("documents/")

    async def clear_partition(self, *, partition: DocumentPartition) -> int:
        return await self._clear_prefix(partition_storage_prefix(partition))

    async def _clear_prefix(self, prefix: str) -> int:
        object_names = await complete_on_cancel(
            asyncio.to_thread(
                _list_object_names, self._client, self._bucket_name, prefix
            )
        )
        removed = 0
        failures: list[Exception] = []
        for object_name in object_names:
            try:
                await self._call_client(
                    "remove_object",
                    self._bucket_name,
                    object_name,
                )
            except Exception as exc:  # noqa: BLE001 - continue best-effort cleanup
                failures.append(exc)
            else:
                removed += 1
        if failures:
            error = RuntimeError(
                f"Failed to remove {len(failures)} DMS object(s) during data reset"
            )
            error.dms_deleted_count = removed  # type: ignore[attr-defined]
            error.errors = tuple(failures)  # type: ignore[attr-defined]
            raise error from failures[0]
        return removed

    async def object_exists(self, document_id: str, storage_key: str) -> bool:
        try:
            await self._call_client(
                "stat_object",
                self._bucket_name,
                storage_key,
            )
        except Exception as exc:
            if getattr(exc, "code", None) in {
                "NoSuchBucket",
                "NoSuchKey",
                "NoSuchObject",
                "ResourceNotFound",
            }:
                return False
            raise
        return True


def _list_object_names(client: Minio, bucket_name: str, prefix: str) -> list[str]:
    objects = client.list_objects(bucket_name, prefix=prefix, recursive=True)
    try:
        return [item.object_name for item in objects]
    finally:
        close = getattr(objects, "close", None)
        if close is not None:
            close()


def _download_object(
    client: Minio, bucket_name: str, document_id: str, storage_key: str
) -> StoredObject:
    stat = client.stat_object(bucket_name, storage_key)
    response = client.get_object(bucket_name, storage_key)
    try:
        content = getattr(response, "data", None)
        if not isinstance(content, bytes):
            read = getattr(response, "read", None)
            if read is None:
                read = getattr(getattr(response, "content", None), "read", None)
            if read is None:
                raise TypeError("object response does not provide read()")
            content = read()
            if not isinstance(content, bytes):
                raise TypeError("object response read() must return bytes")
        filename, checksum, content_type = _object_attributes(
            stat, response, storage_key
        )
    finally:
        _close_response(response)
    return StoredObject(
        document_id=document_id,
        storage_key=storage_key,
        content=content,
        content_type=content_type,
        filename=filename,
        size=getattr(stat, "size", len(content)),
        checksum=checksum,
    )


def _open_object_stream(
    client: Minio, bucket_name: str, document_id: str, storage_key: str
) -> StoredObjectStream:
    stat = client.stat_object(bucket_name, storage_key)
    response = client.get_object(bucket_name, storage_key)
    try:
        filename, checksum, content_type = _object_attributes(
            stat, response, storage_key
        )
        size = getattr(stat, "size", None)
        if size is None:
            size = getattr(response, "content_length", None)
        if size is None:
            size = getattr(response, "length", None)
        if size is None:
            raise ValueError(
                f"Object size is unavailable for stream download: {storage_key}"
            )
    except BaseException:
        with suppress(Exception):
            _close_response(response)
        raise
    return StoredObjectStream(
        document_id=document_id,
        storage_key=storage_key,
        stream=response,
        content_type=content_type,
        filename=filename,
        size=size,
        checksum=checksum,
    )


def _object_attributes(
    stat: Any, response: Any, storage_key: str
) -> tuple[str, str | None, str]:
    metadata = getattr(stat, "metadata", {}) or {}
    filename = Path(storage_key).name
    checksum = metadata.get("checksum") or metadata.get("X-Amz-Meta-Checksum")
    content_type = getattr(response, "headers", {}).get(
        "Content-Type", "application/octet-stream"
    )
    return filename, checksum, content_type


def _close_response(response: object) -> None:
    try:
        close = getattr(response, "close", None)
        if close is not None:
            close()
    finally:
        release_conn = getattr(response, "release_conn", None)
        if release_conn is not None:
            release_conn()


class _MinioUploadReader:
    """Let a MinIO worker read from the source on its owning event loop."""

    def __init__(
        self, source: AsyncBinaryReader, loop: asyncio.AbstractEventLoop
    ) -> None:
        self._source = source
        self._loop = loop

    def read(self, size: int = -1) -> bytes:
        return asyncio.run_coroutine_threadsafe(
            self._source.read(size), self._loop
        ).result()


class _AsyncSyncResponseStream:
    def __init__(self, response: BinaryIO) -> None:
        self._response = response

    async def read(self, size: int = -1) -> bytes:
        return await complete_on_cancel(asyncio.to_thread(self._response.read, size))
