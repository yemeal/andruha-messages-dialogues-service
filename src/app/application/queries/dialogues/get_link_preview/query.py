from uuid import UUID

from app.application.ports.queries.link_previews import LinkPreview
from app.application.queries.base import BaseQuery


class GetLinkPreviewQuery(BaseQuery[LinkPreview]):
    actor_id: UUID
    dialog_id: UUID
    message_id: UUID
    version: int
    ordinal: int
