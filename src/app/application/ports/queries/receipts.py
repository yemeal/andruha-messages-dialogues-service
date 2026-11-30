from typing import Protocol
from uuid import UUID

from app.domain.aggregates.receipt_watermark import ReceiptWatermark


class ReceiptReadsProtocol(Protocol):
    async def reader_page(
        self,
        dialog_id: UUID,
        *,
        after: UUID | None,
        at_revision: int | None,
    ) -> tuple[tuple[ReceiptWatermark, ...], bool]: ...

    async def for_members(
        self,
        dialog_id: UUID,
        member_ids: tuple[UUID, ...],
        *,
        at_revision: int | None,
    ) -> tuple[ReceiptWatermark, ...]: ...
