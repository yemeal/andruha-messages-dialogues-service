from uuid import UUID

from pydantic import BaseModel

from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.queries.limits import MAX_PAGE_SIZE
from app.domain.value_objects.message_position import MessagePosition
from app.infrastructure.persistence.cassandra.driver.async_session import (
    AsyncCassandraSession,
)
from app.infrastructure.persistence.cassandra.driver.records import PayloadRow
from app.infrastructure.persistence.cassandra.driver.statements import serial_read
from app.infrastructure.persistence.cassandra.limits import BUCKET_SIZE, WORK_CAPACITY


class _AuthorPayload(BaseModel):
    sender_id: UUID


class _LegacyAuthorRow(PayloadRow):
    position: int


class _IndexedAuthorRow(BaseModel):
    position: int
    sender_id: UUID | None


class _AcceptedAuthor(_AuthorPayload):
    position: MessagePosition


class _AcceptedSend(BaseModel):
    message: _AcceptedAuthor


class _AcceptedRow(BaseModel):
    result: str


class CassandraHistoryAuthors:
    """Читает авторов ограниченного диапазона позиций групповой истории."""

    def __init__(self, session: AsyncCassandraSession) -> None:
        self._session = session
        self._indexed: bool | None = None

    async def has_index(self) -> bool:
        """Проверяет доступность колонки авторов после запуска адаптера."""
        if self._indexed is None:
            page = await self._session.execute(
                "SELECT column_name FROM system_schema.columns WHERE keyspace_name=%s "
                "AND table_name='message_history' AND column_name='sender_id'",
                (self._session.keyspace,),
            )
            self._indexed = page.one() is not None
        return self._indexed

    async def read(
        self, dialog_id: UUID, *, after: int, through: int
    ) -> frozenset[UUID]:
        """Читает автора каждой позиции, включая принятые SEND в рабочем журнале."""
        if after < 0 or not 1 <= through - after <= MAX_PAGE_SIZE:
            raise ValueError("Invalid author range")
        indexed = await self.has_index()
        authors: dict[int, UUID] = {}
        start = after + 1
        while start <= through:
            bucket = (start - 1) // BUCKET_SIZE
            end = min(through, (bucket + 1) * BUCKET_SIZE)
            authors.update(
                await self._read_bucket(dialog_id, bucket, start, end, indexed)
            )
            start = end + 1
        if len(authors) != through - after:
            await self._add_pending_sends(dialog_id, after, through, authors)
        if len(authors) != through - after:
            raise StorageUnavailableError("Receipt coverage is incomplete")
        return frozenset(authors.values())

    async def _read_bucket(
        self, dialog_id: UUID, bucket: int, start: int, end: int, indexed: bool
    ) -> dict[int, UUID]:
        columns = "position, sender_id" if indexed else "position, payload"
        page = await self._session.execute(
            serial_read(
                f"SELECT {columns} FROM message_history WHERE dialog_id=%s AND bucket=%s "
                "AND position >= %s AND position <= %s"
            ),
            (dialog_id, bucket, start, end),
        )
        if not indexed:
            return self._legacy_authors(page.current_rows)
        authors = {}
        legacy_positions = []
        for value in page.current_rows:
            row = _IndexedAuthorRow.model_validate(value, from_attributes=True)
            if row.sender_id is None:
                legacy_positions.append(row.position)
            else:
                authors[row.position] = row.sender_id
        if legacy_positions:
            placeholders = ", ".join(["%s"] * len(legacy_positions))
            legacy = await self._session.execute(
                serial_read(
                    "SELECT position, payload FROM message_history WHERE dialog_id=%s "
                    f"AND bucket=%s AND position IN ({placeholders})"
                ),
                (dialog_id, bucket, *legacy_positions),
            )
            authors.update(self._legacy_authors(legacy.current_rows))
        return authors

    @staticmethod
    def _legacy_authors(rows: tuple[object, ...]) -> dict[int, UUID]:
        authors = {}
        for value in rows:
            row = _LegacyAuthorRow.model_validate(value, from_attributes=True)
            authors[row.position] = _AuthorPayload.model_validate_json(
                row.payload
            ).sender_id
        return authors

    async def _add_pending_sends(
        self, dialog_id: UUID, after: int, through: int, authors: dict[int, UUID]
    ) -> None:
        page = await self._session.execute(
            serial_read(
                "SELECT result FROM canonical_rows WHERE dialog_id=%s "
                "AND row_key >= 'send:' AND row_key < 'send;' LIMIT %s",
                partition=dialog_id,
            ),
            (dialog_id, WORK_CAPACITY),
        )
        for value in page.current_rows:
            row = _AcceptedRow.model_validate(value, from_attributes=True)
            author = _AcceptedSend.model_validate_json(row.result).message
            if after < author.position.value <= through:
                authors.setdefault(author.position.value, author.sender_id)
