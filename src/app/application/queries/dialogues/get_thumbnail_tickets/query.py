from enum import StrEnum
from uuid import UUID

from pydantic import Field

from app.application.ports.objects.attachments import MediaDownload
from app.application.queries.base import BaseQuery


class ThumbnailFailure(StrEnum):
    NOT_FOUND = "not_found"
    PENDING = "variant_pending"
    UNAVAILABLE = "variant_unavailable"
    TEMPORARY = "temporarily_unavailable"


type ThumbnailResult = MediaDownload | ThumbnailFailure
MAX_THUMBNAILS = 6


class GetThumbnailTicketsQuery(BaseQuery[tuple[ThumbnailResult, ...]]):
    actor_id: UUID
    dialog_id: UUID
    items: tuple[tuple[UUID, UUID], ...] = Field(
        min_length=1, max_length=MAX_THUMBNAILS
    )
