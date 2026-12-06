"""
Ограниченная очередь восстановления. Идемпотентные задачи можно повторять без аренды.
"""

import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress

import structlog
from pydantic import BaseModel

from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.exceptions.groups import GroupReadConflictError
from app.infrastructure.persistence.cassandra.driver.async_session import (
    AsyncCassandraSession,
)
from app.infrastructure.persistence.cassandra.driver.records import (
    PayloadRow,
    storage_boundary,
)
from app.infrastructure.persistence.cassandra.driver.statements import (
    DRIVER_ERRORS,
    conditional_write,
    serial_read,
)
from app.infrastructure.persistence.cassandra.limits import (
    MAX_ATTEMPTS,
    WORK_CAPACITY,
    WORK_SHARDS,
)

logger = structlog.get_logger(__name__)


class WorkItem(BaseModel):
    row_key: str
    payload: str


class _Key(BaseModel):
    row_key: str


class _Head(BaseModel):
    revision: int | None
    pending_count: int


class CassandraWork:
    def __init__(self, session: AsyncCassandraSession, *, kind: str) -> None:
        self.session = session
        self.kind = kind
        self._next_shard = 0
        self._repair_after: dict[int, str] = {}

    def shard(self, key: str) -> int:
        return int.from_bytes(hashlib.sha256(key.encode()).digest()[:4]) % WORK_SHARDS

    async def _read_task(self, shard: int, key: str) -> tuple[_Head, str | None]:
        page = await self.session.execute(
            serial_read(
                "SELECT row_key, revision, pending_count, payload FROM work_rows "
                "WHERE kind=%s AND shard=%s AND row_key IN ('head', %s)"
            ),
            (self.kind, shard, "task:" + key),
        )
        head = None
        payload = None
        for row in page.current_rows:
            if _Key.model_validate(row, from_attributes=True).row_key == "head":
                head = _Head.model_validate(row, from_attributes=True)
            else:
                payload = PayloadRow.model_validate(row, from_attributes=True).payload
        if head is None and payload is not None:
            raise StorageUnavailableError("Recovery task has no shard head")
        return head or _Head(revision=None, pending_count=0), payload

    async def enqueue(self, key: str, payload: str) -> None:
        shard = self.shard(key)
        for _ in range(MAX_ATTEMPTS):
            head, existing = await self._read_task(shard, key)
            if existing is not None:
                if existing != payload:
                    raise StorageUnavailableError("Recovery task identity conflicts")
                return
            if head.pending_count >= WORK_CAPACITY:
                raise StorageUnavailableError("Recovery queue is full")
            with suppress(*DRIVER_ERRORS):
                page = await self.session.execute(
                    conditional_write(
                        "BEGIN BATCH UPDATE work_rows SET revision=%s, pending_count=%s "
                        "WHERE kind=%s AND shard=%s AND row_key='head' IF revision=%s; "
                        "INSERT INTO work_rows (kind, shard, row_key, payload) "
                        "VALUES (%s, %s, %s, %s) IF NOT EXISTS; APPLY BATCH"
                    ),
                    (
                        (head.revision or 0) + 1,
                        head.pending_count + 1,
                        self.kind,
                        shard,
                        head.revision,
                        self.kind,
                        shard,
                        "task:" + key,
                        payload,
                    ),
                )
                if page.was_applied:
                    return
        raise StorageUnavailableError("Recovery admission outcome is unknown")

    async def remove(self, key: str, payload: str | None = None) -> None:
        shard = self.shard(key)
        for _ in range(MAX_ATTEMPTS):
            head, existing = await self._read_task(shard, key)
            if existing is None:
                return
            if (payload is not None and existing != payload) or head.revision is None:
                raise StorageUnavailableError("Recovery task changed")
            page = await self.session.execute(
                conditional_write(
                    "BEGIN BATCH UPDATE work_rows SET revision=%s, pending_count=%s "
                    "WHERE kind=%s AND shard=%s AND row_key='head' IF revision=%s; "
                    "DELETE FROM work_rows WHERE kind=%s AND shard=%s AND row_key=%s "
                    "IF payload=%s; APPLY BATCH"
                ),
                (
                    head.revision + 1,
                    head.pending_count - 1,
                    self.kind,
                    shard,
                    head.revision,
                    self.kind,
                    shard,
                    "task:" + key,
                    existing,
                ),
            )
            if page.was_applied:
                return
        raise StorageUnavailableError("Recovery completion is busy")

    async def pending(self, *, limit: int) -> tuple[WorkItem, ...]:
        """Возвращает ограниченную выборку задач для проверки очереди."""
        return tuple(
            [item async for item in self.iter_pending(limit=limit, page_size=limit)]
        )

    @storage_boundary
    async def repair(
        self,
        limit: int,
        process: Callable[[WorkItem], Awaitable[None]],
        *,
        raise_if_unavailable: bool = False,
    ) -> int:
        """Пробует ограниченное число задач, оставляя отложенные для следующего обхода."""
        attempt = storage_boundary(process)
        processed = deferred = 0
        first_failure: StorageUnavailableError | None = None
        async for item in self.iter_pending(limit=limit, page_size=limit, resume=True):
            try:
                await attempt(item)
            except (StorageUnavailableError, GroupReadConflictError) as error:
                deferred += 1
                if (
                    raise_if_unavailable
                    and first_failure is None
                    and isinstance(error, StorageUnavailableError)
                ):
                    first_failure = error
            else:
                processed += 1
        if deferred:
            logger.warning(
                "message_repair_tasks_deferred", queue=self.kind, count=deferred
            )
        if first_failure is not None:
            raise first_failure
        return processed

    async def iter_pending(
        self, *, limit: int, page_size: int, resume: bool = False
    ) -> AsyncIterator[WorkItem]:
        if not 1 <= page_size <= limit <= WORK_CAPACITY:
            raise ValueError("Invalid recovery scan bounds")
        start = self._next_shard
        self._next_shard = (start + 1) % WORK_SHARDS
        remaining = limit
        for step in range(WORK_SHARDS):
            shard = (start + step) % WORK_SHARDS
            after = self._repair_after.get(shard, "task") if resume else "task"
            while remaining:
                size = min(remaining, page_size)
                page = await self.session.execute(
                    serial_read(
                        "SELECT row_key, payload FROM work_rows WHERE kind=%s AND shard=%s "
                        "AND row_key > %s LIMIT %s"
                    ),
                    (self.kind, shard, after, size),
                )
                for row in page.current_rows:
                    item = WorkItem.model_validate(row, from_attributes=True)
                    after = item.row_key
                    if resume:
                        self._repair_after[shard] = after
                    remaining -= 1
                    yield item
                if remaining == 0:
                    return
                if len(page.current_rows) < size:
                    if resume:
                        self._repair_after.pop(shard, None)
                    break
