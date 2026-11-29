import asyncio
from itertools import batched
from uuid import UUID

from pydantic import BaseModel

from app.application.exceptions.groups import GroupReadConflictError
from app.application.queries.limits import MAX_PAGE_SIZE
from app.domain.aggregates.receipt_watermark import ReceiptWatermark
from app.infrastructure.persistence.cassandra.driver.async_session import (
    AsyncCassandraSession,
)
from app.infrastructure.persistence.cassandra.driver.records import (
    PayloadRow,
    storage_boundary,
)
from app.infrastructure.persistence.cassandra.driver.statements import serial_read
from app.infrastructure.persistence.cassandra.repositories.group_commands import (
    watermark_key,
)


class _CanonicalRow(BaseModel):
    row_key: str
    revision: int
    payload: str


class _RevisionRow(BaseModel):
    revision: int


class CassandraReceiptWatermarks:
    def __init__(self, session: AsyncCassandraSession) -> None:
        self._session = session

    @storage_boundary
    async def at_revision(
        self, dialog_id: UUID, reader_id: UUID, revision: int
    ) -> ReceiptWatermark | None:
        page = await self._session.execute(
            serial_read(
                "SELECT row_key, revision, payload FROM canonical_rows "
                "WHERE dialog_id=%s AND row_key IN ('state', %s)",
                partition=dialog_id,
            ),
            (dialog_id, watermark_key(reader_id)),
        )
        rows = {
            row.row_key: row
            for row in (
                _CanonicalRow.model_validate(value, from_attributes=True)
                for value in page.current_rows
            )
        }
        head = rows.get("state")
        if head is None or head.revision != revision:
            raise GroupReadConflictError("Receipt revision changed")
        stored = rows.get(watermark_key(reader_id))
        return ReceiptWatermark.model_validate_json(stored.payload) if stored else None

    @storage_boundary
    async def reader_page(
        self,
        dialog_id: UUID,
        *,
        after: UUID | None,
        at_revision: int | None,
    ) -> tuple[tuple[ReceiptWatermark, ...], bool]:
        page = await self._session.execute(
            serial_read(
                "SELECT payload FROM canonical_rows WHERE dialog_id=%s "
                "AND row_key > %s AND row_key < 'watermark;' LIMIT %s",
                partition=dialog_id,
            ),
            (
                dialog_id,
                watermark_key(after) if after else "watermark:",
                MAX_PAGE_SIZE + 1,
            ),
        )
        await self._require_revision(dialog_id, at_revision)
        return (
            tuple(
                ReceiptWatermark.model_validate_json(
                    PayloadRow.model_validate(row, from_attributes=True).payload
                )
                for row in page.current_rows[:MAX_PAGE_SIZE]
            ),
            len(page.current_rows) > MAX_PAGE_SIZE,
        )

    @storage_boundary
    async def for_members(
        self,
        dialog_id: UUID,
        member_ids: tuple[UUID, ...],
        *,
        at_revision: int | None,
    ) -> tuple[ReceiptWatermark, ...]:
        pages = await asyncio.gather(
            *(
                self._session.execute(
                    serial_read(
                        "SELECT payload FROM canonical_rows WHERE dialog_id=%s "
                        f"AND row_key IN ({', '.join(['%s'] * len(batch))})",
                        partition=dialog_id,
                    ),
                    (dialog_id, *(watermark_key(actor) for actor in batch)),
                )
                for batch in batched(member_ids, MAX_PAGE_SIZE, strict=False)
            )
        )
        await self._require_revision(dialog_id, at_revision)
        return tuple(
            ReceiptWatermark.model_validate_json(
                PayloadRow.model_validate(row, from_attributes=True).payload
            )
            for page in pages
            for row in page.current_rows
        )

    async def _require_revision(self, dialog_id: UUID, expected: int | None) -> None:
        if expected is None:
            return
        page = await self._session.execute(
            serial_read(
                "SELECT revision FROM canonical_rows WHERE dialog_id=%s AND row_key='state'",
                partition=dialog_id,
            ),
            (dialog_id,),
        )
        row = page.one()
        if (
            row is None
            or _RevisionRow.model_validate(row, from_attributes=True).revision
            != expected
        ):
            raise GroupReadConflictError("Receipt revision changed")
