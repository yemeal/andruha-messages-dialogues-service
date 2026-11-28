from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field

from app.application.dto.base import BaseDTO
from app.application.dto.groups import GroupDialogDTO
from app.application.dto.messages import MessageSnapshotDTO


class DialogSummary(BaseDTO):
    id: UUID
    kind: Literal["DIRECT", "SAVED", "GROUP"]
    participant_ids: tuple[UUID, ...]
    created_at: datetime
    last_position: int = Field(default=0)
    last_message: MessageSnapshotDTO | None = Field(default=None)
    group: GroupDialogDTO | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class SyncEntry(BaseDTO):
    group_scoped: bool = False
    sequence: int
    event_id: UUID
    type: str
    dialog_id: UUID
    message: MessageSnapshotDTO | None = Field(default=None)


class SyncBatch(BaseDTO):
    items: tuple[SyncEntry, ...]
    through: int
    scanned_through: int


class DialogBatch(BaseDTO):
    items: tuple[DialogSummary, ...]
    through: int
    upper: int
