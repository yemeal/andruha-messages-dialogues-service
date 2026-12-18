from uuid import UUID

from app.application.ports.objects.attachments import MediaDownload
from app.application.queries.base import BaseQuery


class GetAvatarDownloadQuery(BaseQuery[MediaDownload]):
    actor_id: UUID
    dialog_id: UUID
