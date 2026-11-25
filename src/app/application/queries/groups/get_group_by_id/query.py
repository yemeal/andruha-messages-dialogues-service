from uuid import UUID

from app.application.dto.groups import GroupDialogDTO
from app.application.queries.base import BaseQuery


class GetGroupByIdQuery(BaseQuery[GroupDialogDTO]):
    actor_id: UUID
    dialog_id: UUID
