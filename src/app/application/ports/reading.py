from typing import Protocol
from uuid import UUID

from app.application.dto.reading import DialogBatch, DialogSummary, SyncBatch, SyncEntry
from app.application.ports.persistence.models import GroupSnapshot
from app.domain.aggregates.message import Message

MAX_PAGE_SIZE = 100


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


class UserReadsProtocol(Protocol):
    async def get_dialog(
        self, user_id: UUID, dialog_id: UUID
    ) -> DialogSummary | None: ...

    async def sync_entries(
        self,
        user_id: UUID,
        *,
        after: int,
        through: int | None,
        limit: int,
    ) -> SyncBatch: ...

    async def group_snapshots(
        self, ids: list[UUID]
    ) -> dict[UUID, GroupSnapshot | None]: ...

    async def refresh_sync_messages(
        self, items: tuple[SyncEntry, ...], group_revisions: dict[UUID, int]
    ) -> tuple[SyncEntry, ...]: ...

    async def dialogs(
        self,
        user_id: UUID,
        *,
        after: int,
        through: int | None,
        limit: int,
        include_groups: bool = False,
    ) -> DialogBatch: ...
