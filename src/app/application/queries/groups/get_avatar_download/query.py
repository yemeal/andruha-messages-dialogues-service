from typing import Literal
from uuid import UUID

from pydantic import Field

from app.application.ports.objects.attachments import MediaDownload
from app.application.queries.base import BaseQuery


class GetAvatarDownloadQuery(BaseQuery[MediaDownload]):
    actor_id: UUID
    dialog_id: UUID
    kind: Literal["avatar", "banner"] = Field(default="avatar")
    source: bool = Field(default=False)
    object_id: UUID | None = Field(default=None)
