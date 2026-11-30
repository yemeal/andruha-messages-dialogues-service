from typing import Protocol
from uuid import UUID

from app.domain.aggregates.message import Message


class MessageReadsProtocol(Protocol):
    async def history(
        self,
        dialog_id: UUID,
        *,
        after: int,
        through: int | None,
        limit: int,
        at_revision: int | None = None,
    ) -> tuple[tuple[Message, ...], int]: ...

    async def get_message_by_id(
        self, dialog_id: UUID, message_id: UUID, *, at_revision: int | None = None
    ) -> Message | None: ...
