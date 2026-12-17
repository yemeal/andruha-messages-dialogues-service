from uuid import UUID

from pydantic import Field

from app.application.ports.objects.attachments import MediaDownload, MediaVariant
from app.application.queries.base import BaseQuery


class GetAttachmentDownloadQuery(BaseQuery[MediaDownload]):
    actor_id: UUID
    dialog_id: UUID
    message_id: UUID
    object_id: UUID
    variant: MediaVariant = Field(default=MediaVariant.ORIGINAL)
