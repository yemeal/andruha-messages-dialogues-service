from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import Field

from app.application.dto.base import BaseDTO
from app.application.dto.groups import GroupDialogDTO
from app.application.dto.messages import MessageSnapshotDTO
from app.domain.aggregates.direct_dialog import DirectDialog
from app.domain.aggregates.saved_dialog import SavedDialog


class DirectDialogDTO(BaseDTO):
    id: UUID
    participants: tuple[UUID, UUID]
    created_at: datetime

    @classmethod
    def from_domain(cls, dialog: DirectDialog) -> Self:
        return cls(
            id=dialog.id,
            participants=dialog.as_tuple,
            created_at=dialog.created_at,
        )


class SavedDialogDTO(BaseDTO):
    id: UUID
    user_id: UUID
    created_at: datetime

    @classmethod
    def from_domain(cls, dialog: SavedDialog) -> Self:
        return cls.model_validate(dialog)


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


class DialogBatch(BaseDTO):
    items: tuple[DialogSummary, ...]
    through: int
    upper: int
