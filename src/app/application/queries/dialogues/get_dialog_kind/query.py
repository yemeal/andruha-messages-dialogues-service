from uuid import UUID

from app.application.ports.persistence.repositories.dialog_lookup import DialogKind
from app.application.queries.base import BaseQuery


class GetDialogKindQuery(BaseQuery[DialogKind]):
    actor_id: UUID
    dialog_id: UUID
