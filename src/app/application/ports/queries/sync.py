from typing import Protocol
from uuid import UUID

from app.application.dto.sync import SyncBatch, SyncEntry
from app.application.ports.persistence.models import GroupSnapshot


class UserSyncReadsProtocol(Protocol):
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
