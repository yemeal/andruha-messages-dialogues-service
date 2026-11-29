from typing import Protocol
from uuid import UUID

from app.application.dto.dialogues import DialogBatch, DialogSummary


class DialogCardReadsProtocol(Protocol):
    async def get_dialog(
        self, user_id: UUID, dialog_id: UUID
    ) -> DialogSummary | None: ...

    async def dialogs(
        self,
        user_id: UUID,
        *,
        after: int,
        through: int | None,
        limit: int,
        include_groups: bool = False,
    ) -> DialogBatch: ...
