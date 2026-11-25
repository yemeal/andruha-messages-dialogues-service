from uuid import UUID

from app.application.dto.reading import DialogSummary
from app.application.queries.base import BaseQuery


class GetDialogByIdQuery(BaseQuery[DialogSummary]):
    actor_id: UUID
    dialog_id: UUID
