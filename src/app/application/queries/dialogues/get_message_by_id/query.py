from uuid import UUID

from app.application.dto.messages import MessageDTO
from app.application.queries.base import BaseQuery


class GetMessageByIdQuery(BaseQuery[MessageDTO]):
    actor_id: UUID
    dialog_id: UUID
    message_id: UUID
