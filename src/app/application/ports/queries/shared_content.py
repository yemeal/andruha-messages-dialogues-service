from typing import NamedTuple, Protocol
from uuid import UUID

from app.domain.aggregates.message import Message
from app.domain.policies.shared_content import SharedKind


class SharedWindow(NamedTuple):
    messages: tuple[Message, ...]
    through: int
    resume_position: int


class SharedReads(Protocol):
    async def window(
        self,
        dialog_id: UUID,
        kind: SharedKind,
        *,
        start: int | None,
        through: int | None,
        at_revision: int | None,
        limit: int,
    ) -> SharedWindow: ...
