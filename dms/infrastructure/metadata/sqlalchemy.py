from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    and_,
    delete,
    or_,
    select,
    update,
)
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from dms.domain.interfaces import MetadataConflictError
from dms.domain.models import (
    DocumentMetadata,
    DocumentPartition,
    DocumentStatus,
    PartitionKind,
)


class SqlAlchemyMetadataStore:
    def __init__(
        self, engine: Engine, *, table_name: str = "document_metadata"
    ) -> None:
        self._engine = engine
        (
            self._record_type,
            self._id_record_type,
            self._version_record_type,
            self._purge_record_type,
        ) = _build_record_types(table_name)
        self._session_factory = sessionmaker(bind=self._engine, expire_on_commit=False)
        with self._engine.begin() as connection:
            self._record_type.metadata.create_all(connection)

    def allocate_document_id(self) -> str:
        """Return a document identifier from the database auto-increment sequence."""
        with self._session_factory.begin() as session:
            while True:
                sequence_record = self._id_record_type()
                session.add(sequence_record)
                session.flush()
                document_id = str(sequence_record.id)
                if session.get(self._record_type, document_id) is None:
                    return document_id

    def build_metadata(
        self,
        *,
        document_id: str,
        filename: str,
        content_type: str,
        file_size: int,
        storage_key: str,
        checksum: str | None,
        created_by: str | None,
        partition: DocumentPartition,
        extra_metadata: dict[str, Any] | None = None,
        status: DocumentStatus = DocumentStatus.AVAILABLE,
    ) -> DocumentMetadata:
        now = datetime.now(UTC)
        return DocumentMetadata(
            document_id=document_id,
            original_filename=filename,
            content_type=content_type,
            file_size=file_size,
            storage_key=storage_key,
            status=status,
            created_at=now,
            updated_at=now,
            checksum=checksum,
            deleted_at=None,
            created_by=created_by,
            partition=partition,
            extra_metadata=extra_metadata if extra_metadata is not None else {},
        )

    def save_metadata(self, metadata: DocumentMetadata) -> DocumentMetadata:
        try:
            with self._session_factory.begin() as session:
                session.add(self._from_domain(metadata))
        except IntegrityError as exc:
            raise MetadataConflictError(metadata.document_id) from exc
        return metadata

    def update_metadata(self, metadata: DocumentMetadata) -> DocumentMetadata:
        with self._session_factory.begin() as session:
            record = session.scalar(
                select(self._record_type).where(
                    self._record_type.document_id == metadata.document_id,
                    self._record_type.partition_type == metadata.partition.kind.value,
                    self._record_type.partition_id == metadata.partition.partition_id,
                )
            )
            if record is None:
                raise LookupError(metadata.document_id)
            session.merge(self._from_domain(metadata))
        return metadata

    def get_metadata(
        self,
        document_id: str,
        *,
        partition: DocumentPartition,
    ) -> DocumentMetadata:
        with self._session_factory() as session:
            statement = select(self._record_type).where(
                self._record_type.document_id == document_id,
                self._record_type.partition_type == partition.kind.value,
                self._record_type.partition_id == partition.partition_id,
            )
            record = session.scalar(statement)
        if record is None:
            raise LookupError(document_id)
        return self._to_domain(record)

    def list_metadata(
        self,
        *,
        offset: int,
        limit: int,
        partition: DocumentPartition,
        status: DocumentStatus | None = None,
        excluded_statuses: tuple[DocumentStatus, ...] = (),
    ) -> list[DocumentMetadata]:
        statement = self._metadata_statement(
            partition=partition,
            status=status,
            excluded_statuses=excluded_statuses,
        )
        statement = (
            statement.order_by(
                self._record_type.created_at.desc(),
                self._record_type.document_id.desc(),
            )
            .offset(offset)
            .limit(limit)
        )
        with self._session_factory() as session:
            records = session.scalars(statement).all()
        return [self._to_domain(record) for record in records]

    def list_metadata_page(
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
            self._record_type.created_at.desc(), self._record_type.document_id.desc()
        ).limit(limit)
        with self._session_factory() as session:
            records = session.scalars(statement).all()
        return [self._to_domain(record) for record in records]

    def mark_deleted(
        self,
        document_id: str,
        *,
        partition: DocumentPartition,
    ) -> DocumentMetadata:
        metadata = self.get_metadata(document_id, partition=partition)
        deleted = replace(
            metadata,
            status=DocumentStatus.DELETED,
            deleted_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        with self._session_factory.begin() as session:
            statement = self._conditional_update(metadata).values(
                status=deleted.status.value,
                deleted_at=deleted.deleted_at,
                updated_at=deleted.updated_at,
            )
            if not session.execute(statement).rowcount:
                raise MetadataConflictError(document_id)
        return deleted

    def hard_delete(self, document_id: str, *, partition: DocumentPartition) -> None:
        with self._session_factory.begin() as session:
            versions, purges, documents = self._delete_statements(
                *self._document_filters(document_id, partition)
            )
            session.execute(versions)
            session.execute(purges)
            if not session.execute(documents).rowcount:
                raise LookupError(document_id)

    def clear_all(self) -> int:
        return self._clear_metadata()

    def clear_partition(self, *, partition: DocumentPartition) -> int:
        return self._clear_metadata(*self._partition_filters(partition))

    def _clear_metadata(self, *filters: Any) -> int:
        versions, purges, documents = self._delete_statements(*filters)
        with self._session_factory.begin() as session:
            archived = session.execute(versions).rowcount
            session.execute(purges)
            current = session.execute(documents).rowcount
        return archived + current

    def list_storage_keys(
        self, document_id: str, *, partition: DocumentPartition
    ) -> list[str]:
        with self._session_factory() as session:
            keys = session.execute(
                self._version_statement(document_id, partition).with_only_columns(
                    self._record_type.storage_key,
                    self._version_record_type.storage_key,
                )
            ).all()
        return list(dict.fromkeys(key for pair in keys for key in pair if key))

    def exists(self, document_id: str) -> bool:
        with self._session_factory() as session:
            statement = select(self._record_type.document_id).where(
                self._record_type.document_id == document_id
            )
            return session.scalar(statement) is not None

    def _metadata_statement(
        self,
        *,
        partition: DocumentPartition,
        status: DocumentStatus | None,
        excluded_statuses: tuple[DocumentStatus, ...],
    ) -> Any:
        statement = select(self._record_type).where(
            self._record_type.partition_type == partition.kind.value,
            self._record_type.partition_id == partition.partition_id,
        )
        if status is not None:
            statement = statement.where(self._record_type.status == status.value)
        if excluded_statuses:
            statement = statement.where(
                self._record_type.status.not_in(
                    tuple(item.value for item in excluded_statuses)
                )
            )
        return statement

    def _partition_filters(self, partition: DocumentPartition) -> tuple[Any, Any]:
        return (
            self._record_type.partition_type == partition.kind.value,
            self._record_type.partition_id == partition.partition_id,
        )

    def _document_filters(
        self, document_id: str, partition: DocumentPartition
    ) -> tuple[Any, ...]:
        return (
            self._record_type.document_id == document_id,
            *self._partition_filters(partition),
        )

    def _delete_statements(self, *filters: Any) -> tuple[Any, Any, Any]:
        document_ids = select(self._record_type.document_id).where(*filters)
        return (
            delete(self._version_record_type).where(
                self._version_record_type.document_id.in_(document_ids)
            ),
            delete(self._purge_record_type).where(
                self._purge_record_type.document_id.in_(document_ids)
            ),
            delete(self._record_type).where(*filters),
        )

    def _conditional_update(self, expected: DocumentMetadata) -> Any:
        return update(self._record_type).where(
            *self._document_filters(expected.document_id, expected.partition),
            self._record_type.updated_at == expected.updated_at,
            self._record_type.storage_key == expected.storage_key,
            self._record_type.status == expected.status.value,
        )

    def _version_statement(self, document_id: str, partition: DocumentPartition) -> Any:
        return (
            select(self._record_type, self._version_record_type)
            .outerjoin(
                self._version_record_type,
                self._version_record_type.document_id == self._record_type.document_id,
            )
            .where(*self._document_filters(document_id, partition))
        )

    def _from_domain(self, metadata: DocumentMetadata) -> Any:
        return self._record_type(**self._metadata_values(metadata))

    @staticmethod
    def _metadata_values(metadata: DocumentMetadata) -> dict[str, Any]:
        return {
            "document_id": metadata.document_id,
            "original_filename": metadata.original_filename,
            "content_type": metadata.content_type,
            "file_size": metadata.file_size,
            "storage_key": metadata.storage_key,
            "status": metadata.status.value,
            "created_at": metadata.created_at,
            "updated_at": metadata.updated_at,
            "checksum": metadata.checksum,
            "deleted_at": metadata.deleted_at,
            "created_by": metadata.created_by,
            "partition_type": metadata.partition.kind.value,
            "partition_id": metadata.partition.partition_id,
            "extra_metadata": metadata.extra_metadata,
        }

    @staticmethod
    def _to_domain(record: Any) -> DocumentMetadata:
        return DocumentMetadata(
            document_id=record.document_id,
            original_filename=record.original_filename,
            content_type=record.content_type,
            file_size=record.file_size,
            storage_key=record.storage_key,
            status=DocumentStatus(record.status),
            created_at=_as_utc(record.created_at),
            updated_at=_as_utc(record.updated_at),
            checksum=record.checksum,
            deleted_at=(
                _as_utc(record.deleted_at) if record.deleted_at is not None else None
            ),
            created_by=record.created_by,
            partition=DocumentPartition(
                kind=PartitionKind(record.partition_type),
                partition_id=record.partition_id,
            ),
            extra_metadata=record.extra_metadata
            if record.extra_metadata is not None
            else {},
        )


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _build_record_types(table_name: str) -> tuple[Any, Any, Any, Any]:
    class _StoreOrmBase(DeclarativeBase):
        pass

    class _SnapshotFields:
        original_filename: Mapped[str] = mapped_column(String(1024), nullable=False)
        content_type: Mapped[str] = mapped_column(String(255), nullable=False)
        file_size: Mapped[int] = mapped_column(Integer, nullable=False)
        storage_key: Mapped[str] = mapped_column(String(2048), nullable=False)
        status: Mapped[str] = mapped_column(String(32), nullable=False)
        created_at: Mapped[datetime] = mapped_column(
            DateTime(timezone=True), nullable=False
        )
        updated_at: Mapped[datetime] = mapped_column(
            DateTime(timezone=True), nullable=False
        )
        checksum: Mapped[str | None] = mapped_column(String(128), nullable=True)
        deleted_at: Mapped[datetime | None] = mapped_column(
            DateTime(timezone=True), nullable=True
        )
        created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
        partition_type: Mapped[str] = mapped_column(String(32), nullable=False)
        partition_id: Mapped[str] = mapped_column(String(255), nullable=False)
        extra_metadata: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)

    class DocumentMetadataRecord(_SnapshotFields, _StoreOrmBase):
        __tablename__ = table_name
        __table_args__ = (
            CheckConstraint(
                "partition_type IN ('personal', 'group')",
                name=f"ck_{table_name}_partition_type",
            ),
            Index(f"ix_{table_name}_storage_key", "storage_key"),
            Index(f"ix_{table_name}_status", "status"),
            Index(f"ix_{table_name}_created_at", "created_at"),
            Index(
                f"ix_{table_name}_partition_created",
                "partition_type",
                "partition_id",
                "created_at",
                "document_id",
            ),
            Index(
                f"ix_{table_name}_partition_status_created",
                "partition_type",
                "partition_id",
                "status",
                "created_at",
                "document_id",
            ),
        )

        document_id: Mapped[str] = mapped_column(String(255), primary_key=True)

    class DocumentVersionRecord(_SnapshotFields, _StoreOrmBase):
        __tablename__ = f"{table_name}_versions"

        document_id: Mapped[str] = mapped_column(
            ForeignKey(f"{table_name}.document_id", ondelete="CASCADE"),
            primary_key=True,
        )
        number: Mapped[int] = mapped_column(Integer, primary_key=True)

    class DocumentPurgeRecord(_StoreOrmBase):
        __tablename__ = f"{table_name}_purges"

        document_id: Mapped[str] = mapped_column(
            ForeignKey(f"{table_name}.document_id", ondelete="CASCADE"),
            primary_key=True,
        )

    class DocumentIdSequenceRecord(_StoreOrmBase):
        __tablename__ = f"{table_name}_id_sequence"

        id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    return (
        DocumentMetadataRecord,
        DocumentIdSequenceRecord,
        DocumentVersionRecord,
        DocumentPurgeRecord,
    )
