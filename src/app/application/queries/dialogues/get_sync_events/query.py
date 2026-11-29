from uuid import UUID

from pydantic import Field

from app.application.dto.sync import SyncBatch
from app.application.queries.base import BaseQuery


class GetSyncEventsQuery(BaseQuery[SyncBatch]):
    actor_id: UUID
    after: int = Field(ge=0)
    through: int | None
    limit: int = Field(ge=1)
    include_groups: bool = Field(default=False)
    include_receipts: bool = Field(default=False)
