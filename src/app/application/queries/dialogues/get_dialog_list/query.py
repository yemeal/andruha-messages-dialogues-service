from uuid import UUID

from pydantic import Field

from app.application.dto.dialogues import DialogBatch
from app.application.queries.base import BaseQuery


class GetDialogListQuery(BaseQuery[DialogBatch]):
    actor_id: UUID
    after: int = Field(ge=0)
    through: int | None
    limit: int = Field(ge=1)
    include_groups: bool = Field(default=False)
