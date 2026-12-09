from uuid import UUID

from pydantic import Field

from app.application.dto.base import BaseDTO
from app.application.dto.messages import MessageSnapshotDTO
from app.application.dto.receipts import ReceiptWatermarkDTO


class SendRejectionDTO(BaseDTO):
    client_message_id: UUID
    code: str


class SyncEntry(BaseDTO):
    group_scoped: bool = False
    sequence: int
    event_id: UUID
    type: str
    dialog_id: UUID
    message: MessageSnapshotDTO | None = Field(default=None)
    receipt: ReceiptWatermarkDTO | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    send_rejection: SendRejectionDTO | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class SyncBatch(BaseDTO):
    items: tuple[SyncEntry, ...]
    through: int
    scanned_through: int
