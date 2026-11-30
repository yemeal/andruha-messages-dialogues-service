from uuid import UUID

from pydantic import Field

from app.application.queries.base import BaseQuery
from app.application.queries.dialogues.get_message_history.result import (
    GetMessageHistoryResult,
)


class GetMessageHistoryQuery(BaseQuery[GetMessageHistoryResult]):
    actor_id: UUID
    dialog_id: UUID
    after: int = Field(ge=0)
    through: int | None
    limit: int = Field(ge=1)
    include_receipts: bool = Field(default=False)
