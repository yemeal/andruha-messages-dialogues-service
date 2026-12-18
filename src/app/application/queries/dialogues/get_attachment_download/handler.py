from app.application.dto.messages import MessageDTO
from app.application.exceptions.groups import MessageNotFoundError
from app.application.ports.objects.attachments import (
    MediaDownload,
    MediaDownloadProtocol,
    MediaPurpose,
    ObjectNotUsableError,
)
from app.application.queries.dialogues.get_attachment_download.query import (
    GetAttachmentDownloadQuery,
)
from app.application.queries.dialogues.get_message_by_id.handler import (
    GetMessageByIdHandler,
)
from app.application.queries.dialogues.get_message_by_id.query import (
    GetMessageByIdQuery,
)


class GetAttachmentDownloadHandler:
    def __init__(
        self, messages: GetMessageByIdHandler, storage: MediaDownloadProtocol
    ) -> None:
        self._messages = messages
        self._storage = storage

    async def __call__(self, query: GetAttachmentDownloadQuery) -> MediaDownload:
        message = await self._messages(
            GetMessageByIdQuery(
                actor_id=query.actor_id,
                dialog_id=query.dialog_id,
                message_id=query.message_id,
            )
        )
        if (
            not isinstance(message, MessageDTO)
            or query.object_id not in message.attachment_ids
        ):
            raise MessageNotFoundError(query.message_id)
        try:
            return await self._storage.create_download(
                query.object_id, MediaPurpose.ATTACHMENT, query.variant
            )
        except ObjectNotUsableError as error:
            raise MessageNotFoundError(query.message_id) from error
