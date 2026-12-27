from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from dms.domain.models import (
    UploadAttempt,
    UploadOperation,
    UploadOperationClaim,
    UploadOperationState,
)
from dms.infrastructure.metadata.operations import (
    UploadAttemptRecord,
    UploadOperationRecord,
    _Base,
    _clear_statements,
)
from dms.infrastructure.metadata.sqlalchemy import _as_utc
from dms.sdk.errors import IdempotencyConflictError, IdempotencyInProgressError


class AsyncSqlAlchemyUploadOperationStore:
    """Async persistent upload claim store for PostgreSQL and SQLite."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine
        self._sessions = async_sessionmaker(engine, expire_on_commit=False)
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
                await connection.run_sync(_Base.metadata.create_all)
            self._initialized = True

    async def claim(
        self,
        *,
        scope: str,
        idempotency_key: str,
        fingerprint: str,
        document_id: str,
    ) -> UploadOperationClaim:
        now = datetime.now(UTC)
        try:
            async with self._sessions.begin() as session:
                record = UploadOperationRecord(
                    scope=scope,
                    idempotency_key=idempotency_key,
                    fingerprint=fingerprint,
                    document_id=document_id,
                    state=UploadOperationState.PENDING.value,
                    created_at=now,
                    updated_at=now,
                )
                session.add(record)
                await session.flush()
            return UploadOperationClaim(operation=self._domain(record), claimed=True)
        except IntegrityError:
            pass

        while True:
            async with self._sessions.begin() as session:
                record = await session.scalar(
                    select(UploadOperationRecord)
                    .where(
                        UploadOperationRecord.scope == scope,
                        UploadOperationRecord.idempotency_key == idempotency_key,
                    )
                    .with_for_update()
                )
                if (
                    record is None
                ):  # a concurrent transaction rolled back; retry after closing this transaction
                    continue
                if record.fingerprint != fingerprint:
                    raise IdempotencyConflictError(
                        "Idempotency key was used with a different upload request"
                    )
                if record.state == UploadOperationState.FAILED.value:
                    changed = (
                        await session.execute(
                            update(UploadOperationRecord)
                            .where(
                                UploadOperationRecord.scope == scope,
                                UploadOperationRecord.idempotency_key
                                == idempotency_key,
                                UploadOperationRecord.state
                                == UploadOperationState.FAILED.value,
                            )
                            .values(
                                state=UploadOperationState.PENDING.value,
                                updated_at=now,
                            )
                        )
                    ).rowcount
                    if changed:
                        record.state = UploadOperationState.PENDING.value
                        record.updated_at = now
                        return UploadOperationClaim(
                            operation=self._domain(record),
                            claimed=True,
                        )
                return UploadOperationClaim(
                    operation=self._domain(record), claimed=False
                )

    async def get(self, *, scope: str, idempotency_key: str) -> UploadOperation:
        async with self._sessions() as session:
            record = await session.scalar(
                select(UploadOperationRecord).where(
                    UploadOperationRecord.scope == scope,
                    UploadOperationRecord.idempotency_key == idempotency_key,
                )
            )
        if record is None:
            raise LookupError((scope, idempotency_key))
        return self._domain(record)

    async def mark_succeeded(self, *, scope: str, idempotency_key: str) -> None:
        await self._mark(scope, idempotency_key, UploadOperationState.SUCCEEDED)

    async def mark_failed(self, *, scope: str, idempotency_key: str) -> None:
        await self._mark(scope, idempotency_key, UploadOperationState.FAILED)

    async def get_attempt(self, operation: UploadOperation) -> UploadAttempt | None:
        async with self._sessions() as session:
            record = await session.get(
                UploadAttemptRecord, (operation.scope, operation.idempotency_key)
            )
        return self._attempt(record) if record is not None else None

    async def save_attempt(
        self, operation: UploadOperation, attempt: UploadAttempt
    ) -> UploadAttempt:
        async with self._sessions.begin() as session:
            await self._write_if_current(
                session, operation, updated_at=operation.updated_at
            )
            record = await session.get(
                UploadAttemptRecord, (operation.scope, operation.idempotency_key)
            )
            if record is not None:
                return self._attempt(record)
            session.add(
                UploadAttemptRecord(
                    scope=operation.scope,
                    idempotency_key=operation.idempotency_key,
                    storage_key=attempt.storage_key,
                    request_details=attempt.request_details,
                )
            )
        return attempt

    async def transition(
        self, operation: UploadOperation, *, state: UploadOperationState
    ) -> UploadOperation:
        now = datetime.now(UTC)
        async with self._sessions.begin() as session:
            await self._write_if_current(
                session, operation, updated_at=now, state=state.value
            )
        return replace(operation, state=state, updated_at=now)

    @staticmethod
    async def _write_if_current(
        session: AsyncSession, operation: UploadOperation, **values: Any
    ) -> None:
        changed = await session.execute(
            update(UploadOperationRecord)
            .where(
                UploadOperationRecord.scope == operation.scope,
                UploadOperationRecord.idempotency_key == operation.idempotency_key,
                UploadOperationRecord.document_id == operation.document_id,
                UploadOperationRecord.created_at == operation.created_at,
                UploadOperationRecord.state == operation.state.value,
                UploadOperationRecord.updated_at == operation.updated_at,
            )
            .values(**values)
        )
        if not changed.rowcount:
            raise IdempotencyInProgressError("Upload operation changed during recovery")

    async def clear_all(self, *, scope_prefix: str | None = None) -> int:
        attempts, operations = _clear_statements(scope_prefix)
        async with self._sessions.begin() as session:
            await session.execute(attempts)
            return (await session.execute(operations)).rowcount

    async def _mark(self, scope: str, key: str, state: UploadOperationState) -> None:
        async with self._sessions.begin() as session:
            await session.execute(
                update(UploadOperationRecord)
                .where(
                    UploadOperationRecord.scope == scope,
                    UploadOperationRecord.idempotency_key == key,
                    UploadOperationRecord.state == UploadOperationState.PENDING.value,
                )
                .values(state=state.value, updated_at=datetime.now(UTC))
            )

    @staticmethod
    def _domain(record: Any) -> UploadOperation:
        return UploadOperation(
            scope=record.scope,
            idempotency_key=record.idempotency_key,
            fingerprint=record.fingerprint,
            document_id=record.document_id,
            state=UploadOperationState(record.state),
            created_at=_as_utc(record.created_at),
            updated_at=_as_utc(record.updated_at),
        )

    @staticmethod
    def _attempt(record: UploadAttemptRecord) -> UploadAttempt:
        return UploadAttempt(
            storage_key=record.storage_key, request_details=record.request_details
        )
