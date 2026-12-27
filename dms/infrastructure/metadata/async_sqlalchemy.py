from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from dms.domain.interfaces import MetadataConflictError
from dms.domain.models import (
    DocumentMetadata,
    DocumentPartition,
    DocumentStatus,
    DocumentVersionSnapshot,
)
from dms.infrastructure.metadata.sqlalchemy import (
    SqlAlchemyMetadataStore,
    _build_record_types,
)


class AsyncSqlAlchemyMetadataStore(SqlAlchemyMetadataStore):
    """Async SQLAlchemy ORM adapter sharing the sync store's domain mapping."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        table_name: str = "document_metadata",
    ) -> None:
        self._engine = engine
        (
            self._record_type,
            self._id_record_type,
            self._version_record_type,
            self._purge_record_type,
        ) = _build_record_types(table_name)
        self._session_factory = async_sessionmaker(
            bind=self._engine,
            expire_on_commit=False,
        )
        self._initialized = False
        self._initialize_lock: asyncio.Lock | None = None

    async def initialize(self) -> None:
        if self._initialized:
            return
        if self._initialize_lock is None:
            self._initialize_lock = asyncio.Lock()
        async with self._initialize_lock:
            if self._initialized:
                return
            async with self._engine.begin() as connection:
                await connection.run_sync(self._record_type.metadata.create_all)
            self._initialized = True

    async def allocate_document_id(self) -> str:
        async with self._session_factory.begin() as session:
            while True:
                sequence_record = self._id_record_type()
                session.add(sequence_record)
                await session.flush()
                document_id = str(sequence_record.id)
                if await session.get(self._record_type, document_id) is None:
                    return document_id

    async def save_metadata(self, metadata: DocumentMetadata) -> DocumentMetadata:
        try:
            async with self._session_factory.begin() as session:
                session.add(self._from_domain(metadata))
        except IntegrityError as exc:
            raise MetadataConflictError(metadata.document_id) from exc
        return metadata

    async def update_metadata(self, metadata: DocumentMetadata) -> DocumentMetadata:
        async with self._session_factory.begin() as session:
            record = await session.scalar(
                select(self._record_type).where(
                    self._record_type.document_id == metadata.document_id,
                    self._record_type.partition_type == metadata.partition.kind.value,
                    self._record_type.partition_id == metadata.partition.partition_id,
                )
            )
            if record is None:
                raise LookupError(metadata.document_id)
            await session.merge(self._from_domain(metadata))
        return metadata

    async def get_metadata(
        self,
        document_id: str,
        *,
        partition: DocumentPartition,
    ) -> DocumentMetadata:
        async with self._session_factory() as session:
            statement = select(self._record_type).where(
                self._record_type.document_id == document_id,
                self._record_type.partition_type == partition.kind.value,
                self._record_type.partition_id == partition.partition_id,
            )
            record = await session.scalar(statement)
        if record is None:
            raise LookupError(document_id)
        return self._to_domain(record)

    async def list_metadata(
        self,
        *,
        offset: int,
        limit: int,
        partition: DocumentPartition,
        status: DocumentStatus | None = None,
        excluded_statuses: tuple[DocumentStatus, ...] = (),
    ) -> list[DocumentMetadata]:
        statement = (
            self._metadata_statement(
                partition=partition,
                status=status,
                excluded_statuses=excluded_statuses,
            )
            .order_by(
                self._record_type.created_at.desc(),
                self._record_type.document_id.desc(),
            )
            .offset(offset)
            .limit(limit)
        )
        async with self._session_factory() as session:
            records = (await session.scalars(statement)).all()
        return [self._to_domain(record) for record in records]

    async def list_metadata_page(
        self,
        *,
        partition: DocumentPartition,
        after_created_at: datetime | None = None,
        after_document_id: str | None = None,
        limit: int,
        status: DocumentStatus | None = None,
        excluded_statuses: tuple[DocumentStatus, ...] = (),
    ) -> list[DocumentMetadata]:
        statement = self._metadata_statement(
            partition=partition,
            status=status,
            excluded_statuses=excluded_statuses,
        )
        if after_created_at is not None:
            if after_document_id is None:
                raise ValueError("after_document_id is required with after_created_at")
            statement = statement.where(
                or_(
                    self._record_type.created_at < after_created_at,
                    and_(
                        self._record_type.created_at == after_created_at,
                        self._record_type.document_id < after_document_id,
                    ),
                )
            )
        statement = statement.order_by(
            self._record_type.created_at.desc(),
            self._record_type.document_id.desc(),
        ).limit(limit)
        async with self._session_factory() as session:
            records = (await session.scalars(statement)).all()
        return [self._to_domain(record) for record in records]

    async def mark_deleted(
        self,
        document_id: str,
        *,
        partition: DocumentPartition,
    ) -> DocumentMetadata:
        metadata = await self.get_metadata(document_id, partition=partition)
        now = datetime.now(UTC)
        deleted = replace(
            metadata,
            status=DocumentStatus.DELETED,
            deleted_at=now,
            updated_at=now,
        )
        return await self.compare_and_update(metadata, deleted)

    async def compare_and_update(
        self, expected: DocumentMetadata, replacement: DocumentMetadata
    ) -> DocumentMetadata:
        async with self._session_factory.begin() as session:
            await self._write_current(session, expected, replacement)
        return replacement

    async def _write_current(
        self,
        session: AsyncSession,
        expected: DocumentMetadata,
        replacement: DocumentMetadata,
    ) -> None:
        if (expected.document_id, expected.partition) != (
            replacement.document_id,
            replacement.partition,
        ):
            raise ValueError("document identity cannot change")
        updated = await session.execute(
            self._conditional_update(expected).values(
                **self._metadata_values(replacement)
            )
        )
        if not updated.rowcount:
            raise MetadataConflictError(expected.document_id)

    async def append_version(
        self, expected: DocumentMetadata, replacement: DocumentMetadata
    ) -> DocumentVersionSnapshot:
        async with self._session_factory.begin() as session:
            await self._write_current(session, expected, replacement)
            last = await session.scalar(
                select(func.max(self._version_record_type.number)).where(
                    self._version_record_type.document_id == expected.document_id
                )
            )
            previous_number = (last or 0) + 1
            session.add(
                self._version_record_type(
                    number=previous_number, **self._metadata_values(expected)
                )
            )
        return DocumentVersionSnapshot(number=previous_number + 1, metadata=replacement)

    async def list_versions(
        self, document_id: str, *, partition: DocumentPartition
    ) -> list[DocumentVersionSnapshot]:
        statement = self._version_statement(document_id, partition).order_by(
            self._version_record_type.number.desc()
        )
        async with self._session_factory() as session:
            rows = (await session.execute(statement)).all()
        if not rows:
            raise LookupError(document_id)
        current, latest_archive = rows[0]
        return [
            DocumentVersionSnapshot(
                number=latest_archive.number + 1 if latest_archive is not None else 1,
                metadata=self._to_domain(current),
            ),
            *(
                DocumentVersionSnapshot(
                    number=archived.number, metadata=self._to_domain(archived)
                )
                for _, archived in rows
                if archived is not None
            ),
        ]

    async def begin_purge(self, expected: DocumentMetadata) -> DocumentMetadata:
        deleting = replace(
            expected, status=DocumentStatus.DELETING, updated_at=datetime.now(UTC)
        )
        async with self._session_factory.begin() as session:
            await self._write_current(session, expected, deleting)
            if await session.get(self._purge_record_type, expected.document_id) is None:
                session.add(self._purge_record_type(document_id=expected.document_id))
        return deleting

    async def finish_purge(self, expected: DocumentMetadata) -> None:
        versions, purges, documents = self._delete_statements(
            *self._document_filters(expected.document_id, expected.partition)
        )
        async with self._session_factory.begin() as session:
            await self._write_current(session, expected, expected)
            await session.execute(versions)
            await session.execute(purges)
            await session.execute(documents)

    async def has_pending_purge(
        self, document_id: str, *, partition: DocumentPartition
    ) -> bool:
        async with self._session_factory() as session:
            statement = (
                select(self._purge_record_type.document_id)
                .join(
                    self._record_type,
                    self._purge_record_type.document_id
                    == self._record_type.document_id,
                )
                .where(*self._document_filters(document_id, partition))
            )
            return await session.scalar(statement) is not None

    async def hard_delete(
        self,
        document_id: str,
        *,
        partition: DocumentPartition,
    ) -> None:
        async with self._session_factory.begin() as session:
            versions, purges, documents = self._delete_statements(
                *self._document_filters(document_id, partition)
            )
            await session.execute(versions)
            await session.execute(purges)
            if not (await session.execute(documents)).rowcount:
                raise LookupError(document_id)

    async def clear_all(self) -> int:
        return await self._clear_metadata_async()

    async def clear_partition(self, *, partition: DocumentPartition) -> int:
        return await self._clear_metadata_async(*self._partition_filters(partition))

    async def _clear_metadata_async(self, *filters: Any) -> int:
        versions, purges, documents = self._delete_statements(*filters)
        async with self._session_factory.begin() as session:
            archived = (await session.execute(versions)).rowcount
            await session.execute(purges)
            current = (await session.execute(documents)).rowcount
        return archived + current

    async def exists(self, document_id: str) -> bool:
        async with self._session_factory() as session:
            statement = select(self._record_type.document_id).where(
                self._record_type.document_id == document_id
            )
            return await session.scalar(statement) is not None

    def _from_domain(self, metadata: DocumentMetadata) -> Any:
        return super()._from_domain(metadata)
