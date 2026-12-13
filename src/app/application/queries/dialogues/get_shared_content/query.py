from uuid import UUID

from pydantic import Field

from app.application.queries.base import BaseQuery
from app.application.queries.dialogues.get_shared_content.result import SharedPage
from app.application.queries.limits import MAX_PAGE_SIZE
from app.domain.policies.shared_content import SharedKind


class GetSharedContentQuery(BaseQuery[SharedPage]):
    actor_id: UUID
    dialog_id: UUID
    kind: SharedKind
    through: int | None
    start: int | None
    ordinal: int = Field(ge=0)
    limit: int = Field(ge=1, le=MAX_PAGE_SIZE)
