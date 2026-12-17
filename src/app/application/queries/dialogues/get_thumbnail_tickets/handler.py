import asyncio
from uuid import UUID

from app.application.exceptions.dependencies import StorageUnavailableError
from app.application.exceptions.groups import DialogNotFoundError, MessageNotFoundError
from app.application.ports.objects.attachments import (
    AttachmentsUnavailableError,
    MediaVariant,
    VariantPendingError,
    VariantUnavailableError,
)
from app.application.queries.dialogues.get_attachment_download.handler import (
    GetAttachmentDownloadHandler,
)
from app.application.queries.dialogues.get_attachment_download.query import (
    GetAttachmentDownloadQuery,
)
from app.application.queries.dialogues.get_thumbnail_tickets.query import (
    GetThumbnailTicketsQuery,
    ThumbnailFailure,
    ThumbnailResult,
)
from app.domain.exceptions.dialogues import NotDialogParticipantError


class GetThumbnailTicketsHandler:
    """Выдаёт миниатюры в порядке запроса с проверкой каждого вложения."""

    def __init__(self, download: GetAttachmentDownloadHandler) -> None:
        self._download = download

    async def __call__(
        self, query: GetThumbnailTicketsQuery
    ) -> tuple[ThumbnailResult, ...]:
        async def issue(message_id: UUID, object_id: UUID) -> ThumbnailResult:
            try:
                return await self._download(
                    GetAttachmentDownloadQuery(
                        actor_id=query.actor_id,
                        dialog_id=query.dialog_id,
                        message_id=message_id,
                        object_id=object_id,
                        variant=MediaVariant.THUMBNAIL,
                    )
                )
            except DialogNotFoundError, MessageNotFoundError, NotDialogParticipantError:
                return ThumbnailFailure.NOT_FOUND
            except VariantPendingError:
                return ThumbnailFailure.PENDING
            except VariantUnavailableError:
                return ThumbnailFailure.UNAVAILABLE
            except AttachmentsUnavailableError, StorageUnavailableError:
                return ThumbnailFailure.TEMPORARY

        async with asyncio.TaskGroup() as group:
            requests = {
                item: group.create_task(issue(*item))
                for item in dict.fromkeys(query.items)
            }
        return tuple(requests[item].result() for item in query.items)
