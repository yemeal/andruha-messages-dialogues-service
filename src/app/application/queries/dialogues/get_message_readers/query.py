from uuid import UUID

from pydantic import Field

from app.application.queries.base import BaseQuery
from app.application.queries.dialogues.get_message_readers.result import (
    GetMessageReadersResult,
)
from app.application.queries.limits import MAX_PAGE_SIZE


class GetMessageReadersQuery(BaseQuery[GetMessageReadersResult]):
    actor_id: UUID
    dialog_id: UUID
    message_id: UUID
    after: UUID | None
    limit: int = Field(ge=1, le=MAX_PAGE_SIZE)
