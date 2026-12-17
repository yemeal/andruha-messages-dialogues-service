"""Разреженный индекс позиций. Содержимое всегда читается из истории."""

from uuid import UUID

from pydantic import BaseModel

from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.exceptions.groups import GroupReadConflictError
from app.application.ports.queries.shared_content import SharedWindow
from app.domain.aggregates.message import Message
from app.domain.policies.shared_content import SharedKind, shared_parts
from app.infrastructure.persistence.cassandra.driver.async_session import (
    AsyncCassandraSession,
)
from app.infrastructure.persistence.cassandra.driver.records import (
    PayloadRow,
    storage_boundary,
)
from app.infrastructure.persistence.cassandra.driver.statements import (
    quorum,
    serial_read,
)
from app.infrastructure.persistence.cassandra.limits import BUCKET_SIZE
from app.infrastructure.persistence.cassandra.repositories.message_acceptance import (
    pending_messages,
)

MAX_BLOCKS = 4
MAX_BUCKETS = 4
MAX_CANDIDATES = 100
INDEX_TABLES = frozenset({"shared_positions", "shared_buckets", "shared_coverage"})


class _Table(BaseModel):
    table_name: str


class _Head(BaseModel):
    revision: int
    last_position: int
    pending_count: int


class _Position(BaseModel):
    position: int


class _Bucket(BaseModel):
    bucket: int


class _Coverage(BaseModel):
    first_position: int


class SharedContentIndex:
    def __init__(self, session: AsyncCassandraSession) -> None:
        self._session = session
        self._indexed: bool | None = None

    async def validate_schema(self, tables: set[str]) -> None:
        """Разрешает чтение истории без индекса только до миграции V010."""
        present = tables & INDEX_TABLES
        if present == INDEX_TABLES:
            self._indexed = True
            return
        if present or self._indexed or "cqltrack_history" not in tables:
            raise StorageUnavailableError("Incomplete shared content index")
        migration = await self._session.execute(
            quorum("SELECT version FROM cqltrack_history WHERE version=10")
        )
        if migration.one() is not None:
            raise StorageUnavailableError("Missing shared content index after V010")
        self._indexed = False

    async def _has_index(self) -> bool:
        if self._indexed is None:
            page = await self._session.execute(
                "SELECT table_name FROM system_schema.tables WHERE keyspace_name=%s",
                (self._session.keyspace,),
            )
            await self.validate_schema(
                {
                    _Table.model_validate(row, from_attributes=True).table_name
                    for row in page.current_rows
                }
            )
        return bool(self._indexed)

    async def record(self, message: Message) -> None:
        """Повторы безопасны. Метки старых версий не дают права на выдачу."""
        if not await self._has_index():
            return
        position = message.position.value
        bucket = (position - 1) // BUCKET_SIZE
        for kind in {item.kind for item in shared_parts(message)}:
            await self._session.execute(
                quorum(
                    "INSERT INTO shared_positions (dialog_id,kind,bucket,position) VALUES (%s,%s,%s,%s)"
                ),
                (message.dialog_id, kind.value, bucket, position),
            )
            await self._session.execute(
                quorum(
                    "INSERT INTO shared_buckets (dialog_id,kind,block_id,bucket) VALUES (%s,%s,%s,%s)"
                ),
                (message.dialog_id, kind.value, bucket // BUCKET_SIZE, bucket),
            )

    async def mark_complete(self, dialog_id: UUID) -> None:
        if not await self._has_index():
            return
        await self._session.execute(
            quorum(
                "INSERT INTO shared_coverage (dialog_id,first_position) VALUES (%s,1)"
            ),
            (dialog_id,),
        )

    async def _head(self, dialog_id: UUID) -> _Head:
        page = await self._session.execute(
            serial_read(
                "SELECT revision,last_position,pending_count FROM canonical_rows "
                "WHERE dialog_id=%s AND row_key='state'",
                partition=dialog_id,
            ),
            (dialog_id,),
        )
        if page.one() is None:
            raise StorageUnavailableError("Dialog state missing")
        return _Head.model_validate(page.one(), from_attributes=True)

    async def _positions(
        self, dialog_id: UUID, kind: SharedKind, top: int, count: int
    ) -> tuple[list[int], int]:
        if not top:
            return [], 0
        if not await self._has_index():
            floor = max(0, top - MAX_CANDIDATES)
            return list(range(top, floor, -1)), floor
        coverage = await self._session.execute(
            quorum("SELECT first_position FROM shared_coverage WHERE dialog_id=%s"),
            (dialog_id,),
        )
        row = coverage.one()
        if (
            row is None
            or _Coverage.model_validate(row, from_attributes=True).first_position > top
        ):
            # До заполнения старого диалога за раз читается только ограниченное окно.
            floor = max(0, top - MAX_CANDIDATES)
            return list(range(top, floor, -1)), floor
        bucket = (top - 1) // BUCKET_SIZE
        keys = (dialog_id, kind.value)
        positions: list[int] = []
        left = MAX_BUCKETS
        block = bucket // BUCKET_SIZE
        for _ in range(MAX_BLOCKS):
            if block < 0:
                return positions, 0
            directory = await self._session.execute(
                quorum(
                    "SELECT bucket FROM shared_buckets WHERE dialog_id=%s AND kind=%s "
                    "AND block_id=%s AND bucket<=%s LIMIT %s"
                ),
                (*keys, block, bucket, left),
            )
            for entry in directory.current_rows:
                current = _Bucket.model_validate(entry, from_attributes=True).bucket
                result = await self._session.execute(
                    quorum(
                        "SELECT position FROM shared_positions WHERE dialog_id=%s AND kind=%s "
                        "AND bucket=%s AND position<=%s LIMIT %s"
                    ),
                    (*keys, current, top, count - len(positions)),
                )
                positions.extend(
                    _Position.model_validate(r, from_attributes=True).position
                    for r in result.current_rows
                )
                left -= 1
                if len(positions) == count:
                    return positions, positions[-1] - 1
                if not left:
                    return positions, current * BUCKET_SIZE
            block -= 1
        return positions, max(0, (block + 1) * BUCKET_SIZE * BUCKET_SIZE)

    async def _messages(
        self, dialog_id: UUID, positions: list[int]
    ) -> dict[int, Message]:
        groups: dict[int, list[int]] = {}
        for pos in positions:
            groups.setdefault((pos - 1) // BUCKET_SIZE, []).append(pos)
        result = {}
        for bucket, group in groups.items():
            placeholders = ",".join(["%s"] * len(group))
            page = await self._session.execute(
                serial_read(
                    "SELECT payload FROM message_history WHERE dialog_id=%s "
                    f"AND bucket=%s AND position IN ({placeholders})"
                ),
                (dialog_id, bucket, *group),
            )
            for record in page.current_rows:
                item = Message.model_validate_json(
                    PayloadRow.model_validate(record, from_attributes=True).payload
                )
                result[item.position.value] = item
        return result

    @storage_boundary
    async def window(
        self,
        dialog_id: UUID,
        kind: SharedKind,
        *,
        start: int | None,
        through: int | None,
        at_revision: int | None,
        limit: int,
    ) -> SharedWindow:
        head = await self._head(dialog_id)
        if at_revision is not None and head.revision != at_revision:
            raise GroupReadConflictError("Dialog access changed")
        ceiling = (
            min(through, head.last_position)
            if through is not None
            else head.last_position
        )
        top = min(start, ceiling) if start is not None else ceiling
        positions, resume = await self._positions(
            dialog_id, kind, top, min(limit + 1, MAX_CANDIDATES)
        )
        pending: dict[int, Message] = {}
        if head.pending_count:
            pending = {
                item.position.value: item
                for item in (await pending_messages(self._session, dialog_id)).values()
                if resume < item.position.value <= top
            }
        # Индекс может отставать от записи, а повторяемая команда — от новой версии.
        current = await self._messages(
            dialog_id, sorted(set(positions) | pending.keys())
        )
        for pos, candidate in pending.items():
            if pos not in current or current[pos].version < candidate.version:
                current[pos] = candidate
        if (await self._head(dialog_id)).revision != head.revision:
            raise GroupReadConflictError("Dialog revision changed")
        return SharedWindow(
            tuple(current[pos] for pos in sorted(current, reverse=True)),
            ceiling,
            resume,
        )
